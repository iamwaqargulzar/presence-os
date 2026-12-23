"""Structured JSON logs and redaction for the worker, standard library only.

Same line format and rules as presence_core.observability, which the worker cannot import because it needs Django.
Keep the two pattern lists in step."""

import json
import logging
import math
import os
import re
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

REDACTED = "[REDACTED]"
_CONTAINERS = (Mapping, list, tuple, set, frozenset)
# Keys whose values are never kept, whatever they contain.
_SENSITIVE_KEY = re.compile(
    r"pass(?:word|wd|phrase)|secret|token|authorization|cookie|api[-_]?key|credential|private[-_]?key|session"
    r"|signature|refresh|(?:access|signing|encryption)[-_]?key",
    re.IGNORECASE,
)
_CREDENTIAL_NAME = (
    r"pass(?:word|wd|phrase)?|token|session(?:id)?|signature|credential|refresh|secret"
    r"|(?:api|secret|access|signing|encryption|private)[-_]?key"
)
_ASSIGN = r"\\*+[\"']?\s*[=:]\s*"  # = or : after a name that may be quoted, also inside escaped JSON
_PRINTF = re.compile(
    r"%(?:\((?P<key>[^)]+)\))?(?P<flags>[#0\- +]*)(?P<width>\*|\d+)?"
    r"(?:\.(?P<prec>\*|\d+))?[hlL]?(?P<conv>[diouxXeEfFgGcrsa%])"
)
_SENSITIVE_PREFIX = re.compile(rf"(?i:authorization|{_CREDENTIAL_NAME})[\w-]{{0,40}}{_ASSIGN}(?:b?\\*+[\"'])?$")
# Values that look like credentials or personal data, wherever they appear in text.
_SENSITIVE_TEXT = re.compile(
    r"(?i:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"  # Authorization header values
    # JWT. The lookbehind allows one start per run of token characters, so repeated "eyJ" cannot backtrack.
    r"|(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}"
    r"|\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}"  # provider API keys (sk-..., sk-ant-...)
    r"|\bAIza[A-Za-z0-9_-]{30,}"  # Google API keys
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"  # GitHub tokens
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"  # Slack tokens
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"  # AWS access key IDs
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[^-]*"  # the key body too, not only its header
    # Quoted value: up to the matching unescaped quote, or the end of the text if it never closes.
    rf"|(?i:authorization|{_CREDENTIAL_NAME}){_ASSIGN}b?(?P<quote>\\*+[\"'])(?s:(?!(?<!\\)(?P=quote)).)*+(?P=quote)?"
    rf"|(?i:authorization){_ASSIGN}[^\r\n]+"  # Authorization with any scheme, up to the line end
    r"|(?i:(?:set-)?cookie)[\"']?\s*[=:]\s*[^\r\n]+"  # Cookie / Set-Cookie, up to the line end
    rf"|(?i:{_CREDENTIAL_NAME}){_ASSIGN}(?:[\[({{][^\])}}]*+"
    r"|[^\s&;\"'\r\n}\]]++(?:[ \t]++(?![A-Za-z_][\w-]{0,40}\s*[=:])[^\s&;\"'\r\n}\]]++)*+)"  # key=value pairs
    r"|\bhv[sbr]\.[A-Za-z0-9_-]{8,}|\bGOCSPX-[A-Za-z0-9_-]{8,}"  # OpenBao/Vault tokens, Google OAuth client secrets
    r"|\b1//[0-9A-Za-z_-]{20,}|\bya29\.[0-9A-Za-z_-]+|\b4/0A[0-9A-Za-z_-]{10,}"  # Google refresh/access/auth code
    r"|(?:^|(?<=[?&]))code=[^&\s]+"  # OAuth authorization code in a query string
    r"|(?<=://)[^/\s:@]*:[^/\s]+@"  # user:password in a URL or DSN; the user may be empty
    r"|(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"  # email addresses (personal data)
)


def safe_text(value: object) -> str:
    """str() that cannot fail, so a broken __str__ never hides the event being logged."""
    try:
        return value.decode("utf-8", "replace") if isinstance(value, bytes | bytearray) else str(value)
    except Exception:
        return f"<unprintable {type(value).__name__}>"


def redact_exception(err: BaseException) -> str:
    """Redact an exception structurally before it turns into text, so container args cannot leak credentials."""
    if type(err).__str__ is BaseException.__str__ and err.args:
        redacted_args = redact(err.args)
        raw = safe_text(redacted_args[0]) if len(redacted_args) == 1 else safe_text(tuple(redacted_args))
        return str(redact(raw))
    return str(redact(safe_text(err)))


def _is_secret(key: object, item: object) -> bool:
    return bool(_SENSITIVE_KEY.search(safe_text(key))) and item not in (None, "")


def redact(value: Any, max_depth: int = 12) -> Any:
    """Return a JSON-ready copy with secrets replaced. Containers nested deeper than max_depth are redacted."""
    if isinstance(value, str):
        return _SENSITIVE_TEXT.sub(REDACTED, value)
    if isinstance(value, BaseException):
        return redact_exception(value)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)  # JSON has no NaN or Infinity
    if value is None or isinstance(value, int | float):  # bool is an int
        return value
    if not isinstance(value, _CONTAINERS):
        return redact(safe_text(value))  # bytes, UUIDs, dates and objects: redact their text form
    if max_depth <= 0:
        return REDACTED
    if not isinstance(value, Mapping):
        items = list(value)
        # A (name, value) pair, such as an HTTP header.
        if len(items) == 2 and isinstance(items[0], str | bytes) and _is_secret(*items):
            return [redact(items[0]), REDACTED]
        return [redact(item, max_depth - 1) for item in items]
    out: dict[str, Any] = {}
    for key, item in value.items():
        safe_key = redact(safe_text(key))
        if safe_key in out:
            n = 2
            while f"{safe_key}#{n}" in out:
                n += 1
            safe_key = f"{safe_key}#{n}"
        out[safe_key] = REDACTED if _is_secret(key, item) else redact(item, max_depth - 1)
    return out


def _format_printf(template: str, args: Any) -> str:
    """Format `%` placeholders while redacting any argument directly preceded by a sensitive key assignment."""
    matches = list(_PRINTF.finditer(template))
    has_named = any(m.group("key") is not None for m in matches if m.group("conv") != "%")
    if isinstance(args, Mapping) and has_named:
        safe_map = redact(args)
        out: list[str] = []
        pos = 0
        for match in matches:
            literal = template[pos : match.start()]
            out.append(literal)
            pos = match.end()
            if match.group("conv") == "%":
                out.append("%")
                continue
            key = match.group("key")
            if key is None:
                raise TypeError("mapping formatting requires named keys")
            if _SENSITIVE_PREFIX.search(literal):
                _ = safe_map[key]  # preserve KeyError on missing keys
                out.append(REDACTED)
            else:
                out.append(match.group(0) % safe_map)
        out.append(template[pos:])
        return "".join(out)

    seq = args if isinstance(args, tuple) else (args,)
    idx = 0
    out = []
    pos = 0
    for match in matches:
        literal = template[pos : match.start()]
        out.append(literal)
        pos = match.end()
        if match.group("conv") == "%":
            out.append("%")
            continue
        if match.group("key") is not None:
            raise TypeError("format requires a mapping")
        consumed: list[Any] = []
        if match.group("width") == "*":
            consumed.append(seq[idx])
            idx += 1
        if match.group("prec") == "*":
            consumed.append(seq[idx])
            idx += 1
        val = seq[idx]
        idx += 1
        if _SENSITIVE_PREFIX.search(literal):
            out.append(REDACTED)
        else:
            if isinstance(val, _CONTAINERS) or (
                isinstance(val, BaseException) and type(val).__str__ is BaseException.__str__
            ):
                val = redact(val)
            consumed.append(val)
            out.append(match.group(0) % (tuple(consumed) if len(consumed) > 1 else consumed[0]))
    if idx != len(seq):
        raise TypeError("not all arguments converted during string formatting")
    out.append(template[pos:])
    return "".join(out)


def _message(record: logging.LogRecord) -> str:
    """The formatted message. Containers and sensitive `%` args are redacted before they become text."""
    text = record.msg if isinstance(record.msg, str) else safe_text(redact(record.msg))
    if record.args:
        try:
            text = _format_printf(text, record.args)
        except Exception:  # wrong placeholders or a broken __str__
            text += " <unprintable arguments>"
    return str(redact(text))


class JsonFormatter(logging.Formatter):
    """One JSON object per line; json.dumps escapes any newline inside a value."""

    def format(self, record: logging.LogRecord) -> str:
        fields = getattr(record, "fields", None)
        entry: dict[str, Any] = redact(fields) if isinstance(fields, Mapping) else {}
        # Set after the caller's fields, so those cannot overwrite them.
        entry |= {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": _message(record),
        }
        if record.exc_info and record.exc_info[0]:
            err = record.exc_info[1]
            detail = redact_exception(err) if err is not None else ""
            entry["error"] = f"{record.exc_info[0].__name__}: {detail}"
        return json.dumps(entry, allow_nan=False)


def configure_logging(level: str | None = None) -> None:
    """Send every logger to stdout as JSON. Safe to call twice: it replaces the root handlers."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    level = (level or os.environ.get("PRESENCE_LOG_LEVEL") or "INFO").upper()
    logging.basicConfig(level=level, handlers=[handler], force=True)
