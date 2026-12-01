"""AntigravityLLM: drive the operator's logged-in agy CLI as a model backend.

One fresh CLI process per model step (the agent-runtime edition of spec 6.2):
the step's agent markdown (system text, the ``<primer_tools>`` listing, the
json_schema directive) rides in the worker's scratch ``.agents`` directory,
the one structured tail line rides on stdin, the step's tools ride on a
per-step bridge path (MCP server ``p``), and the CLI's stream-json stdout is
translated onto primer stream events (translate.py). The process dies only
via its process group (SIGKILL) and its temp directory is removed with it,
so a step leaves no live process, no directory and no worker secret behind
(process.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import socket
import time
from collections.abc import AsyncIterator
from typing import Any

from pydantic import BaseModel

from primer.int.coordinator import RateLimiter
from primer.int.llm import LLM
from primer.llm._failure import describe_failure
from primer.llm._reasoning import antigravity_extended, debug_once
from primer.llm._timeout import GenerationBudgetExceeded, _iter_with_timeout, _open_lazy_with_connect_timeout
from primer.llm._trace import _serialize_messages
from primer.llm.antigravity.process import (
    antigravity_step_process,
    read_stderr_tail,
)
from primer.llm.antigravity.translate import (
    AntigravityStreamTranslator,
    classify_error,
)
from primer.llm.antigravity.wire import build_argv, encode_step
from primer.llm.claude_code.bridge import BridgeStep, get_bridge
from primer.llm.settings_catalogue import Catalogue, catalogue_for, warn_dropped, wire_of
from primer.model.chat import (
    Done,
    Error as ChatError,
    Message,
    StreamEvent,
    Tool,
    ToolChoice,
    Usage,
)
from primer.model.except_ import (
    ConfigError,
    PrimerError,
    ProviderError,
    ProviderTimeoutError,
    TokenCounterUnavailable,
)
from primer.model.model_profile import ModelProfileConfig
from primer.model.provider import AntigravityConfig, LLMProvider, LLMProviderType
from primer.observability import tracing as _tracing
import primer.observability.metrics as _metrics

logger = logging.getLogger(__name__)


class AntigravityLLM(LLM):
    """Streaming LLM adapter for the agy CLI (one fresh process per step)."""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        rate_limiter: RateLimiter | None = None,
        trace_llm_io: bool = False,
    ) -> None:
        if provider.provider != LLMProviderType.ANTIGRAVITY:
            raise ConfigError(
                f"AntigravityLLM requires provider type ANTIGRAVITY; "
                f"got {provider.provider}"
            )
        if not isinstance(provider.config, AntigravityConfig):
            raise ConfigError(
                "AntigravityLLM requires AntigravityConfig in provider.config"
            )

        self._provider = provider
        self._config: AntigravityConfig = provider.config
        self._catalogue: Catalogue = catalogue_for(wire_of(provider.provider.value, None))
        if rate_limiter is None:
            from primer.coordinator.in_memory import InMemoryRateLimiter
            rate_limiter = InMemoryRateLimiter()
        self._rate_limiter = rate_limiter
        self._rate_limit_key = f"llm:{provider.id}"
        self._max_concurrency = provider.limits.max_concurrency
        self._request_timeout_seconds = provider.limits.request_timeout_seconds
        self._total_timeout_seconds = provider.limits.total_timeout_seconds
        self._connect_timeout_seconds = provider.limits.connect_timeout_seconds
        self._trace_llm_io = trace_llm_io
        # Bridge steps this adapter opened and has not closed yet; aclose
        # closes whatever is still open (streams normally close theirs on
        # their way out).
        self._open_steps: list[BridgeStep] = []

        logger.info(
            "Antigravity adapter initialized",
            extra={
                "provider_id": provider.id,
                "binary_path": self._config.binary_path,
                "max_concurrency": self._max_concurrency,
            },
        )

    async def count_tokens(
        self,
        *,
        model: str,
        messages: list[Message],
        tools: list[Tool] | None = None,
    ) -> int:
        """The CLI has no token-counting surface; the wrapper estimates instead."""
        raise TokenCounterUnavailable(
            f"the antigravity adapter cannot count tokens for model {model!r}"
        )

    def profile_extended(
        self,
        config: ModelProfileConfig,
        *,
        model: str | None = None,
    ) -> dict[str, Any]:
        return antigravity_extended(config, model=model)

    async def aclose(self) -> None:
        """Close the bridge steps still open on this adapter. Idempotent."""
        for step in list(self._open_steps):
            self._open_steps.remove(step)
            try:
                await step.close()
            except Exception as exc:  # noqa: BLE001 -- teardown is best-effort
                logger.warning("antigravity bridge step close failed: %s", exc)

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
        ignored = [
            name
            for name, value in (
                ("temperature", temperature),
                ("top_p", top_p),
                ("stop", stop),
                ("max_output_tokens", max_output_tokens),
            )
            if value is not None
        ]
        if ignored:
            debug_once(
                ("antigravity-ignored", self._provider.id),
                "antigravity ignores %s: the agy CLI exposes no control for them",
                ", ".join(ignored),
            )

        unknown = [key for key in (extended or {}) if key not in self._catalogue.keys()]
        if unknown:
            warn_dropped("Antigravity", self._provider.id, unknown)

        effort: str | None = (extended or {}).get("effort")
        schema = response_format.model_json_schema() if isinstance(response_format, type) else response_format

        kind = self._provider.provider.value
        tracer = _tracing.get_tracer("primer.llm")
        t0 = time.monotonic()
        with _tracing.span(tracer, "llm.stream") as span:
            span.set_attribute("llm.provider", kind)
            span.set_attribute("llm.model", model)
            if max_output_tokens is not None:
                span.set_attribute("llm.request.max_tokens", max_output_tokens)
            if self._trace_llm_io:
                span.set_attribute(
                    "llm.request.messages",
                    json.dumps(_serialize_messages(messages)),
                )
            tokens_in = 0
            tokens_out = 0
            try:
                async with await self._rate_limiter.acquire(
                    self._rate_limit_key, max_concurrency=self._max_concurrency,
                ):
                    binary = self._config.binary_path
                    resolved = shutil.which(binary)
                    if resolved is None:
                        raise ConfigError(
                            f"agy CLI not found on {socket.gethostname()}: {binary}"
                        )
                    agent_markdown, user_line, selected, aliases = encode_step(
                        messages, tools=tools, tool_choice=tool_choice,
                        json_schema=schema,
                    )
                    step: BridgeStep | None = None
                    mcp_url: str | None = None
                    if selected:
                        step = await (await get_bridge()).register(selected)
                        mcp_url = step.url
                        self._open_steps.append(step)
                    translator = AntigravityStreamTranslator(
                        aliases, has_json_schema=schema is not None
                    )
                    yielded_any = False
                    terminal = False
                    stdin_task: asyncio.Task[None] | None = None
                    try:
                        async with antigravity_step_process(
                            resolved,
                            argv=build_argv(
                                resolved, model=model, effort=effort, json_schema=schema,
                            ),
                            agent_markdown=agent_markdown,
                            mcp_url=mcp_url,
                            gemini_home=self._config.gemini_home,
                            pass_env=self._config.pass_env,
                        ) as (proc, tmp):
                            # The tail line is written CONCURRENTLY with the
                            # stdout reads: a line beyond the pipe buffer must
                            # not hang the step, and a CLI that exits at
                            # startup breaks the pipe INSIDE the task, never
                            # raw into the step.
                            if proc.stdin is not None:
                                async def write_stdin() -> None:
                                    proc.stdin.write(
                                        json.dumps(user_line, ensure_ascii=False).encode("utf-8") + b"\n"
                                    )
                                    await proc.stdin.drain()
                                    proc.stdin.close()

                                stdin_task = asyncio.create_task(write_stdin())

                            async def open_lines() -> AsyncIterator[dict]:
                                return self._stdout_lines(proc.stdout)

                            try:
                                lines = await _open_lazy_with_connect_timeout(
                                    open_lines, self._connect_timeout_seconds,
                                    provider_id=self._provider.id, model=model,
                                )
                            except ProviderTimeoutError:
                                raise
                            except Exception as exc:
                                err = describe_failure(
                                    ProviderError(str(exc) or type(exc).__name__, code="antigravity_step_failed"),
                                    exc, self._provider,
                                )
                                logger.error(
                                    "antigravity failed before the first line",
                                    extra={
                                        "provider_id": self._provider.id,
                                        "model": model,
                                        "exception": type(exc).__name__,
                                    },
                                )
                                raise err from exc
                            try:
                                async for line in _iter_with_timeout(
                                    lines,
                                    self._request_timeout_seconds,
                                    self._total_timeout_seconds,
                                ):
                                    for ev in translator.feed(line):
                                        if isinstance(ev, ChatError):
                                            if not yielded_any:
                                                # A failing result before any
                                                # event: raise the classified
                                                # error, never yield it, so
                                                # RetryingLLM can retry the
                                                # transient and rate-limit
                                                # failures and the reactive
                                                # compaction sees the context
                                                # overflow.
                                                classified = translator.classify_last_error()
                                                raise describe_failure(
                                                    classified,
                                                    RuntimeError(str(classified)),
                                                    self._provider,
                                                )
                                            yield ev
                                            terminal = True
                                            break
                                        if isinstance(ev, Done):
                                            yield ev
                                            terminal = True
                                            yielded_any = True
                                            break
                                        yield ev
                                        if isinstance(ev, Usage):
                                            tokens_in = ev.input_tokens
                                            tokens_out = ev.output_tokens
                                        yielded_any = True
                                    if terminal:
                                        break
                                    if translator.done:
                                        break
                            except TimeoutError as exc:
                                if terminal:
                                    # Done was already yielded: a late stall or
                                    # total timeout is a log plus return, never
                                    # a failure after the terminal event.
                                    logger.warning(
                                        "antigravity: timeout after Done (logged, not raised)",
                                        extra={"provider_id": self._provider.id, "model": model},
                                    )
                                    return
                                if isinstance(exc, GenerationBudgetExceeded):
                                    total_val = self._total_timeout_seconds
                                    logger.error(
                                        "antigravity generation exceeded its total budget (%.1f s)",
                                        total_val,
                                        extra={
                                            "provider_id": self._provider.id,
                                            "model": model,
                                        },
                                    )
                                    raise ProviderTimeoutError(
                                        f"antigravity generation exceeded its total budget of "
                                        f"{total_val} s (provider_id={self._provider.id!r}, "
                                        f"model={model!r})",
                                        code="generation_timeout",
                                    ) from exc
                                timeout_val = self._request_timeout_seconds
                                logger.error(
                                    "antigravity stream timed out (no line in %.1f s)",
                                    timeout_val,
                                    extra={"provider_id": self._provider.id, "model": model},
                                )
                                raise ProviderTimeoutError(
                                    f"antigravity stream stalled: no line received within "
                                    f"{timeout_val} s (provider_id={self._provider.id!r}, "
                                    f"model={model!r})",
                                    code="stream_timeout",
                                ) from exc
                            except PrimerError:
                                # A classified error this loop raised on purpose
                                # (a pre-stream failing result); it must not be
                                # folded into a mid-stream Error.
                                raise
                            except Exception as exc:
                                if terminal:
                                    # Done was already yielded: a late failure is
                                    # a log plus return, never an Error after
                                    # the terminal event.
                                    logger.warning(
                                        "antigravity: exception after Done (logged, not yielded): %s",
                                        type(exc).__name__,
                                        extra={"provider_id": self._provider.id, "model": model},
                                    )
                                    return
                                if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                                    # Defensive: the stdout reader normally just
                                    # EOFs when the CLI dies, so a pipe error
                                    # here is unexpected; route it to the crash
                                    # path, which quotes the stderr tail and
                                    # classifies it.
                                    logger.error(
                                        "antigravity pipe broken mid-stream",
                                        extra={
                                            "provider_id": self._provider.id,
                                            "model": model,
                                            "exception": type(exc).__name__,
                                        },
                                    )
                                else:
                                    err = describe_failure(
                                        ProviderError(str(exc) or type(exc).__name__, code="antigravity_step_failed"),
                                        exc, self._provider,
                                    )
                                    logger.error(
                                        "antigravity stream aborted",
                                        extra={
                                            "provider_id": self._provider.id,
                                            "model": model,
                                            "exception": type(exc).__name__,
                                        },
                                    )
                                    yield ChatError(fatal=True, code=err.code, message=err.message)
                                    return
                            if not terminal:
                                # The process stopped without emitting a
                                # terminal event (a crash, or a cut-off
                                # stream). The stderr tail is only readable
                                # while the staging dir still exists.
                                stderr_tail = read_stderr_tail(tmp).strip()
                                try:
                                    returncode = await asyncio.wait_for(proc.wait(), timeout=2.0)
                                except TimeoutError:
                                    returncode = None
                                if returncode is not None:
                                    message = f"the agy CLI exited without a terminal event (code {returncode})"
                                else:
                                    message = "the agy CLI stopped without a terminal event"
                                if stderr_tail:
                                    message += f": {stderr_tail[-500:]}"
                                err = describe_failure(
                                    classify_error(message),
                                    RuntimeError(message), self._provider,
                                )
                                if not yielded_any:
                                    raise err
                                yield ChatError(fatal=True, code=err.code, message=err.message)
                    except OSError as exc:
                        # A raw OSError from the staging or the spawn setup
                        # (mkdtemp ENOSPC, exec ENOEXEC/ENOENT, EMFILE) is
                        # classified, never raw; the inner handlers convert
                        # every in-block error, so only a failed setup
                        # reaches here.
                        err = describe_failure(
                            ProviderError(
                                f"the agy CLI could not be spawned: {exc}",
                                code="antigravity_spawn_failed",
                            ),
                            exc, self._provider,
                        )
                        logger.error(
                            "antigravity could not spawn the CLI",
                            extra={
                                "provider_id": self._provider.id,
                                "model": model,
                                "exception": type(exc).__name__,
                            },
                        )
                        raise err from exc
                    finally:
                        # The stdin write may still be running (a CLI that
                        # never reads it): the process group dies when the
                        # block exits, so the write cannot succeed -- cancel
                        # it and wait. asyncio.wait does NOT re-raise the
                        # task's exception, so a pending cancellation of THIS
                        # step propagates normally and a non-pipe write error
                        # is only logged.
                        if stdin_task is not None and not stdin_task.done():
                            stdin_task.cancel()
                        try:
                            if stdin_task is not None:
                                await asyncio.wait({stdin_task})
                                if (
                                    stdin_task.done()
                                    and not stdin_task.cancelled()
                                    and stdin_task.exception() is not None
                                ):
                                    logger.debug(
                                        "antigravity stdin write task failed: %s",
                                        stdin_task.exception(),
                                        extra={"provider_id": self._provider.id, "model": model},
                                    )
                        finally:
                            # The CLI's process group is dead by here (the
                            # block's own cleanup kills it); only then does
                            # the bridge step close, so a held call never
                            # ends with the CLI still alive. A second cancel
                            # that lands in the join above must not skip the
                            # close.
                            if step is not None:
                                if step in self._open_steps:
                                    self._open_steps.remove(step)
                                try:
                                    await step.close()
                                except Exception as exc:  # noqa: BLE001 -- teardown is best-effort
                                    logger.warning("antigravity bridge step close failed: %s", exc)
            except Exception as exc:
                _metrics.llm_failure_total.labels(kind, type(exc).__name__).inc()
                raise
            finally:
                span.set_attribute("llm.usage.tokens_in", tokens_in)
                span.set_attribute("llm.usage.tokens_out", tokens_out)
                _metrics.llm_tokens_total.labels(kind, "in").inc(tokens_in)
                _metrics.llm_tokens_total.labels(kind, "out").inc(tokens_out)
                _metrics.llm_duration_seconds.labels(kind).observe(time.monotonic() - t0)

    @staticmethod
    async def _stdout_lines(stdout: asyncio.StreamReader) -> AsyncIterator[dict]:
        """One parsed JSON line of the CLI's stdout per yield.

        Blank and non-JSON lines are skipped: the CLI is the only writer of a
        well-formed stream, and a torn line must not kill the step.
        """
        while True:
            raw = await stdout.readline()
            if not raw:
                return
            text = raw.decode("utf-8", "replace").strip()
            if not text:
                continue
            try:
                yield json.loads(text)
            except ValueError:
                continue
