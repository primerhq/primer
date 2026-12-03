"""Log records are masked of in-flight secret values (spec 2.2: logs and events mask resolved values)."""

import logging

import pytest

from primer.common.log import _URL_SECRET_FILTER
from primer.secret.placeholders import secret_redaction

VALUE = "s3cr3t-value-42"


@pytest.fixture()
def logger() -> logging.Logger:
    # A logger-level filter runs in Logger._log before any handler, so the
    # mutated record reaches caplog's handler masked (a handler's filter
    # would not: NullHandler.handle is a no-op).
    log = logging.getLogger("primer.test.secret_values")
    log.addFilter(_URL_SECRET_FILTER)
    log.setLevel(logging.INFO)
    yield log
    log.removeFilter(_URL_SECRET_FILTER)


@pytest.mark.asyncio
async def test_a_record_inside_the_context_is_masked(
    logger: logging.Logger, caplog
) -> None:
    with caplog.at_level(logging.INFO):
        with secret_redaction([VALUE]):
            logger.info("cmd: %s", f"echo {VALUE}")
            logger.info("meta", extra={"command": f"echo {VALUE}"})
    assert VALUE not in caplog.text
    record = caplog.records[-1]
    assert VALUE not in record.__dict__.get("command", "")


@pytest.mark.asyncio
async def test_a_record_outside_the_context_keeps_its_text(
    logger: logging.Logger, caplog
) -> None:
    with caplog.at_level(logging.INFO):
        logger.info("cmd: %s", f"echo {VALUE}")
    assert f"echo {VALUE}" in caplog.text


@pytest.mark.asyncio
async def test_a_traceback_inside_the_context_is_masked(
    logger: logging.Logger, caplog
) -> None:
    # The filter pre-formats exc_text from exc_info (before any handler's
    # format would) and masks it there, so the traceback text the handler
    # serves carries the placeholder-free mask.
    with caplog.at_level(logging.INFO):
        with secret_redaction([VALUE]):
            try:
                raise RuntimeError(f"token is {VALUE}")
            except RuntimeError:
                logger.exception("failed")
    record = caplog.records[-1]
    assert record.exc_text
    assert VALUE not in record.exc_text
    assert "***" in record.exc_text
