"""Stdlib logging configuration: the application calls :func:`configure_logging` once; library code never does.

JSON lines by default, or a readable dev format. It configures the root logger, so dependencies are covered. Credentials
in URLs are masked on the configured handler and on uvicorn's own loggers.
"""

from __future__ import annotations

import base64
import json
import logging
import logging.handlers
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# Standard LogRecord attributes — anything else on the record came from
# ``extra={...}`` and should be emitted as a top-level JSON field.
_RESERVED_RECORD_ATTRS = frozenset({
    "name", "msg", "args", "asctime", "levelname", "levelno", "pathname",
    "filename", "module", "exc_info", "exc_text", "stack_info", "lineno",
    "funcName", "created", "msecs", "relativeCreated", "thread",
    "threadName", "processName", "process", "message", "taskName",
})


#: What stands in for a secret value in any text the server writes. A served row's mask, which a save sends back to mean
#: "unchanged", is another word.
REDACTED = "[REDACTED]"

# Credentials that travel in URLs: httpx logs request URLs at INFO and uvicorn logs request paths.
_URL_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Query-string credentials. A backslash ends the value (in a JSON string the URL's closing quote is escaped), except a
    # four-digit unicode escape, which json.dumps writes for each non-ASCII character of a secret.
    (
        re.compile(
            r"(?i)([?&](?:key|api_key|apikey|api-key|token|access_token|"
            r"refresh_token|id_token|client_secret|secret|password)=)"
            r"(?:[^&#\s'\"<>\\]|\\(?=u[0-9A-Fa-f]{4}))+"
        ),
        r"\1" + REDACTED,
    ),
    # Telegram Bot API: https://api.telegram.org/bot<id>:<secret>/method
    (re.compile(r"(/bot)\d+:[A-Za-z0-9_-]+"), r"\1" + REDACTED),
    # Webhook capability tokens: keep the last 4 chars for correlation.
    (
        re.compile(r"(/v1/webhooks/)[A-Za-z0-9_-]*([A-Za-z0-9_-]{4})\b"),
        r"\1" + REDACTED + r"\2",
    ),
    # A canvas file URL's capability token (the route takes no cookie): itsdangerous, so it holds "." and may end in "-".
    # The last 4 characters stay for correlation.
    (
        re.compile(r"(/canvas/sessions/[^/\s'\"<>\\?#]{1,256}/files/)[A-Za-z0-9_.-]*([A-Za-z0-9_-]{4})(?![A-Za-z0-9_.-])"),
        r"\1" + REDACTED + r"\2",
    ),
    # An artifact's content address, a credential in the same way.
    (re.compile(r"(/a/_content/)[A-Za-z0-9_.-]*([A-Za-z0-9_-]{4})(?![A-Za-z0-9_.-])"), r"\1" + REDACTED + r"\2"),
)

# URL userinfo (httpx prints a Base URL whole): up to the LAST "@" before "/", "?" or "#", as a password may hold one.
# The scheme class has no "+.-": each would add a word start and make the match QUADRATIC, on every log record.
_USERINFO = re.compile(r'(\b[a-z][a-z0-9]*://)[^/?#\s"]*@', re.IGNORECASE)


# The ``code`` and ``state`` of an OAuth or SSO callback are capabilities until spent; masked on those paths only. The
# query ends at a quote, a space, ``#``, ``<``, ``>`` or a backslash.
_OAUTH_CALLBACK_QUERY = re.compile(r"(/oauth/callback\?|/auth/sso/[^/\s'\"<>\\?#]{1,256}/callback\?)([^\s'\"<>#\\]*)")
_OAUTH_CALLBACK_SECRET = re.compile(r"(?i)((?:^|&)(?:code|state)=)[^&]*")


def _mask_oauth_callback(match: re.Match[str]) -> str:
    return match.group(1) + _OAUTH_CALLBACK_SECRET.sub(r"\1" + REDACTED, match.group(2))


def redact_url_secrets(text: str) -> str:
    """Mask URL-borne credentials in ``text``."""
    # Userinfo needs both "://" and "@": a substring test is far cheaper than the regex on the text of every record.
    if "@" in text and "://" in text:
        text = _USERINFO.sub(r"\1" + REDACTED + "@", text)
    if "/callback?" in text:
        text = _OAUTH_CALLBACK_QUERY.sub(_mask_oauth_callback, text)
    for pattern, repl in _URL_SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


# Bearer (8+ characters) and Basic tokens in free text; Basic only when it decodes to ``user:password``, so prose such
# as "Basic authentication" stays.
_BEARER = re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_BASIC = re.compile(r"(?i)(\bbasic\s+)([A-Za-z0-9+/]{4,}={0,2})")


def _mask_basic(match: re.Match[str]) -> str:
    """``Basic <token>`` with the token masked when it is base64 of printable ``user:password``-shaped text; any other word is left as it was."""
    token = match.group(2)
    try:
        decoded = base64.b64decode(token + "=" * (-len(token) % 4), validate=True).decode("utf-8")
    except ValueError:                                  # not base64 (binascii.Error), or not text (UnicodeDecodeError): both are ValueErrors
        return match.group(0)
    return match.group(1) + REDACTED if ":" in decoded and decoded.isprintable() else match.group(0)


def redact_credentials(text: str) -> str:
    """``text`` with URL-borne credentials and Bearer / Basic tokens masked, for text from a library or peer.

    A configured key of any other shape is ``primer.llm._failure.scrub``'s job.
    """
    return _BASIC.sub(_mask_basic, _BEARER.sub(r"\1" + REDACTED, redact_url_secrets(text)))


def _redact_arg(arg: Any) -> Any:
    if arg is None or isinstance(arg, (bool, int, float)):
        return arg
    try:
        text = str(arg)
    except Exception:  # noqa: BLE001 - a raising __str__ is the formatter's to report
        # Filters run outside Handler.handleError's guard, so a raise
        # here would escape to the logger.info() caller. Keep the arg.
        return arg
    redacted = redact_credentials(text)
    # Only replace the arg when something was masked, so %r / %d
    # formatting of ordinary args is untouched.
    return redacted if redacted != text else arg


class _UrlSecretFilter(logging.Filter):
    """Masks credentials in a record's message, args, extras and exception text before any formatter sees them.

    Args are rewritten one by one: uvicorn's AccessFormatter unpacks a 5-tuple of them.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        # Filters run outside Handler.handleError's guard: nothing in here
        # may raise into the caller of logger.info().
        try:
            self._mask_secret_values(record)
            self._redact(record)
        except Exception:  # noqa: BLE001 - never break the caller's log call
            pass
        return True

    def _mask_secret_values(self, record: logging.LogRecord) -> None:
        """Mask the values a secret resolution has in flight, wherever the record carries them."""
        from primer.secret.placeholders import mask_values

        if isinstance(record.msg, str):
            record.msg = mask_values(record.msg)
        for key, value in list(record.__dict__.items()):
            # '_'-prefixed attributes are private to a handler or library
            # and never emitted by _JsonFormatter.
            if (
                key in _RESERVED_RECORD_ATTRS
                or key.startswith("_")
                or not isinstance(value, str)
            ):
                continue
            record.__dict__[key] = mask_values(value)
        if isinstance(record.args, tuple):
            record.args = tuple(
                mask_values(a) if isinstance(a, str) else a for a in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                k: mask_values(v) if isinstance(v, str) else v
                for k, v in record.args.items()
            }
        if record.exc_text:
            record.exc_text = mask_values(record.exc_text)

    def _redact(self, record: logging.LogRecord) -> None:
        if isinstance(record.msg, str):
            record.msg = redact_credentials(record.msg)
        elif not record.args:
            # logger.warning(exc): the message is the object's str().
            record.msg = _redact_arg(record.msg)
        # String extras (extra={"path": request.url.path}) are emitted
        # verbatim by _JsonFormatter.
        for key, value in list(record.__dict__.items()):
            # '_'-prefixed attributes are private to a handler or library
            # and never emitted by _JsonFormatter.
            if (
                key in _RESERVED_RECORD_ATTRS
                or key.startswith("_")
                or not isinstance(value, str)
            ):
                continue
            record.__dict__[key] = redact_credentials(value)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _redact_arg(v) for k, v in record.args.items()}
        if record.args:
            # A URL split across the format string and args shows only once formatted: collapse it (never uvicorn's access args).
            try:
                message = record.getMessage()
            except Exception:  # noqa: BLE001 - a bad format is logging's to report
                message = None
            if message is not None:
                redacted = redact_credentials(message)
                if redacted != message:
                    record.msg, record.args = redacted, None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(
                record.exc_info,
            )
        if record.exc_text:
            record.exc_text = redact_credentials(record.exc_text)
            # exc_text is formatted here from exc_info, after _mask_secret_values
            # ran: an in-flight value in the traceback text is masked now.
            from primer.secret.placeholders import mask_values

            record.exc_text = mask_values(record.exc_text)


_URL_SECRET_FILTER = _UrlSecretFilter()


class _NoFrameDumps(logging.Filter):
    """Drop the websockets library's DEBUG lines: they print every frame, terminal input and environment values included."""

    _LIBRARY = f"{os.sep}websockets{os.sep}"

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno > logging.DEBUG or self._LIBRARY not in record.pathname


_NO_FRAME_DUMPS = _NoFrameDumps()

# These loggers have their own handlers (propagate=False), so the filter goes on each of them.
_SELF_HANDLED_LOGGERS = ("uvicorn.access", "uvicorn.error")


class _JsonFormatter(logging.Formatter):
    """Hand-rolled JSON log formatter — no extra runtime dependency."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        # Pull caller-provided extras (anything passed via extra={...}).
        for key, value in record.__dict__.items():
            if key in _RESERVED_RECORD_ATTRS or key.startswith("_"):
                continue
            # Extras must not overwrite payload keys that are not reserved record attributes.
            if key in payload:
                continue
            payload[key] = value
        if record.exc_info:
            # exc_text is the (redacted) text _UrlSecretFilter cached.
            payload["traceback"] = (
                record.exc_text or self.formatException(record.exc_info)
            )
        # An extra that is a dict, list or object is rendered only here, so mask the finished line too (it stays valid JSON).
        return redact_credentials(json.dumps(payload, default=str))


class _DevFormatter(logging.Formatter):
    """Human-readable single-line formatter for local development."""

    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )


def configure_logging(
    *,
    level: int = logging.INFO,
    json_format: bool = True,
    file_path: str | Path | None = None,
    file_max_bytes: int = 10 * 1024 * 1024,
    file_backup_count: int = 5,
    log_buffer_records: int = 5000,
) -> None:
    """Replace the root logger's handlers.

    ``file_path`` writes a rotating file instead of stderr. ``log_buffer_records`` sizes the diagnostics ring buffer, only
    when this call creates it.
    """
    root = logging.getLogger()
    # Idempotent — drop existing handlers rather than stacking new ones.
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler: logging.Handler
    if file_path is not None:
        path = Path(file_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            path,
            maxBytes=file_max_bytes,
            backupCount=file_backup_count,
            encoding="utf-8",
        )
    else:
        handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_JsonFormatter() if json_format else _DevFormatter())
    handler.addFilter(_URL_SECRET_FILTER)
    root.addHandler(handler)
    # The diagnostics ring buffer (redacted, capped), for the self-repair tools. Imported here: primer.observability
    # imports this module.
    from primer.observability.log_buffer import SessionIdFilter, get_log_buffer

    buffer = get_log_buffer(maxlen=log_buffer_records)
    # The buffer is a process-wide singleton: add the session stamp once, or each reconfiguration stacks another.
    if not any(isinstance(f, SessionIdFilter) for f in buffer.filters):
        buffer.addFilter(SessionIdFilter())
    root.addHandler(buffer)
    for name in _SELF_HANDLED_LOGGERS:
        logger_ = logging.getLogger(name)
        if _URL_SECRET_FILTER not in logger_.filters:
            logger_.addFilter(_URL_SECRET_FILTER)
    logging.getLogger("uvicorn.error").addFilter(_NO_FRAME_DUMPS)  # addFilter adds one filter once
    root.setLevel(level)

    # Noise floors, even at DEBUG: one line per statement or frame; botocore also writes signatures, key ids and file names,
    # and httpx2 (google-genai 3.x) every request URL. Set a logger explicitly to override.
    _noisy_loggers = (
        "aiosqlite", "asyncio", "httpcore", "httpx",
        "botocore", "aiobotocore", "httpcore2", "httpx2",
    )
    for name in _noisy_loggers:
        logging.getLogger(name).setLevel(max(level, logging.INFO))
