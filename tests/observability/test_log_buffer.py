"""Unit tests for primer.observability.log_buffer (self-repair Task 1)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from primer.observability.log_buffer import (
    LogBuffer,
    SessionIdFilter,
    current_session,
    get_log_buffer,
)


def _record(
    message: str,
    *,
    level: int = logging.INFO,
    name: str = "primer.test",
    created: float | None = None,
    **extra: object,
) -> logging.LogRecord:
    record = logging.LogRecord(
        name=name,
        level=level,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=None,
        exc_info=None,
    )
    if created is not None:
        record.created = created
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_buffer_keeps_the_last_n() -> None:
    buffer = LogBuffer(maxlen=3)
    for word in ("one", "two", "three", "four", "five"):
        buffer.emit(_record(word))
    records = buffer.records()
    assert [r["message"] for r in records] == ["three", "four", "five"]


def test_filters_narrow_the_result() -> None:
    base = 1_700_000_000.0
    buffer = LogBuffer(maxlen=10)
    buffer.emit(_record("plain info", created=base))
    buffer.emit(
        _record(
            "worker error boom",
            level=logging.ERROR,
            created=base + 1,
            session_id="ses_test",
            otelTraceID="a" * 32,
        )
    )
    buffer.emit(
        _record("plain info two", name="primer.worker.lease", created=base + 2)
    )

    assert len(buffer.records()) == 3
    # min_level (by name).
    assert [r["message"] for r in buffer.records(min_level="ERROR")] == [
        "worker error boom",
    ]
    assert [r["message"] for r in buffer.records(min_level="WARNING")] == [
        "worker error boom",
    ]
    # logger prefix.
    assert [r["message"] for r in buffer.records(logger_prefix="primer.worker")] == [
        "plain info two",
    ]
    # contains.
    assert [r["message"] for r in buffer.records(contains="boom")] == [
        "worker error boom",
    ]
    # session id and trace id (the correlation attributes on the record).
    assert [r["message"] for r in buffer.records(session_id="ses_test")] == [
        "worker error boom",
    ]
    assert [r["message"] for r in buffer.records(trace_id="a" * 32)] == [
        "worker error boom",
    ]
    # since.
    since = datetime.fromtimestamp(base + 1.5, tz=timezone.utc)
    assert [r["message"] for r in buffer.records(since=since)] == ["plain info two"]
    # limit keeps the newest of the filtered result.
    assert [r["message"] for r in buffer.records(limit=1)] == ["plain info two"]


def test_huge_message_is_capped() -> None:
    buffer = LogBuffer(maxlen=3)
    buffer.emit(_record("x" * 1_000_000))
    records = buffer.records()
    assert len(records) == 1
    assert len(records[0]["message"]) == 8192


def test_planted_secret_is_redacted() -> None:
    token = "dummytoken123456"
    buffer = LogBuffer(maxlen=3)
    buffer.emit(_record(f"upstream said Bearer {token}"))
    message = buffer.records()[0]["message"]
    assert token not in message
    assert "[REDACTED]" in message


def _through_a_logger(log) -> list[dict]:
    """Run ``log(logger)`` with a buffer as the logger's only handler; what the buffer kept."""
    buffer = LogBuffer(maxlen=10)
    logger = logging.getLogger("primer.test.exceptions")
    logger.addHandler(buffer)
    logger.propagate = False
    try:
        log(logger)
    finally:
        logger.removeHandler(buffer)
        logger.propagate = True
    return buffer.records()


def test_a_logged_exception_is_kept_with_its_traceback_redacted(capsys) -> None:
    token = "dummytoken123456"

    def log(logger: logging.Logger) -> None:
        try:
            raise ValueError(f"upstream said Bearer {token}")
        except ValueError:
            logger.exception("the turn failed")

    (stored,) = _through_a_logger(log)
    assert stored["message"] == "the turn failed"
    assert "Traceback (most recent call last)" in stored["exception"] and "ValueError" in stored["exception"]
    assert token not in stored["exception"] and "[REDACTED]" in stored["exception"]
    assert "Logging error" not in capsys.readouterr().err  # what handleError prints


def test_exc_info_with_no_exception_adds_no_traceback(capsys) -> None:
    (stored,) = _through_a_logger(lambda logger: logger.warning("nothing was raised", exc_info=True))
    assert "exception" not in stored
    assert "Logging error" not in capsys.readouterr().err


def test_session_id_is_stamped() -> None:
    buffer = LogBuffer(maxlen=10)
    buffer.addFilter(SessionIdFilter())
    logger = logging.getLogger("primer.test.session_stamp")
    logger.setLevel(logging.INFO)
    logger.addHandler(buffer)
    try:
        logger.info("outside the turn")
        with current_session("sess-x"):
            logger.info("inside the turn")
        logger.info("already stamped", extra={"session_id": "ses_pre"})
    finally:
        logger.removeHandler(buffer)
    by_message = {r["message"]: r for r in buffer.records()}
    assert by_message["outside the turn"]["session_id"] is None
    assert by_message["inside the turn"]["session_id"] == "sess-x"
    # A record that already carries a session_id keeps it.
    assert by_message["already stamped"]["session_id"] == "ses_pre"


def test_get_log_buffer_returns_a_singleton() -> None:
    assert get_log_buffer() is get_log_buffer()
