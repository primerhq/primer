"""Registry mapping yielding tool names to their resume hooks.

A tool registers its hook at import time with :func:`register_resume_hook`; the worker's resume path looks it up by tool
name. Tools that don't yield don't appear here, and a Python toolset's tools, which share one hook, are known by their name.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass

from collections.abc import Awaitable, Callable
from typing import Any, Union

from primer.model.chat import ToolCallResult
from primer.model.except_ import ConfigError
from primer.model.yield_ import YieldCancelled, YieldTimeout


# Signature of a tool's resume hook. It receives yield_metadata (what the tool stamped into Yielded.resume_metadata,
# augmented by the worker with parked_at_iso so it can compute elapsed_seconds) and event_payload (a real event dict, a
# YieldTimeout or a YieldCancelled), and returns the ToolCallResult the LLM will see.
@dataclass(frozen=True)
class ResumeContext:
    """What a resume hook needs to know about the park it is answering.

    A python toolset's tool names are operator-chosen and its source lives in a record, so its hook cannot know whose
    code to run from ``yield_metadata`` alone and needs a way back to the provider.
    """

    tool_name: str
    tool_call_id: str
    session_id: str | None = None
    # Resolves a toolset id to its provider. Async, because
    # ProviderRegistry.get_toolset is. ``None`` where the dispatcher has no
    # registry in scope; a hook that needs it must say so rather than
    # assuming it is there.
    resolve_provider: Callable[[str], Awaitable[Any]] | None = None


ResumeHook = Callable[
    [
        dict[str, Any],
        dict[str, Any] | YieldTimeout | YieldCancelled,
        ResumeContext,
    ],
    ToolCallResult | Awaitable[ToolCallResult],
]


_registry: dict[str, ResumeHook] = {}


def register_resume_hook(tool_name: str, hook: ResumeHook) -> None:
    """Register the resume hook for a yielding tool.

    Re-registering the same hook is fine; a different hook for the same tool name raises :class:`ConfigError`.
    """
    # A hook written against the old two-argument contract would raise at
    # RESUME time - on a session that has already been parked for however long
    # the operator took to answer. Catch it at import instead.
    try:
        arity = len(inspect.signature(hook).parameters)
    except (TypeError, ValueError):  # pragma: no cover - C callables
        arity = 3
    if arity < 3:
        raise TypeError(
            f"resume hook for tool {tool_name!r} takes {arity} argument(s); "
            f"hooks receive (yield_metadata, event_payload, ResumeContext)"
        )
    existing = _registry.get(tool_name)
    if existing is not None and existing is not hook:
        raise ConfigError(
            f"resume hook for tool {tool_name!r} already registered "
            f"as {existing!r}; refusing to overwrite with {hook!r}"
        )
    _registry[tool_name] = hook


def _hook_of(tool_name: str) -> ResumeHook | None:
    """Only the tools of a Python toolset wait under a scoped name (``toolset__tool``). They are not registered: a server
    that has not built the toolset since it started must still go on with what waited before.
    """
    hook = _registry.get(tool_name)
    if hook is None and "__" in tool_name.strip("_"):
        from primer.toolset.python_runner.provider import python_tool_resume  # lazy: it imports this module

        return python_tool_resume
    return hook


def get_resume_hook(tool_name: str) -> ResumeHook:
    """Look up the resume hook for a yielding tool.

    Raises :class:`ConfigError` if none is registered: the parked-state blob names a tool whose registration was lost,
    which the worker should treat as a fatal resume failure.
    """
    hook = _hook_of(tool_name)
    if hook is None:
        raise ConfigError(
            f"no resume hook registered for yielding tool "
            f"{tool_name!r}; the tool may have been removed from "
            f"this build between park and resume"
        )
    return hook


def has_resume_hook(tool_name: str) -> bool:
    """Cheap presence check without raising."""
    return _hook_of(tool_name) is not None


def _reset_for_tests() -> None:
    """Test-only: wipe the registry between tests.

    Used by unit tests that exercise the registry's idempotency /
    conflict semantics in isolation. Production code never calls
    this.
    """
    _registry.clear()


__all__ = [
    "ResumeHook",
    "get_resume_hook",
    "has_resume_hook",
    "register_resume_hook",
]
