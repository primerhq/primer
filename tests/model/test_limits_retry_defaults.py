"""The ``Limits`` retry settings: ``max_retries`` 3 quick retries,
``retry_delay_seconds`` 5.0 and ``retry_backoff_seconds`` 300.0 by
default, and the optional ``connection_attempts`` input alias (attempts
in total, stored as ``max_retries = connection_attempts - 1``; never a
field of its own, so ``model_dump`` keeps the exact seven ``Limits``
keys). ``retry_backoff_max_seconds`` is gone: input carrying it is
dropped silently.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from primer.model.provider import Limits


def test_the_retry_defaults_are_the_connection_attempt_policy() -> None:
    lim = Limits(max_concurrency=1)
    assert lim.max_retries == 3, "the initial attempt + 3 retries (4 attempts in all)"
    assert lim.retry_delay_seconds == 5.0
    assert lim.retry_backoff_seconds == 300.0


def test_the_serialized_model_keeps_its_exact_seven_fields() -> None:
    lim = Limits(max_concurrency=1)
    assert set(lim.model_dump()) == {
        "max_concurrency",
        "request_timeout_seconds",
        "connect_timeout_seconds",
        "total_timeout_seconds",
        "max_retries",
        "retry_delay_seconds",
        "retry_backoff_seconds",
    }
    assert len(lim.model_dump()) == 7


def test_a_negative_retry_delay_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Limits(max_concurrency=1, retry_delay_seconds=-1.0)


def test_retry_backoff_max_seconds_is_dropped_from_input() -> None:
    source = {
        "max_concurrency": 1,
        "retry_backoff_max_seconds": 16.0,
        "max_retries": 2,
    }
    snapshot = dict(source)
    lim = Limits.model_validate(source)
    assert source == snapshot, "the validator copies the input, it never mutates it"
    assert "retry_backoff_max_seconds" not in lim.model_dump()
    assert lim.max_retries == 2


def test_connection_attempts_maps_to_max_retries_minus_one() -> None:
    lim = Limits.model_validate({"max_concurrency": 1, "connection_attempts": 5})
    assert lim.max_retries == 4
    assert "connection_attempts" not in lim.model_dump()


def test_connection_attempts_of_one_is_a_single_attempt() -> None:
    lim = Limits.model_validate({"max_concurrency": 1, "connection_attempts": 1})
    assert lim.max_retries == 0


def test_a_none_connection_attempts_is_ignored() -> None:
    lim = Limits.model_validate(
        {"max_concurrency": 1, "connection_attempts": None, "max_retries": 7}
    )
    assert lim.max_retries == 7


def test_connection_attempts_overrides_a_missing_max_retries_but_not_an_explicit_one() -> None:
    lim = Limits.model_validate(
        {"max_concurrency": 1, "connection_attempts": 4, "max_retries": 3}
    )
    assert lim.max_retries == 3, "an explicit max_retries that agrees is kept as-is"


def test_a_conflicting_connection_attempts_and_max_retries_is_rejected() -> None:
    with pytest.raises(
        ValidationError, match="connection_attempts and max_retries disagree"
    ):
        Limits.model_validate(
            {"max_concurrency": 1, "connection_attempts": 4, "max_retries": 5}
        )


@pytest.mark.parametrize("bad", [0, -1, 2.0, "3", True, False])
def test_a_non_integer_or_too_small_connection_attempts_is_rejected(bad) -> None:
    with pytest.raises(
        ValidationError, match="connection_attempts must be an integer >= 1"
    ):
        Limits.model_validate({"max_concurrency": 1, "connection_attempts": bad})


def test_the_alias_works_on_a_full_provider_row() -> None:
    from primer.model.providers.llm import LLMProvider

    row = LLMProvider.model_validate({
        "id": "p",
        "provider": "openchat",
        "config": {"url": "http://p.local:8000/v1"},
        "models": [{"name": "m"}],
        "limits": {"max_concurrency": 1, "connection_attempts": 2},
    })
    assert row.limits.max_retries == 1
    assert set(row.limits.model_dump()) == set(Limits.model_fields), (
        "the alias never becomes an eighth serialized field"
    )


def test_a_stored_row_with_retry_backoff_max_seconds_stays_readable() -> None:
    from primer.model.providers.llm import LLMProvider

    row = LLMProvider.model_validate({
        "id": "p",
        "provider": "openchat",
        "config": {"url": "http://p.local:8000/v1"},
        "models": [{"name": "m"}],
        "limits": {
            "max_concurrency": 1,
            "retry_backoff_max_seconds": 16.0,
        },
    })
    assert "retry_backoff_max_seconds" not in row.limits.model_dump()
    assert row.limits.retry_backoff_seconds == 300.0
