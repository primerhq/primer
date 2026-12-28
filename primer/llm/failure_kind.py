"""Whether asking a model again can help after a call failed. The agent loop and the failover pool decide by it."""

from __future__ import annotations

from typing import Literal

from primer.common.context_overflow import is_context_overflow, is_context_overflow_error
from primer.llm._retry import is_retryable
from primer.model.chat import Error
from primer.model.except_ import PrimerError, ProviderError

FailureKind = Literal["lost", "unclear", "refused"]

#: The error codes that say the connection failed or the provider asked to wait, not that the request is wrong.
LOST_CODES = frozenset({
    "timeout", "server_error", "rate_limit", "network_error", "connect_timeout", "stream_timeout",
    "codex_transient_error", "codex_rate_limited", "antigravity_transient_error", "antigravity_rate_limited",
    "claude_code_rate_limited",
})
#: Codes that can hide a refusal or a bug as well as a broken connection.
UNCLEAR_CODES = frozenset({
    "llm_stream_error", "claude_code_bridge_not_connected", "claude_code_result_error", "claude_code_cli_failed",
    "claude_code_step_failed", "codex_turn_failed", "codex_cli_failed", "codex_step_failed", "antigravity_turn_failed",
    "antigravity_step_failed",
})
#: Failures of a retryable class that asking again does not help: a reply that runs into the provider's total time
#: limit would again, a spent quota stays spent, and a pool whose members all refused has nobody to wait for.
_FINAL_CODES = frozenset({"generation_timeout", "insufficient_quota", "pool_refused"})


def failure_kind(failure: BaseException | Error) -> FailureKind:
    """``lost``: the connection broke or the provider asked to wait. ``unclear``: the failure does not say what it was.
    ``refused``: the same request would fail again.
    """
    code = getattr(failure, "code", None)
    if code in _FINAL_CODES or getattr(getattr(failure, "cause", None), "code", None) == "insufficient_quota":
        return "refused"
    if isinstance(failure, Error):
        if is_context_overflow_error(failure):
            return "refused"
        if code in LOST_CODES:
            return "lost"
        return "unclear" if code is None or code in UNCLEAR_CODES else "refused"
    if is_context_overflow(failure):
        return "refused"
    if isinstance(failure, PrimerError) and code in UNCLEAR_CODES:
        return "unclear"
    if is_retryable(failure):
        return "lost"
    status = getattr(failure, "status_code", None)
    named = code is not None or (status is not None and 400 <= status < 500)
    return "unclear" if type(failure) is ProviderError and not named else "refused"