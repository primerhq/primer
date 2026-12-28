"""Aggregated chat-model adapter: an ordered pool of ``kind=="single"`` members
behind one LLM, failing over on rate limits.

Members are resolved LAZILY on each call. Failover depends on the channel:
connect-phase failures RAISE a typed exception (matched by class), mid-stream
failures usually YIELD a terminal ``Error(fatal=True)`` matched by code
(``_yielded_eligible``), but a mid-stream timeout is RAISED."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from primer.common.context_overflow import is_context_overflow, is_context_overflow_error
from primer.int.llm import LLM, DetailedCountLLM
from primer.llm._reasoning import profile_extended, profile_stream
from primer.llm.counting import REJECTED_ERRORS, TRANSIENT_ERRORS
from primer.llm.failure_kind import LOST_CODES, UNCLEAR_CODES, FailureKind, failure_kind
from primer.model.chat import Error as ChatError
from primer.model.chat import Message, StreamEvent, Tool, ToolChoice
from primer.model.except_ import (
    AuthenticationError,
    BadRequestError,
    ConfigError,
    NetworkError,
    NotFoundError,
    ProviderError,
    ProviderTimeoutError,
    RateLimitError,
    ServerError,
    TokenCounterUnavailable,
    TransientError,
)
from primer.model.model_profile import (
    FailoverClasses,
    FailoverPoint,
    ModelProfile,
    RoutingStrategy,
)
from primer.model.token_count import TokenCount

# Deferred: primer.model_profile.resolver (home of ResolvedModel and the
# resolve_llm function that constructs THIS class) imports AggregatedLLM
# at runtime to build an aggregated adapter, so importing ResolvedModel
# back at module scope here would be circular. Type-only under
# TYPE_CHECKING is safe because `from __future__ import annotations`
# above defers every annotation to a string.
if TYPE_CHECKING:
    from primer.model_profile.resolver import ResolvedModel


logger = logging.getLogger(__name__)


# RAISED-exception eligibility (the reliable connect-phase channel).
_TRANSIENT_EXC: tuple[type[BaseException], ...] = (
    RateLimitError,
    ServerError,
    ProviderTimeoutError,
    NetworkError,
    TransientError,
)
_CONFIG_EXC: tuple[type[BaseException], ...] = (
    AuthenticationError,
    BadRequestError,
)

# The same codes as the agent loop, plus a member's own time limit and quota, which another member may not run into.
_TRANSIENT_CODES: frozenset[str] = LOST_CODES | {"generation_timeout", "insufficient_quota"}


def _exc_eligible(exc: BaseException, failover_on: FailoverClasses) -> bool:
    # A crashed CLI, say, tells nothing about the next member.
    if isinstance(exc, _TRANSIENT_EXC) or failure_kind(exc) == "unclear":
        return True
    if failover_on == FailoverClasses.TRANSIENT_AND_CONFIG and isinstance(exc, _CONFIG_EXC):
        return True
    return False


def _yielded_eligible(code: str | None, failover_on: FailoverClasses) -> bool:
    """Best-effort eligibility for a YIELDED fatal Error, keyed on ``code``.

    - a known transient or unclear code, or ``None`` (an unclassified
      ProviderError catch-all): eligible under either policy.
    - "auth_error", "bad_request", and any other non-null non-transient code:
      config-eligible only. ollama and google-genai build streams LAZILY, so a
      401/403/400 arrives as a YIELDED terminal Error on first iteration."""
    if code in _TRANSIENT_CODES or code in UNCLEAR_CODES or code is None:
        return True
    return failover_on == FailoverClasses.TRANSIENT_AND_CONFIG


async def _safe_aclose(agen: AsyncIterator[StreamEvent]) -> None:
    aclose = getattr(agen, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception:  # noqa: BLE001 -- best-effort cleanup of an abandoned stream
        pass


class AggregatedLLM(DetailedCountLLM):
    """Virtual chat model that fails over across an ordered member pool."""

    def __init__(
        self,
        profile: ModelProfile,
        *,
        resolve_member: Callable[[str], Awaitable[tuple[LLM, "ResolvedModel"]]],
    ) -> None:
        assert profile.kind == "aggregated"
        assert profile.members is not None
        self._profile = profile
        self._members: list[str] = profile.members
        self._strategy = profile.strategy
        self._failover_point = profile.failover_point
        self._failover_on = profile.failover_on
        self._resolve = resolve_member
        self._cursor = 0
        self._cursor_lock = asyncio.Lock()
        self._rejecting_context: ContextVar[tuple[object, int] | None] = ContextVar(
            "aggregated_rejecting_context",
            default=None,
        )
        #: (retry count, delay, backoff) of each member resolved so far.
        self._retry_limits: dict[str, tuple[int, float, float]] = {}

    def _longest(self, limit: int) -> float:
        return max((own[limit] for own in self._retry_limits.values()), default=(3, 5.0, 300.0)[limit])

    def rejecting_context_length(self, rejection: object) -> int | None:
        """Return the exact member window recorded for ``rejection`` in this call context."""
        recorded = self._rejecting_context.get()
        if recorded is None or recorded[0] is not rejection:
            return None
        return recorded[1]

    @property
    def retries_transport_failures(self) -> bool:
        """Read by the agent loop: with every member failing, it waits and asks the pool again."""
        return True

    @property
    def max_retries(self) -> int:
        """The longest quick-retry count among the members resolved so far."""
        return int(self._longest(0))

    @property
    def retry_delay_seconds(self) -> float:
        """The longest quick-retry delay among the members resolved so far."""
        return self._longest(1)

    @property
    def retry_backoff_seconds(self) -> float:
        """The longest backoff among the members resolved so far."""
        return self._longest(2)

    async def _member_order(self) -> list[str]:
        members = self._members
        if self._strategy == RoutingStrategy.SEQUENTIAL:
            return list(members)
        n = len(members)
        async with self._cursor_lock:
            start = self._cursor
            self._cursor = (self._cursor + 1) % n
        return [members[(start + i) % n] for i in range(n)]

    def _log_failover(self, member_id: str, reason: str) -> None:
        logger.info(
            "aggregated-llm %s: member %s failing over: %s",
            self._profile.id, member_id, reason,
        )

    async def stream(
        self,
        *,
        model: str,
        messages: list[Message],
        temperature: float | None = None,
        top_p: float | None = None,
        max_output_tokens: int | None = None,
        stop: list[str] | None = None,
        response_format: type[BaseModel] | dict[str, Any] | None = None,
        tools: list[Tool] | None = None,
        tool_choice: ToolChoice | None = None,
        extended: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        # Each Task gets its own ContextVar value. Clearing at call entry also
        # prevents a prior call in the same Task from supplying stale metadata.
        self._rejecting_context.set(None)
        failover_point = self._failover_point
        failover_on = self._failover_on
        errors: list[str] = []
        # One BadRequestError per member that failed because the PROMPT did not fit (see the
        # exhaustion branch at the end). A member that failed any other way adds to ``errors`` only.
        overflows: list[tuple[BadRequestError, int]] = []
        # What each failure was, for the error at the end.
        kinds: set[FailureKind] = set()
        for member_id in await self._member_order():
            try:
                llm, resolved = await self._resolve(member_id)
            except NotFoundError:
                errors.append(f"{member_id}: not found")
                self._log_failover(member_id, "profile not found")
                continue
            if isinstance(llm, AggregatedLLM):
                raise BadRequestError(
                    f"aggregated model profile {self._profile.id!r} member "
                    f"{member_id!r} resolves to another aggregated "
                    f"profile; nesting/self-reference is not allowed",
                )
            # Record this member's retry limits before the call, so a
            # failing stream still leaves them recorded.
            self._retry_limits = {**self._retry_limits, member_id: (
                getattr(llm, "max_retries", 3),
                getattr(llm, "retry_delay_seconds", 5.0),
                getattr(llm, "retry_backoff_seconds", 300.0),
            )}
            agen = profile_stream(
                llm,
                profile_extended(
                    llm, getattr(resolved, "config", None), model=resolved.model_name,
                ),
                model=resolved.model_name,
                messages=messages,
                temperature=temperature,
                top_p=top_p,
                max_output_tokens=max_output_tokens,
                stop=stop,
                response_format=response_format,
                tools=tools,
                tool_choice=tool_choice,
                extended=extended,
            )
            # The single cleanup point: acloses ``agen`` on EVERY exit path,
            # including consumer abandonment (GeneratorExit at a yield), so an
            # abandoned stream cannot leak its rate-limiter slot (fatal for
            # max_concurrency:1 backends). aclose on a closed generator is a
            # no-op, so per-path aclose is unneeded.
            failed_over = False
            try:
                # --- connect phase: pull the first event ---
                try:
                    first = await agen.__anext__()
                except StopAsyncIteration:
                    kinds.add("unclear")
                    errors.append(f"{member_id}: empty stream")
                    self._log_failover(member_id, "empty stream")
                    continue
                except (ProviderError, NetworkError, TransientError) as exc:
                    if isinstance(exc, BadRequestError) and is_context_overflow(exc):
                        # Recovery needs this call's exact rejecting member (the
                        # aggregate's window is the minimum across members);
                        # ContextVar + identity keeps the original exception object.
                        rejection = (exc, resolved.context_length)
                        self._rejecting_context.set(rejection)
                    if _exc_eligible(exc, failover_on):
                        kinds.add(failure_kind(exc))
                        errors.append(f"{member_id}: {type(exc).__name__}")
                        if isinstance(exc, BadRequestError) and is_context_overflow(exc):
                            overflows.append(rejection)
                        self._log_failover(member_id, f"connect {type(exc).__name__}: {exc}")
                        continue
                    raise
                # --- first event in hand ---
                if isinstance(first, ChatError) and first.fatal:
                    first_is_overflow = is_context_overflow_error(first)
                    if first_is_overflow:
                        # Record the Error's identity now: the agent loop rebuilds it
                        # as a BadRequestError and needs the exact window.
                        self._rejecting_context.set((first, resolved.context_length))
                    if _yielded_eligible(first.code, failover_on):
                        kinds.add(failure_kind(first))
                        errors.append(f"{member_id}: first-event Error code={first.code}")
                        if first_is_overflow:
                            # An eligible lazily-opened member (Ollama, Gemini) YIELDS
                            # its 400: build the exception used by exhaustion recovery.
                            overflow = BadRequestError(first.message, code=first.code, status_code=400)
                            rejection = (overflow, resolved.context_length)
                            self._rejecting_context.set(rejection)
                            overflows.append(rejection)
                        self._log_failover(member_id, f"first-event Error code={first.code}")
                        continue
                # commit to this member: nothing has been yielded downstream yet.
                yield first
                # --- stream the rest ---
                try:
                    async for ev in agen:
                        if isinstance(ev, ChatError) and is_context_overflow_error(ev):
                            # Record before the failover/surface decision: the agent
                            # loop may still intercept and rebuild this Error.
                            self._rejecting_context.set((ev, resolved.context_length))
                        if (
                            failover_point == FailoverPoint.MID_STREAM
                            and isinstance(ev, ChatError)
                            and ev.fatal
                            and _yielded_eligible(ev.code, failover_on)
                        ):
                            kinds.add(failure_kind(ev))
                            errors.append(f"{member_id}: mid-stream Error code={ev.code}")
                            self._log_failover(
                                member_id,
                                f"mid-stream YIELDED Error code={ev.code} (tokens may duplicate)",
                            )
                            failed_over = True
                            break
                        yield ev
                except (ProviderError, NetworkError, TransientError) as exc:
                    # Mid-stream RAISED failure (e.g. ProviderTimeoutError,
                    # openchat.py:284 / anthropic.py:760). We already committed
                    # tokens, so only MID_STREAM may restart on the next member;
                    # BEFORE_FIRST_TOKEN cannot fail over post-commit -> propagate.
                    if isinstance(exc, BadRequestError) and is_context_overflow(exc):
                        self._rejecting_context.set((exc, resolved.context_length))
                    if (
                        failover_point == FailoverPoint.MID_STREAM
                        and _exc_eligible(exc, failover_on)
                    ):
                        kinds.add(failure_kind(exc))
                        errors.append(f"{member_id}: mid-stream {type(exc).__name__}")
                        self._log_failover(
                            member_id,
                            f"mid-stream RAISED {type(exc).__name__} (tokens may duplicate)",
                        )
                        failed_over = True
                    else:
                        raise
                if failed_over:
                    continue
                return  # stream completed on this member (success or surfaced error)
            finally:
                await _safe_aclose(agen)
        if errors and len(overflows) == len(errors):
            # Every member failed because the prompt does not fit (not "rate limited, retry
            # later"): re-raise the last member's own BadRequestError for the executor's overflow
            # recovery. A pool with ANY other failure stays a RateLimitError: it may fit once that
            # member recovers.
            rejection = overflows[-1]
            self._rejecting_context.set(rejection)
            raise rejection[0]
        # One member that may come back is worth waiting for.
        code = None if "lost" in kinds else "llm_stream_error" if "unclear" in kinds else "pool_refused"
        raise RateLimitError(
            f"all {len(errors)} aggregated members failed: {'; '.join(errors)}",
            code=code,
        )

    async def count_tokens_detailed(
        self,
        *,
        model: str,
        messages: list[Message],
        tools: list[Tool] | None = None,
    ) -> TokenCount:
        """Count with the first member that can; never claims the count is exact.

        Token counts differ across members and the member that counted may not be the
        one that serves the call, so the result is always ``exact=False``. A member
        that cannot count (``TokenCounterUnavailable``, a ``ConfigError``, a provider
        or network error) is skipped and the next is tried; if none can, the failure
        is ``TokenCounterUnavailable``, transient when any member's failure was."""
        failures: list[BaseException] = []
        for member_id in self._members:
            try:
                llm, resolved = await self._resolve(member_id)
            except NotFoundError:
                continue
            if isinstance(llm, AggregatedLLM):
                # Deliberately skips instead of stream()'s hard BadRequestError:
                # counting is best-effort.
                continue
            detailed = getattr(llm, "count_tokens_detailed", None)
            try:
                if detailed is not None:
                    counted = await detailed(
                        model=resolved.model_name, messages=messages, tools=tools,
                    )
                else:
                    counted = TokenCount(
                        total=await llm.count_tokens(
                            model=resolved.model_name, messages=messages, tools=tools,
                        ),
                        exact=False,
                        declared=False,
                    )
            except (TokenCounterUnavailable, ConfigError, ProviderError, NetworkError, TimeoutError) as exc:
                failures.append(exc)
                continue
            return counted.model_copy(update={"exact": False})
        if failures and all(isinstance(exc, REJECTED_ERRORS) for exc in failures):
            # Every member rejected the request itself (a content 400): a
            # deterministic rejection the wrapper reports, never negative-caches.
            raise failures[-1]
        transient = any(
            getattr(exc, "transient", False) or isinstance(exc, TRANSIENT_ERRORS)
            for exc in failures
        )
        detail = "; ".join(f"{type(exc).__name__}: {exc}" for exc in failures)
        raise TokenCounterUnavailable(
            f"aggregated model profile {self._profile.id!r} has no member that can "
            f"count tokens" + (f" ({detail})" if detail else ""),
            transient=transient,
        )

    async def aclose(self) -> None:
        # No-op: the ProviderRegistry owns downstream adapter lifecycles.
        return


__all__ = ["AggregatedLLM"]
