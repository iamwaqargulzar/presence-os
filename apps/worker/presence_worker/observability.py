"""Structured JSON logs and redaction for the worker, standard library only.

Same line format and rules as presence_core.observability, which the worker cannot import because it needs Django.
Keep the two pattern lists in step."""

import json
import logging
import os
import re
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

REDACTED = "[REDACTED]"
# Keys whose values are never kept, whatever they contain.
_SENSITIVE_KEY = re.compile(
    r"pass(?:word|wd|phrase)|secret|token|authorization|cookie|api[-_]?key|credential|private[-_]?key|session"
    r"|signature|refresh",
    re.IGNORECASE,
)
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
    r"|(?i:authorization)[\"']?\s*[=:]\s*[^\r\n\"']+"  # Authorization with any scheme, up to the line end
    r"|(?i:(?:set-)?cookie)[\"']?\s*[=:]\s*[^\r\n]+"  # Cookie / Set-Cookie, up to the line end
    r"|(?i:pass(?:word|wd|phrase)?|secret|token|api[-_]?key|session(?:id)?|signature|credential|refresh)"
    r"[\"']?\s*[=:]\s*[\"']?[^\s&;,\"']+"  # key=value pairs, also JSON-quoted
    r"|\b1//[0-9A-Za-z_-]{20,}|\bya29\.[0-9A-Za-z_-]+|\b4/0A[0-9A-Za-z_-]{10,}"  # Google refresh/access/auth code
    r"|(?:^|(?<=[?&]))code=[^&\s]+"  # OAuth authorization code in a query string
    r"|(?<=://)[^/\s:@]+:[^/\s@]+@"  # user:password in a URL or DSN
    r"|(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"  # email addresses (personal data)
)


def redact(value: Any, max_depth: int = 12) -> Any:
    """Return a JSON-ready copy with secrets replaced. Containers nested deeper than max_depth are redacted."""
    if isinstance(value, str):
        return _SENSITIVE_TEXT.sub(REDACTED, value)
    if value is None or isinstance(value, int | float):  # bool is an int
        return value
    if not isinstance(value, Mapping | list | tuple):
        return redact(str(value))  # bytes, sets, UUIDs, dates and objects: redact their text form
    if max_depth <= 0:
        return REDACTED
    if not isinstance(value, Mapping):
        return [redact(item, max_depth - 1) for item in value]
    out: dict[str, Any] = {}
    for key, item in value.items():
        text_key = key.decode("utf-8", "replace") if isinstance(key, bytes) else str(key)
        sensitive = _SENSITIVE_KEY.search(text_key) and item not in (None, "")
        safe_key = redact(text_key)
        if safe_key in out:
            n = 2
            while f"{safe_key}#{n}" in out:
                n += 1
            safe_key = f"{safe_key}#{n}"
        out[safe_key] = REDACTED if sensitive else redact(item, max_depth - 1)
    return out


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
            "msg": redact(record.getMessage()),
        }
        if record.exc_info and record.exc_info[0]:
            entry["error"] = redact(f"{record.exc_info[0].__name__}: {record.exc_info[1]}")
        return json.dumps(entry)


def configure_logging(level: str | None = None) -> None:
    """Send every logger to stdout as JSON. Safe to call twice: it replaces the root handlers."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    level = (level or os.environ.get("PRESENCE_LOG_LEVEL") or "INFO").upper()
    logging.basicConfig(level=level, handlers=[handler], force=True)
