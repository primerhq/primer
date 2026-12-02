"""Transport-level retry for LLM streams.

The split under test: a transport failure (dropped connection, timeout,
5xx, 429) is replayed; an API answering "no" (bad request, unsupported
content, bad credentials) is not, because replaying reproduces the same
rejection and only delays the error.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from primer.llm._retry import backoff_delay, is_retryable, stream_with_retry
from primer.model.chat import Done, Error as ChatError, StreamStart, TextDelta
from primer.model.except_ import (
    AuthenticationError,
    BadRequestError,
    NetworkError,
    ProviderTimeoutError,
    RateLimitError,
    ServerError,
    UnsupportedContentError,
)


async def _noop_sleep(_seconds: float) -> None:
    """Collapse backoff so the tests do not actually wait."""
    return None


def _ok_events() -> list:
    return [
        StreamStart(model="m"),
        TextDelta(text="hi", index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ]


def _make_source(scripts: list):
    """Build an ``open_stream`` that plays one script per attempt.

    Each entry is either a list of events to yield or an exception to raise.
    """
    attempts = {"n": 0}

    def _open() -> AsyncIterator:
        idx = min(attempts["n"], len(scripts) - 1)
        attempts["n"] += 1
        script = scripts[idx]

        async def _gen():
            if isinstance(script, BaseException):
                raise script
            for ev in script:
                yield ev

        return _gen()

    return _open, attempts


async def _drain(agen) -> list:
    return [e async for e in agen]


def _run(open_stream, *, max_retries=2):
    return stream_with_retry(
        open_stream,
        provider_id="p1",
        provider_kind="anthropic",
        max_retries=max_retries,
        base_backoff_seconds=0.0,
        max_backoff_seconds=0.0,
        sleep=_noop_sleep,
    )


class TestClassification:
    @pytest.mark.parametrize("exc", [
        NetworkError("dropped"),
        ProviderTimeoutError("stalled"),
        ServerError("502"),
        RateLimitError("429"),
    ])
    def test_transport_failures_are_retryable(self, exc) -> None:
        assert is_retryable(exc) is True

    @pytest.mark.parametrize("exc", [
        AuthenticationError("401"),
        BadRequestError("400"),
        UnsupportedContentError("no images"),
        ValueError("programmer bug"),
    ])
    def test_api_answers_and_bugs_are_not(self, exc) -> None:
        assert is_retryable(exc) is False


class TestBackoff:
    def test_grows_exponentially_within_the_equal_jitter_range(self) -> None:
        """Equal jitter: the draw is over [0.5 * ceiling, ceiling] - the
        lower half is guaranteed (a near-zero draw once exhausted every
        attempt in under a second during an upstream restart), and the
        jitter above it keeps turns out of lockstep."""
        for attempt, ceiling in [(1, 1.0), (2, 2.0), (3, 4.0)]:
            for _ in range(50):
                delay = backoff_delay(attempt, base=1.0, cap=60.0)
                assert 0.5 * ceiling <= delay <= ceiling

    def test_respects_the_cap(self) -> None:
        for _ in range(50):
            assert backoff_delay(10, base=1.0, cap=3.0) <= 3.0
            assert backoff_delay(10, base=1.0, cap=3.0) >= 1.5

    def test_a_zero_base_or_cap_waits_nothing(self) -> None:
        for attempt in (1, 2, 3):
            assert backoff_delay(attempt, base=0.0, cap=8.0) == 0.0
            assert backoff_delay(attempt, base=1.0, cap=0.0) == 0.0


class TestRetryBehaviour:
    async def test_transport_failure_is_replayed(self) -> None:
        open_stream, attempts = _make_source([NetworkError("dropped"), _ok_events()])
        events = await _drain(_run(open_stream))
        assert attempts["n"] == 2
        assert [type(e).__name__ for e in events] == ["StreamStart", "TextDelta", "Done"]

    async def test_api_rejection_is_not_replayed(self) -> None:
        open_stream, attempts = _make_source([BadRequestError("400"), _ok_events()])
        with pytest.raises(BadRequestError):
            await _drain(_run(open_stream))
        assert attempts["n"] == 1, "an explicit rejection must not be retried"

    async def test_gives_up_after_max_retries(self) -> None:
        open_stream, attempts = _make_source([NetworkError("dropped")])
        with pytest.raises(NetworkError):
            await _drain(_run(open_stream, max_retries=2))
        assert attempts["n"] == 3, "initial attempt plus two retries"

    async def test_max_retries_zero_disables_retry(self) -> None:
        open_stream, attempts = _make_source([NetworkError("dropped")])
        with pytest.raises(NetworkError):
            await _drain(_run(open_stream, max_retries=0))
        assert attempts["n"] == 1


class TestExhaustedRetryWording:
    """Retries spent: the error says how many attempts ran, so an operator
    does not think a single connect failed when four already did."""

    async def test_an_exhausted_raised_error_counts_the_attempts(self) -> None:
        open_stream, attempts = _make_source([NetworkError("dropped")])
        with pytest.raises(NetworkError) as info:
            await _drain(_run(open_stream, max_retries=3))
        assert attempts["n"] == 4, "initial attempt plus 3 retries"
        assert info.value.message == "dropped (after 4 attempts)"

    async def test_an_exhausted_raised_error_keeps_its_cause(self) -> None:
        cause = ValueError("tcp reset")

        def _open():
            async def _gen():
                if False:
                    yield  # an async generator that raises before any yield
                raise NetworkError("dropped", cause=cause) from cause

            return _gen()

        with pytest.raises(NetworkError) as info:
            await _drain(_run(_open, max_retries=1))
        assert info.value.message == "dropped (after 2 attempts)"
        assert info.value.__cause__ is cause

    async def test_a_single_attempt_raises_without_the_suffix(self) -> None:
        open_stream, attempts = _make_source([NetworkError("dropped")])
        with pytest.raises(NetworkError) as info:
            await _drain(_run(open_stream, max_retries=0))
        assert attempts["n"] == 1
        assert info.value.message == "dropped", (
            "max_retries=0 made ONE attempt; '(after 1 attempts)' would lie"
        )

    async def test_a_suffix_already_in_the_message_is_not_doubled(self) -> None:
        open_stream, _ = _make_source(
            [NetworkError("dropped (after 3 attempts)")]
        )
        with pytest.raises(NetworkError) as info:
            await _drain(_run(open_stream, max_retries=2))
        assert info.value.message == "dropped (after 3 attempts)"

    async def test_an_exhausted_yielded_terminal_error_counts_the_attempts(self) -> None:
        open_stream, attempts = _make_source(
            [[ChatError(message="dropped", fatal=True, code="network_error")]]
        )
        events = await _drain(_run(open_stream, max_retries=2))
        assert attempts["n"] == 3, "initial attempt plus 2 retries"
        assert [type(e).__name__ for e in events] == ["Error"]
        assert events[0].message == "dropped (after 3 attempts)"

    async def test_a_single_attempt_yielded_terminal_error_has_no_suffix(self) -> None:
        open_stream, attempts = _make_source(
            [[ChatError(message="dropped", fatal=True, code="network_error")]]
        )
        events = await _drain(_run(open_stream, max_retries=0))
        assert attempts["n"] == 1
        assert events[0].message == "dropped"

    async def test_a_replayed_then_recovered_stream_never_gets_the_suffix(self) -> None:
        """The suffix is an exhaustion marker: a retry that SUCCEEDS is just
        a retry."""
        open_stream, attempts = _make_source([NetworkError("dropped"), _ok_events()])
        events = await _drain(_run(open_stream, max_retries=3))
        assert attempts["n"] == 2
        assert [type(e).__name__ for e in events] == ["StreamStart", "TextDelta", "Done"]

    async def test_terminal_error_as_first_event_is_replayed(self) -> None:
        """Nothing escaped yet, so this is still safe to replay."""
        open_stream, attempts = _make_source([
            [ChatError(message="dropped", fatal=True)],
            _ok_events(),
        ])
        events = await _drain(_run(open_stream))
        assert attempts["n"] == 2
        assert [type(e).__name__ for e in events] == ["StreamStart", "TextDelta", "Done"]

    async def test_network_error_coded_terminal_error_is_still_replayed(self) -> None:
        """01a082f3: every classifier now sets code="network_error" on a
        yielded NetworkError instead of leaving it None - _RETRYABLE_CODES
        already listed "network_error" before this change, so this must
        replay identically to the null-code case above. A regression here
        would silently stop retrying the exact failure class this
        mechanism exists for."""
        open_stream, attempts = _make_source([
            [ChatError(message="dropped", fatal=True, code="network_error")],
            _ok_events(),
        ])
        events = await _drain(_run(open_stream))
        assert attempts["n"] == 2
        assert [type(e).__name__ for e in events] == ["StreamStart", "TextDelta", "Done"]

    @pytest.mark.parametrize("code", ["rate_limit", "server_error"])
    async def test_rate_limit_and_server_coded_terminal_error_is_still_replayed(
        self, code: str,
    ) -> None:
        """01a08598: every classifier now sets a real code on a yielded
        RateLimitError/ServerError instead of leaving it None -
        _RETRYABLE_CODES already listed both before this change, so this
        must replay identically to the null-code case above. A regression
        here would silently stop retrying the exact failure classes this
        mechanism exists for."""
        open_stream, attempts = _make_source([
            [ChatError(message="dropped", fatal=True, code=code)],
            _ok_events(),
        ])
        events = await _drain(_run(open_stream))
        assert attempts["n"] == 2
        assert [type(e).__name__ for e in events] == ["StreamStart", "TextDelta", "Done"]

    @pytest.mark.parametrize("code", ["auth_error", "bad_request"])
    async def test_auth_and_bad_request_coded_terminal_error_is_not_replayed(
        self, code: str,
    ) -> None:
        """01a08598: this is the sharper half of the auth-exclusion fix -
        not just "don't fail over to another pool member" (aggregated.py)
        but "don't retry the SAME bad credentials against the SAME
        provider". Before AuthenticationError/BadRequestError carried a
        real code, a lazily-classified 401/400 (ollama, google-genai -
        see aggregated.py's docstring for why those two SDKs yield rather
        than raise it) had code=None, which _RETRYABLE_CODES treats as
        transport-retryable - so stream_with_retry would replay the exact
        same request against the exact same endpoint up to max_retries
        times. "auth_error"/"bad_request" are deliberately absent from
        _RETRYABLE_CODES, so this must NOT replay - a single attempt,
        the terminal error forwarded as-is."""
        open_stream, attempts = _make_source([
            [ChatError(message="rejected", fatal=True, code=code)],
            _ok_events(),
        ])
        events = await _drain(_run(open_stream))
        assert attempts["n"] == 1, "a coded auth/bad-request failure must not replay"
        assert [type(e).__name__ for e in events] == ["Error"]
        assert events[0].code == code

    async def test_failure_after_first_event_is_not_replayed(self) -> None:
        """The consumer has already seen output; replaying would duplicate it."""
        open_stream, attempts = _make_source([
            [StreamStart(model="m"), TextDelta(text="par", index=0),
             ChatError(message="dropped", fatal=True)],
            _ok_events(),
        ])
        events = await _drain(_run(open_stream))
        assert attempts["n"] == 1, "committed at the first event"
        assert [type(e).__name__ for e in events] == [
            "StreamStart", "TextDelta", "Error",
        ]

    async def test_mid_stream_raise_is_not_replayed(self) -> None:
        async def _gen():
            yield StreamStart(model="m")
            raise NetworkError("dropped mid-stream")

        attempts = {"n": 0}

        def _open():
            attempts["n"] += 1
            return _gen()

        with pytest.raises(NetworkError):
            await _drain(_run(_open))
        assert attempts["n"] == 1

    async def test_empty_stream_is_forwarded_not_retried(self) -> None:
        open_stream, attempts = _make_source([[]])
        assert await _drain(_run(open_stream)) == []
        assert attempts["n"] == 1
