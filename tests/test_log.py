"""Unit tests for primer.common.log.

Covers ``configure_logging()`` and the two formatters
(:class:`_JsonFormatter` and :class:`_DevFormatter`).
"""

from __future__ import annotations

import io
import json
import logging
import logging.handlers

import pytest

from primer.common.log import configure_logging
from primer.observability.log_buffer import LogBuffer, SessionIdFilter


@pytest.fixture(autouse=True)
def _reset_logging():
    """Reset the root logger before and after each test so configurations
    don't leak between tests."""
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    yield
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in saved_handlers:
        root.addHandler(h)
    root.setLevel(saved_level)


def _capture_to_buf(json_format: bool) -> tuple[logging.Logger, io.StringIO]:
    """Configure logging then attach an extra StringIO handler that uses
    the same formatter so we can capture log output for assertions."""
    configure_logging(json_format=json_format)
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    root_handler = logging.getLogger().handlers[0]
    handler.setFormatter(root_handler.formatter)
    logging.getLogger().addHandler(handler)
    return logging.getLogger("primer.test"), buf


# ============================================================================
# configure_logging — idempotency, level, format selection
# ============================================================================


class TestConfigureLogging:
    def test_default_invocation(self):
        configure_logging()
        root = logging.getLogger()
        # The stream handler and the diagnostics ring buffer: the buffer is
        # the second root handler, installed once (the self-repair read).
        assert len(root.handlers) == 2
        assert isinstance(root.handlers[0], logging.StreamHandler)
        assert isinstance(root.handlers[1], LogBuffer)
        assert root.level == logging.INFO

    def test_idempotent_does_not_stack_handlers(self):
        configure_logging()
        configure_logging()
        configure_logging()
        root = logging.getLogger()
        assert len(root.handlers) == 2, "the handlers stay the stream handler and the buffer"
        # The buffer is the process-wide singleton: reconfiguring must not
        # stack a fresh SessionIdFilter on it per call.
        buffer = root.handlers[1]
        assert sum(1 for f in buffer.filters if isinstance(f, SessionIdFilter)) == 1

    def test_level_kwarg(self):
        configure_logging(level=logging.DEBUG)
        assert logging.getLogger().level == logging.DEBUG

    def test_botocore_is_kept_at_info_even_at_debug(self):
        """Review of #899, item 4: botocore's DEBUG lines carry every S3 request's signature, the access key id (SigV4 ``Credential=``) and
        the metadata headers (an artifact's filename). Like httpx, botocore and aiobotocore stay at INFO whatever the application level."""
        names = ("botocore", "aiobotocore")
        saved = [logging.getLogger(n).level for n in names]
        try:
            configure_logging(level=logging.DEBUG)
            assert [logging.getLogger(n).level for n in names] == [logging.INFO, logging.INFO]
            configure_logging(level=logging.WARNING)
            assert [logging.getLogger(n).level for n in names] == [logging.WARNING, logging.WARNING]
        finally:
            for name, level in zip(names, saved, strict=True):
                logging.getLogger(name).setLevel(level)

    def test_json_format_default_uses_json_formatter(self):
        configure_logging()
        root_handler = logging.getLogger().handlers[0]
        assert root_handler.formatter.__class__.__name__ == "_JsonFormatter"

    def test_dev_format_uses_dev_formatter(self):
        configure_logging(json_format=False)
        root_handler = logging.getLogger().handlers[0]
        assert root_handler.formatter.__class__.__name__ == "_DevFormatter"

    def test_default_handler_is_stream_handler(self):
        configure_logging()
        h = logging.getLogger().handlers[0]
        assert isinstance(h, logging.StreamHandler)
        assert not isinstance(h, logging.handlers.RotatingFileHandler)

    def test_file_path_uses_rotating_file_handler(self, tmp_path):
        log_file = tmp_path / "app.log"
        configure_logging(file_path=log_file)
        h = logging.getLogger().handlers[0]
        assert isinstance(h, logging.handlers.RotatingFileHandler)
        # Closing matters on Windows so the temp dir can be cleaned up.
        h.close()

    def test_file_path_writes_records(self, tmp_path):
        log_file = tmp_path / "app.log"
        configure_logging(file_path=log_file, json_format=True)
        logger = logging.getLogger("primer.test")
        logger.info("hello-from-file")
        for h in logging.getLogger().handlers:
            h.flush()
            h.close()
        data = log_file.read_text(encoding="utf-8").strip()
        record = json.loads(data)
        assert record["message"] == "hello-from-file"

    def test_file_path_creates_parent_directory(self, tmp_path):
        log_file = tmp_path / "nested" / "deeper" / "app.log"
        configure_logging(file_path=log_file)
        logging.getLogger("primer.test").info("create-parents")
        for h in logging.getLogger().handlers:
            h.flush()
            h.close()
        assert log_file.exists()


# ============================================================================
# JSON formatter — required fields, extras, exception traceback
# ============================================================================


class TestJsonFormatter:
    def test_required_fields_present(self):
        logger, buf = _capture_to_buf(json_format=True)
        logger.info("hello")
        record = json.loads(buf.getvalue().strip())
        assert record["level"] == "INFO"
        assert record["logger"] == "primer.test"
        assert record["message"] == "hello"
        assert "timestamp" in record

    def test_timestamp_is_iso_8601_utc(self):
        logger, buf = _capture_to_buf(json_format=True)
        logger.info("x")
        record = json.loads(buf.getvalue().strip())
        assert "T" in record["timestamp"]
        assert record["timestamp"].endswith("+00:00")

    def test_extra_fields_propagate(self):
        logger, buf = _capture_to_buf(json_format=True)
        logger.info("hello", extra={"request_id": "req_abc", "model": "gpt-4"})
        record = json.loads(buf.getvalue().strip())
        assert record["request_id"] == "req_abc"
        assert record["model"] == "gpt-4"

    def test_non_colliding_extra_passes_through(self):
        # Sanity: a non-colliding extra key just lands in the payload
        # alongside the reserved fields.
        logger, buf = _capture_to_buf(json_format=True)
        logger.info("hello", extra={"custom": "x"})
        record = json.loads(buf.getvalue().strip())
        assert record["level"] == "INFO"
        assert record["custom"] == "x"

    def test_extra_cannot_overwrite_payload_keys(self):
        # The four payload keys ('timestamp', 'level', 'logger',
        # 'message') must never be silently overwritten by an extra
        # with the same name. 'message' is protected by being in
        # _RESERVED_RECORD_ATTRS; 'level', 'logger', 'timestamp' are
        # protected by the explicit `if key in payload` guard in
        # _JsonFormatter.format.
        logger, buf = _capture_to_buf(json_format=True)
        logger.info(
            "hello",
            extra={
                "level": "HACKED",
                "logger": "evil.module",
                "timestamp": "1970-01-01T00:00:00+00:00",
            },
        )
        record = json.loads(buf.getvalue().strip())
        assert record["level"] == "INFO"
        assert record["logger"] == "primer.test"
        assert record["timestamp"] != "1970-01-01T00:00:00+00:00"
        assert "T" in record["timestamp"]  # real ISO 8601, not the hacked value

    def test_exception_traceback_included(self):
        logger, buf = _capture_to_buf(json_format=True)
        try:
            raise ValueError("bang")
        except ValueError:
            logger.exception("oh no")
        record = json.loads(buf.getvalue().strip())
        assert record["level"] == "ERROR"
        assert "traceback" in record
        assert "ValueError: bang" in record["traceback"]

    def test_no_traceback_key_without_exc_info(self):
        logger, buf = _capture_to_buf(json_format=True)
        logger.info("nothing wrong")
        record = json.loads(buf.getvalue().strip())
        assert "traceback" not in record

    def test_non_serializable_extras_handled_via_default_str(self):
        class Opaque:
            def __repr__(self) -> str:
                return "<Opaque>"

        logger, buf = _capture_to_buf(json_format=True)
        logger.info("x", extra={"thing": Opaque()})
        record = json.loads(buf.getvalue().strip())
        assert record["thing"] == "<Opaque>"


# ============================================================================
# Dev formatter — human-readable single-line output
# ============================================================================


class TestDevFormatter:
    def test_basic_format(self):
        logger, buf = _capture_to_buf(json_format=False)
        logger.info("hello")
        line = buf.getvalue().strip()
        assert "[INFO]" in line
        assert "primer.test" in line
        assert line.endswith("hello")

    def test_warning_level_in_output(self):
        logger, buf = _capture_to_buf(json_format=False)
        logger.warning("careful")
        assert "[WARNING]" in buf.getvalue()

    def test_exception_traceback_inline(self):
        logger, buf = _capture_to_buf(json_format=False)
        try:
            raise RuntimeError("bang")
        except RuntimeError:
            logger.exception("oh no")
        output = buf.getvalue()
        assert "[ERROR]" in output
        assert "RuntimeError: bang" in output


# ============================================================================
# SEC-06: credentials carried in URLs never reach the log
# ============================================================================


_GEMINI_KEY = "AIzaSyD-GEMINI-SECRET-KEY"
_BOT_TOKEN = "123456789:AAF-telegram_SECRET-token"
_WEBHOOK_TOKEN = "0123456789abcdef0123456789abcdef"


def _configured_stream(json_format: bool = True) -> io.StringIO:
    """configure_logging(), then point ITS handler (filters and all) at a
    buffer: the redaction must be part of the configured pipeline, not
    something a test-only handler adds."""
    configure_logging(json_format=json_format)
    buf = io.StringIO()
    logging.getLogger().handlers[0].setStream(buf)
    return buf


@pytest.fixture
def access_logger_reaches_root():
    """uvicorn.access, and its parent uvicorn, as bare loggers that propagate to the root handler, put back afterwards. A test that reads the
    root handler must not depend on what ran before it in the same worker: the in-process mock OAuth and LLM servers build uvicorn.Config,
    whose logging config gives both loggers their own handler with propagate=False, and access_log=False empties uvicorn.access (that is how
    uvicorn silences access lines: it writes them only when the logger has handlers). Both stay that way for the rest of the process."""
    loggers = [logging.getLogger(name) for name in ("uvicorn", "uvicorn.access")]
    saved = [(lg.level, lg.propagate, list(lg.handlers), lg.disabled) for lg in loggers]
    for lg in loggers:
        lg.setLevel(logging.NOTSET)
        lg.propagate = True
        lg.handlers = []
        lg.disabled = False
    try:
        yield loggers[1]
    finally:
        for lg, (level, propagate, handlers, disabled) in zip(loggers, saved, strict=True):
            lg.setLevel(level)
            lg.propagate = propagate
            lg.handlers = handlers
            lg.disabled = disabled


class TestUrlSecretRedaction:
    @pytest.mark.parametrize("json_format", [True, False])
    def test_httpx_request_line_for_gemini_hides_the_key(self, json_format):
        import httpx

        buf = _configured_stream(json_format)
        url = httpx.URL(
            "https://generativelanguage.googleapis.com/v1beta/models",
            params={"key": _GEMINI_KEY, "pageSize": 1000},
        )
        # The exact call httpx makes for every request, at INFO.
        logging.getLogger("httpx").info(
            'HTTP Request: %s %s "%s %d %s"',
            "GET", url, "HTTP/1.1", 200, "OK",
        )
        out = buf.getvalue()
        assert "HTTP Request: GET" in out
        assert _GEMINI_KEY not in out
        assert "pageSize=1000" in out
        assert "key=[REDACTED]" in out

    def test_telegram_bot_url_hides_the_token(self):
        buf = _configured_stream()
        logging.getLogger("httpx").info(
            'HTTP Request: %s %s "%s %d %s"', "POST",
            f"https://api.telegram.org/bot{_BOT_TOKEN}/getUpdates",
            "HTTP/1.1", 200, "OK",
        )
        out = buf.getvalue()
        assert _BOT_TOKEN not in out
        assert "AAF-telegram_SECRET-token" not in out
        assert "/bot[REDACTED]/getUpdates" in out

    @pytest.mark.parametrize("key", [
        "token", "access_token", "api_key", "apikey", "client_secret",
    ])
    def test_query_credentials_in_a_plain_message_are_hidden(self, key):
        buf = _configured_stream()
        logging.getLogger("primer.test").warning(
            "probe failed for https://h.example/x?a=1&%s=S3CR3T-VAL&b=2", key,
        )
        out = buf.getvalue()
        assert "S3CR3T-VAL" not in out
        assert "a=1" in out and "b=2" in out

    def test_exception_text_with_a_credential_url_is_hidden(self):
        buf = _configured_stream()
        try:
            raise RuntimeError(
                "Client error '401 Unauthorized' for url "
                f"'https://generativelanguage.googleapis.com/v1beta/models?key={_GEMINI_KEY}'"
            )
        except RuntimeError:
            logging.getLogger("primer.test").exception("discovery failed")
        out = buf.getvalue()
        assert "401 Unauthorized" in out
        assert _GEMINI_KEY not in out

    # The password a Base URL carries (ticket 01a11c0d): httpx prints the
    # whole URL, userinfo included, in an error ("Server error '500 ...' for
    # url 'http://user:pw@host/v1/models'") and in its INFO request line.
    @pytest.mark.parametrize("userinfo", [
        "svc:s3cr3t-pw",
        "token-only",
        # httpx writes the password's "@" as %40 and keeps an apostrophe raw.
        "us'er:p%40ss",
        # A raw "@" in the password: the userinfo runs to the LAST "@" before
        # the path, not the first one.
        "us'er:p@ss",
    ])
    def test_userinfo_in_a_url_is_hidden(self, userinfo):
        from primer.common.log import redact_url_secrets

        text = (
            "openai-compatible probe failed: HTTPStatusError: Server error "
            f"'500 Internal Server Error' for url 'http://{userinfo}@127.0.0.1:8123/v1/models'"
        )
        out = redact_url_secrets(text)
        for secret in ("s3cr3t-pw", "token-only", "p%40ss", "p@ss", "us'er"):
            assert secret not in out
        assert "Server error '500 Internal Server Error' for url " in out
        assert "http://[REDACTED]@127.0.0.1:8123/v1/models'" in out

    @pytest.mark.parametrize("scheme", ["HTTP", "https", "git+ssh", "mongodb+srv", "postgresql+asyncpg", "redis"])
    def test_userinfo_is_hidden_whatever_the_scheme(self, scheme):
        """A scheme may be upper case or carry ``+``: the pattern is not tied to http."""
        from primer.common.log import redact_url_secrets

        out = redact_url_secrets(f"failed {scheme}://svc:s3cr3t-pw@db.example:5432/app")
        assert "s3cr3t-pw" not in out
        assert out == f"failed {scheme}://[REDACTED]@db.example:5432/app"

    # The redactor runs on EVERY log record, including uvicorn.access, which logs the request path of an unauthenticated request. A pattern that is
    # quadratic on a run of scheme characters ("a.a.a." makes each letter a new word start) let one GET stall the event loop (#580 review, B1): 100k
    # characters took 24 s against 0.4 ms before the userinfo pattern.
    _HOSTILE = [
        ("letters and dots", "a." * 20_000),
        ("letters and plus signs", "a+" * 20_000),
        ("letters and dashes", "a-" * 20_000),
        ("a scheme-like run ending in ://", "a." * 20_000 + "://"),
        ("a scheme and a long authority with no @", "a://" + "b" * 40_000),
        ("many schemes", "a://" * 10_000),
        ("a request path", "GET /" + "a." * 20_000 + " HTTP/1.1"),
        # The substring test ("@" and "://" both present) skips every input above, so the regex's own class is only exercised by text that holds BOTH
        # (the #580 review r2): without these, putting "+ . -" back in the scheme class stays green.
        ("an @ then a scheme-like run ending in ://", "@" + "a." * 20_000 + "://"),
        ("a path with @ and :// then a run", "/x@y://" + "a." * 20_000),
        ("a request path with @ and ://", "GET /x@y://" + "a." * 20_000 + " HTTP/1.1"),
        ("plus signs with @ and ://", "x@y://" + "a+" * 20_000),
        ("dashes with @ and ://", "x@y://" + "a-" * 20_000),
        # The MCP OAuth callback rule (audit G4-13) runs only on text that holds its path.
        ("many callback queries", "/oauth/callback?" * 10_000),
        ("a callback query of many parameters", "/oauth/callback?" + "code=a&state=b&" * 10_000),
        ("a callback query of ampersands", "/oauth/callback?code=" + "&" * 40_000),
        # The canvas file token rule (pivot P5 S6) runs on every record; its token class holds "." and its end is a lookahead.
        ("a canvas file token of dots", "/canvas/sessions/s1/files/" + "a." * 20_000),
        ("many canvas file paths", "/canvas/sessions/s1/files/" * 10_000),
        ("a canvas file path with a long session id", "/canvas/sessions/" + "s" * 40_000 + "/files/abcd"),
    ]

    @pytest.mark.parametrize("name,text", _HOSTILE, ids=[case[0] for case in _HOSTILE])
    def test_the_redactor_is_linear_on_hostile_input(self, name, text):
        import time

        from primer.common.log import redact_url_secrets

        started = time.perf_counter()
        redact_url_secrets(text)
        took = time.perf_counter() - started

        assert took < 1.0, f"{name}: {took:.2f}s for {len(text)} characters"

    @pytest.mark.parametrize("path", ["/" + "a." * 20_000, "/x@y://" + "a." * 20_000], ids=["plain path", "path with @ and ://"])
    def test_a_hostile_request_path_does_not_stall_the_log_call(self, path, access_logger_reaches_root):
        import time

        buf = _configured_stream()
        started = time.perf_counter()
        logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:5555", "GET", path, "1.1", 404)
        took = time.perf_counter() - started

        assert took < 1.0, f"{took:.2f}s"
        assert buf.getvalue()

    def test_text_that_cannot_hold_userinfo_is_returned_as_it_is(self):
        from primer.common.log import redact_url_secrets

        for text in ("no url here", "http://host/path", "someone@example.com", "a" * 1000):
            assert redact_url_secrets(text) == text

    def test_userinfo_with_no_path_is_hidden(self):
        from primer.common.log import redact_url_secrets

        out = redact_url_secrets("connect to http://svc:s3cr3t-pw@127.0.0.1:8123 failed")
        assert "s3cr3t-pw" not in out
        assert out == "connect to http://[REDACTED]@127.0.0.1:8123 failed"

    @pytest.mark.parametrize("text", [
        # An "@" after the authority is not userinfo.
        "https://example.com/users/a@b",
        "http://host:80?mail=a@b.com",
        "http://host:80#frag@x",
        # Not a URL with an authority.
        "mailto:someone@example.com",
        "contact someone@example.com about http://host:80/x",
        "http://[::1]:8080/x",
    ])
    def test_an_at_sign_that_is_not_userinfo_is_left_alone(self, text):
        from primer.common.log import redact_url_secrets

        assert redact_url_secrets(text) == text

    def test_masking_userinfo_twice_changes_nothing(self):
        from primer.common.log import redact_url_secrets

        once = redact_url_secrets("for url 'http://svc:s3cr3t-pw@h.example/v1'")
        assert redact_url_secrets(once) == once

    def test_httpx_request_line_with_userinfo_hides_the_password(self):
        import httpx

        buf = _configured_stream()
        url = httpx.URL("http://svc:s3cr3t-pw@127.0.0.1:8123/v1/models")
        logging.getLogger("httpx").info(
            'HTTP Request: %s %s "%s %d %s"',
            "GET", url, "HTTP/1.1", 500, "Internal Server Error",
        )
        out = buf.getvalue()
        assert "HTTP Request: GET" in out
        assert "s3cr3t-pw" not in out
        assert "http://[REDACTED]@127.0.0.1:8123/v1/models" in out

    def test_exception_text_with_userinfo_is_hidden(self):
        buf = _configured_stream()
        try:
            raise RuntimeError(
                "Server error '500 Internal Server Error' for url "
                "'http://svc:s3cr3t-pw@127.0.0.1:8123/v1/models'"
            )
        except RuntimeError:
            logging.getLogger("primer.test").exception("probe failed")
        out = buf.getvalue()
        assert "500 Internal Server Error" in out
        assert "s3cr3t-pw" not in out

    def test_uvicorn_access_line_masks_the_webhook_token(self):
        """uvicorn.access logs through uvicorn's own handler (propagate
        False), so the redaction sits on the logger itself, and must keep
        the 5-tuple args uvicorn's AccessFormatter unpacks."""
        from uvicorn.logging import AccessFormatter

        configure_logging()
        access = logging.getLogger("uvicorn.access")
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(AccessFormatter(
            '%(client_addr)s - "%(request_line)s" %(status_code)s',
            use_colors=False,
        ))
        saved = (list(access.handlers), access.propagate, access.level)
        access.handlers = [handler]
        access.propagate = False
        access.setLevel(logging.INFO)
        try:
            access.info(
                '%s - "%s %s HTTP/%s" %d', "10.0.0.1:5555", "POST",
                f"/v1/webhooks/{_WEBHOOK_TOKEN}?x=1", "1.1", 202,
            )
        finally:
            access.handlers, access.propagate, access.level = saved
        out = buf.getvalue()
        assert _WEBHOOK_TOKEN not in out
        assert "/v1/webhooks/***cdef?x=1" in out
        assert "202" in out

    def test_uvicorn_access_line_masks_the_canvas_file_token(self):
        """A canvas file URL (pivot P5 S6) is its own credential, so its token is masked like a webhook's: the last 4 characters stay
        for correlation, and the dots between the token's parts do not end the mask (review of #908, round 2)."""
        from uvicorn.logging import AccessFormatter

        from primer.canvas.files import mint_file_url

        url = mint_file_url("s3cret", "ses-01a1", "assets/c.png")
        token = url.rsplit("/", 1)[1]
        assert "." in token
        configure_logging()
        access = logging.getLogger("uvicorn.access")
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False))
        saved = (list(access.handlers), access.propagate, access.level)
        access.handlers = [handler]
        access.propagate = False
        access.setLevel(logging.INFO)
        try:
            access.info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:5555", "GET", url, "1.1", 200)
        finally:
            access.handlers, access.propagate, access.level = saved
        out = buf.getvalue()
        assert token not in out and token.split(".")[0] not in out and token.split(".")[-1] not in out
        assert f"/canvas/sessions/ses-01a1/files/***{token[-4:]} HTTP/1.1" in out

    @pytest.mark.parametrize("token_end, after", [
        ("p0", ""), ("p0", "?x=1"), ("p0", " HTTP/1.1"), ("p0", '"'), ("x-", ""), ("x-", " HTTP/1.1"), ("_-", '"'),
    ])
    def test_a_canvas_file_token_is_masked_to_its_end(self, token_end, after):
        """A token may end in "-" (base64url): the mask runs to the last token character, whatever follows, and keeps only 4."""
        from primer.common.log import redact_url_secrets

        token = "eyJzIjoiczEiLCJwIjoiYS5wbmcifQ.aBcD9w.Q1w2E3r4T5y6U7i8O9" + token_end
        assert redact_url_secrets(f"/canvas/sessions/s1/files/{token}{after}") == f"/canvas/sessions/s1/files/***{token[-4:]}{after}"

    def test_the_frame_url_is_left_alone(self):
        from primer.common.log import redact_url_secrets

        assert redact_url_secrets("/canvas/frame?v=0123456789abcdef") == "/canvas/frame?v=0123456789abcdef"

    def test_uvicorn_access_line_masks_the_oauth_callback_code_and_state(self):
        """Audit G4-13: the access line of an MCP OAuth callback carries the authorization code and the state; both are masked there, and a
        ``code`` or ``state`` parameter on any other path is left alone."""
        from uvicorn.logging import AccessFormatter

        configure_logging()
        access = logging.getLogger("uvicorn.access")
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False))
        saved = (list(access.handlers), access.propagate, access.level)
        access.handlers = [handler]
        access.propagate = False
        access.setLevel(logging.INFO)
        try:
            access.info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:5555", "GET",
                        "/v1/toolsets/kb/oauth/callback?code=AUTHCODE-123456&state=STATE-abcdefgh&iss=https%3A%2F%2Fas.example", "1.1", 303)
            access.info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:5555", "GET", "/v1/lookup?code=python&state=open", "1.1", 200)
        finally:
            access.handlers, access.propagate, access.level = saved
        out = buf.getvalue()
        assert "AUTHCODE-123456" not in out and "STATE-abcdefgh" not in out
        assert "/v1/toolsets/kb/oauth/callback?code=[REDACTED]&state=[REDACTED]&iss=https%3A%2F%2Fas.example" in out
        assert "/v1/lookup?code=python&state=open" in out

    def test_the_oauth_callback_masking_covers_any_order_and_a_full_url(self):
        from primer.common.log import redact_credentials

        line = 'HTTP Request: GET https://primer.example/v1/toolsets/a%2Fb/oauth/callback?state=S1-xyz&error=access_denied&code=C1-xyz "HTTP/1.1 303"'
        masked = redact_credentials(line)
        assert "S1-xyz" not in masked and "C1-xyz" not in masked and "error=access_denied" in masked
        assert redact_credentials(masked) == masked

    def test_a_raising_str_in_an_arg_does_not_escape_to_the_caller(self):
        """Filters run outside Handler.handleError's guard: a raising
        __str__ inside the filter would surface at the logger.info call."""
        class _Boom:
            def __str__(self) -> str:
                raise RuntimeError("no str for you")

        _configured_stream()
        # Must not raise. (The formatter's own str() failure is logging's
        # business: Handler.handleError reports it on stderr.)
        logging.getLogger("primer.test").info("value %s", _Boom())

    def test_a_raising_str_in_a_non_str_msg_does_not_escape(self):
        class _Boom:
            def __str__(self) -> str:
                raise RuntimeError("no str for you")

        _configured_stream()
        logging.getLogger("primer.test").warning(_Boom())

    def test_string_extras_are_redacted(self):
        """errors.py logs extra={'path': request.url.path} on a 500; on
        /v1/webhooks/<token> that is the capability."""
        buf = _configured_stream(json_format=True)
        logging.getLogger("primer.test").error(
            "unhandled exception in API request",
            extra={
                "path": f"/v1/webhooks/{_WEBHOOK_TOKEN}",
                "upstream": f"https://g.example/m?key={_GEMINI_KEY}",
                "count": 3,
            },
        )
        out = buf.getvalue()
        assert _WEBHOOK_TOKEN not in out and _GEMINI_KEY not in out
        record = json.loads(out.strip())
        assert record["path"] == "/v1/webhooks/***cdef"
        assert record["count"] == 3

    def test_underscore_attributes_are_left_alone(self):
        """'_'-prefixed record attributes are private to a handler or
        library (and never emitted by _JsonFormatter): not rewritten."""
        from primer.common.log import _URL_SECRET_FILTER

        value = f"https://g.example/m?key={_GEMINI_KEY}"
        record = logging.LogRecord(
            "primer.test", logging.INFO, __file__, 1, "msg", None, None,
        )
        record._private = value
        record.public = value
        _URL_SECRET_FILTER.filter(record)
        assert record._private == value
        assert _GEMINI_KEY not in record.public

    def test_a_non_str_msg_without_args_is_redacted(self):
        """logger.warning(exc): msg is the exception object itself."""
        buf = _configured_stream()
        logging.getLogger("primer.test").warning(RuntimeError(
            f"failed for url 'https://g.example/m?key={_GEMINI_KEY}'"
        ))
        out = buf.getvalue()
        assert "failed for url" in out
        assert _GEMINI_KEY not in out


def test_python_m_primer_api_configures_logging(monkeypatch):
    """`python -m primer.api` must install the same redacting pipeline as
    `primer api`, or its uvicorn access line logs webhook tokens."""
    import primer.api.__main__ as entry

    calls: list[dict] = []
    monkeypatch.setattr(
        entry, "configure_logging", lambda **kw: calls.append(kw),
    )
    monkeypatch.setattr(entry, "create_app", lambda config: object())
    monkeypatch.setattr(entry.uvicorn, "run", lambda *a, **kw: None)
    entry.main()
    assert len(calls) == 1
    assert calls[0]["level"] in (
        logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR,
    )
