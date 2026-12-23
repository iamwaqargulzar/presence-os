"""Structured logs, correlation IDs and redaction (R0-001, R0-006; docs/infrastructure/observability.md)."""

import json
import logging
import re
import secrets
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from django.http import HttpRequest, HttpResponse

# Correlation IDs of the current request or job: request, trace, tenant, profile, workflow, task, action.
CORRELATION_KEYS = ("request_id", "trace_id", "tenant_id", "profile_id", "workflow_id", "task_id", "action_id")
_correlation: ContextVar[Mapping[str, str]] = ContextVar("correlation", default={})  # noqa: B039 (never mutated)

# Incoming IDs are untrusted: accept only short plain tokens so they cannot forge log lines.
_SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
# W3C Trace Context, the OpenTelemetry default propagator: version-traceid-parentid-flags.
_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")

logger = logging.getLogger("presence.request")


@contextmanager
def correlate(**ids: object) -> Iterator[None]:
    """Add correlation IDs (keys from CORRELATION_KEYS) to every log line and audit event in the block."""
    unknown = ids.keys() - set(CORRELATION_KEYS)
    if unknown:
        raise ValueError(f"unknown correlation keys: {sorted(unknown)}")
    token = _correlation.set({**_correlation.get(), **{k: str(v) for k, v in ids.items() if v is not None}})
    try:
        yield
    finally:
        _correlation.reset(token)


def correlation() -> Mapping[str, str]:
    return _correlation.get()


# --- Redaction (E-036): applied to every log line and every audit payload before it is written. ---

REDACTED = "[REDACTED]"
# Keys whose values are never kept, whatever they contain.
_SENSITIVE_KEY = re.compile(
    r"pass(word|wd|phrase)?|pwd|secret|token|authorization|cookie|(?:api|private|signing|access|encryption)[-_]?key"
    r"|credential|session|otp|signature|refresh",
    re.IGNORECASE,
)
# The name in a (name, value) pair, such as a header or a command-line option. Paths and sentences are not names.
_PAIR_NAME = re.compile(r"[\w-]{1,64}")
# What follows `name=` or `"name":`. Every repeat is possessive (`*+`), so no input makes the match backtrack. A quoted
# value is taken whole, or to the end of its line when the quote never closes. Inside escaped JSON the quote is `\"`;
# one with more backslashes belongs to the value. An unquoted value goes on over spaces and `,;&` until the next pair, a
# quote, a closing bracket or the end of the line; an opening bracket of nested data is not a value.
_WORD = r"(?:[^\s&;,\"'}\]]|[}\]]++(?![\s&;,\"']|\Z))++"
_GAP = r"(?:[^\S\r\n]|[&;,])++(?![\w.-]++\s*+[=:])"
_VALUE = (
    r"[\\\"']{0,8}+\s*+[=:]{1,2}+>?+\s*+(?:b?(?:"
    r"(?P<quote>\\{1,8}+[\"'])(?s:(?!(?<!\\)(?P=quote)).)*+(?P=quote)"
    r"|\"(?:[^\"\\]|\\[\s\S])*+\"|'(?:[^'\\]|\\[\s\S])*+'|[\\\"'][^\r\n]*+)"
    rf"|(?![{{\[](?:[\s\"'{{\[\]}}\\]|\Z))(?:{_GAP})?+{_WORD}(?:{_GAP}{_WORD})*+)"
)
# Values that look like credentials or personal data, wherever they appear in text.
_SENSITIVE_TEXT = re.compile(
    r"(?i:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"  # Authorization header values
    r"|(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"  # JWT
    r"|\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}"  # provider API keys (sk-..., sk-ant-...)
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"  # GitHub tokens
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"  # Slack tokens
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"  # AWS access key IDs
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"  # the whole block
    r"|(?i:authorization|cookie)[\\\"']{0,8}+\s*+[=:]\s*+[^\r\n]++"  # headers with any scheme, up to the line end
    # name=value and "name": "value". `credential_class` and the like name a kind of credential, not a value.
    r"|(?i:(?:password|passwd|passphrase|pwd|secret|(?:api|private|signing|access|encryption)[-_]?key)[\w-]{0,64}+"
    r"|credentials?(?!_(?:class|sweep|source)\b)(?:[-_][\w-]{0,64}+)?|token(?:[-_][\w-]{0,64}+)?"
    r"|pass|session(?:[-_]?id)?|signature|refresh)" + _VALUE + r"|(?m:^[ \t]*+DETAIL:.*$)"  # PostgreSQL prints the row
    r"|\bhv[sbr]\.[\w-]{8,}|\bGOCSPX-[\w-]{8,}"  # OpenBao/Vault tokens, Google client secrets
    r"|\b1//[0-9A-Za-z_-]{20,}|\bya29\.[0-9A-Za-z_-]+|\b4/0A[0-9A-Za-z_-]{10,}"  # Google refresh/access/auth code
    r"|(?:^|(?<=[?&]))code=[^&\s]+"  # OAuth authorization code in a query string
    r"|(?<=://)[^/\s:@]*:[^/\s]+@"  # user:password in a URL or DSN; the user may be empty, the password hold '@'
    r"|(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"  # email addresses (personal data)
)


def _text(value: object) -> str:
    """str() that cannot fail: an error inside a log call makes `logging` print the raw arguments to stderr."""
    try:
        return str(value)
    except Exception:
        return f"<unprintable {type(value).__name__}>"


def _redact_str(value: str) -> tuple[str, int]:
    return _SENSITIVE_TEXT.subn(REDACTED, value)


def redact(value: Any) -> tuple[Any, int]:
    """Return a copy of `value` (str, dict, list, tuple or scalar) with secrets replaced, and the hit count."""
    if isinstance(value, str):
        return _redact_str(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        suffixes: dict[str, int] = {}
        hits = 0
        for key, item in value.items():
            text = key.decode("utf-8", "replace") if isinstance(key, bytes) else _text(key)
            clean_key, n = _redact_str(text)
            hits += n
            if clean_key in out:
                base = clean_key
                suffix = suffixes.get(base, 2)
                while (clean_key := f"{base}#{suffix}") in out:
                    suffix += 1
                suffixes[base] = suffix + 1
            if _SENSITIVE_KEY.search(text) and item not in (None, ""):
                out[clean_key], hits = REDACTED, hits + 1
            else:
                out[clean_key], n = redact(item)
                hits += n
        return out, hits
    if isinstance(value, list | tuple):
        if len(value) == 2 and isinstance(value[0], str | bytes) and value[1] not in (None, "", b""):
            name = value[0].decode("utf-8", "replace") if isinstance(value[0], bytes) else value[0]
            if _PAIR_NAME.fullmatch(name) and _SENSITIVE_KEY.search(name):
                clean_name, n = _redact_str(name)
                return [clean_name, REDACTED], n + 1
        pairs = [redact(item) for item in value]
        return [item for item, _ in pairs], sum(n for _, n in pairs)
    if value is None or isinstance(value, int | float):  # bool is an int
        return value, 0
    return redact(_text(value))  # bytes, sets, UUIDs, dates and objects: redact their text form


def _message(record: logging.LogRecord) -> str:
    try:
        return record.getMessage()
    except Exception:  # arguments that do not fit the format: logging would print them raw to stderr
        return _text(record.msg)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Caller fields come first so they cannot overwrite the reserved keys (level, msg, correlation IDs).
        entry: dict[str, Any] = {
            **getattr(record, "fields", {}),
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": _message(record),
            "request_id": None,
            **correlation(),
        }
        entry.pop("redactions", None)
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        entry, hits = redact(entry)
        if hits:
            entry["redactions"] = hits  # health signal: how often something sensitive reached a log call
        return json.dumps(entry, default=str)


def _trace_id(traceparent: str) -> str:
    match = _TRACEPARENT.fullmatch(traceparent)
    if match and match[1] != "0" * 32 and match[2] != "0" * 16:
        return match[1]
    return secrets.token_hex(16)


class RequestIdMiddleware:
    """Sets request and trace IDs for the request; continues an incoming W3C trace when the header is valid."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        incoming = request.headers.get("X-Request-ID", "")
        request_id = incoming if _SAFE_ID.fullmatch(incoming) else uuid.uuid4().hex
        trace_id = _trace_id(request.headers.get("traceparent", ""))
        start = time.monotonic()
        with correlate(request_id=request_id, trace_id=trace_id):
            response = self.get_response(request)
            response["X-Request-ID"] = request_id
            # shortcut: no span export yet; the response names this hop so callers can join traces.
            response["traceparent"] = f"00-{trace_id}-{secrets.token_hex(8)}-01"
            logger.info(
                "request",
                extra={
                    "fields": {
                        "method": request.method,
                        "path": request.path,
                        "status": response.status_code,
                        "duration_ms": round((time.monotonic() - start) * 1000, 1),
                        **getattr(request, "log_fields", {}),  # person, tenant and profile IDs (R0-004)
                    }
                },
            )
            return response
