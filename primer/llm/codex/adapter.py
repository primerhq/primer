"""CodexLLM: drive the operator's logged-in codex CLI as a model backend.

One fresh ``codex app-server`` process per model step (the codex plan): the
system text and the older history ride on the thread (``baseInstructions``,
``thread/inject_items``), the pending tail rides on ``turn/start``, the
step's tools ride on ``dynamicTools`` (listed under aliases), and the
app-server's JSON-RPC stdout is translated onto primer stream events
(translate.py). The process dies only via its process group (SIGKILL) and
its staging directory is removed with it, so a step leaves no live process,
no directory and no worker secret behind (process.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import socket
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from primer.int.coordinator import RateLimiter
from primer.int.llm import LLM
from primer.llm._failure import describe_failure
from primer.llm._reasoning import codex_extended, debug_once
from primer.llm._timeout import GenerationBudgetExceeded, _iter_with_timeout, _open_lazy_with_connect_timeout
from primer.llm._trace import _serialize_messages
from primer.llm.codex.process import (
    codex_step_process,
    read_stderr_tail,
    resolve_source_codex_home,
)
from primer.llm.codex.status import discover_models
from primer.llm.codex.translate import CodexStreamTranslator
from primer.llm.codex.wire import build_dynamic_tools, encode_conversation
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
from primer.model.provider import CodexConfig, LLMProvider, LLMProviderType
from primer.observability import tracing as _tracing
import primer.observability.metrics as _metrics

logger = logging.getLogger(__name__)


class CodexLLM(LLM):
    """Streaming LLM adapter for the codex CLI (one fresh app-server per step)."""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        rate_limiter: RateLimiter | None = None,
        trace_llm_io: bool = False,
    ) -> None:
        if provider.provider != LLMProviderType.CODEX:
            raise ConfigError(
                f"CodexLLM requires provider type CODEX; "
                f"got {provider.provider}"
            )
        if not isinstance(provider.config, CodexConfig):
            raise ConfigError(
                "CodexLLM requires CodexConfig in provider.config"
            )

        self._provider = provider
        self._config: CodexConfig = provider.config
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

        logger.info(
            "Codex adapter initialized",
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
        """The app-server has no token-counting surface; the wrapper estimates instead."""
        raise TokenCounterUnavailable(
            f"the codex adapter cannot count tokens for model {model!r}"
        )

    def profile_extended(
        self,
        config: ModelProfileConfig,
        *,
        model: str | None = None,
    ) -> dict[str, Any]:
        return codex_extended(config)

    async def aclose(self) -> None:
        """No long-lived resources (every step owns its own child); idempotent."""
        return None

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
                ("codex-ignored", self._provider.id),
                "codex ignores %s: the app-server exposes no control for them",
                ", ".join(ignored),
            )

        unknown = [key for key in (extended or {}) if key not in self._catalogue.keys()]
        if unknown:
            warn_dropped("Codex", self._provider.id, unknown)

        effort: str | None = (extended or {}).get("effort")
        summary: str | None = (extended or {}).get("summary")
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
                            f"codex CLI not found on {socket.gethostname()}: {binary}"
                        )
                    base_instructions, inject_items, turn_input = encode_conversation(messages)
                    dyn_tools, aliases, dev_instructions = build_dynamic_tools(tools, tool_choice)
                    # A cold Codex home has no models_cache.json yet; the step's
                    # staging builds its sanitised catalog (tool_mode="direct",
                    # base_instructions="") from it. One bounded probe populates
                    # the file (and fails cleanly when not logged in).
                    if not (
                        resolve_source_codex_home(self._config.codex_home) / "models_cache.json"
                    ).is_file():
                        await discover_models(
                            resolved,
                            codex_home=self._config.codex_home,
                            pass_env=self._config.pass_env,
                        )
                    # The app-server (experimentalRawEvents) echoes the
                    # inject items as rawResponseItem/completed at the
                    # turn's start: their historical function_call ids must
                    # not be re-emitted as new tool calls.
                    injected_call_ids = {
                        str(it["call_id"])
                        for it in inject_items
                        if it.get("type") == "function_call" and it.get("call_id")
                    }
                    translator = CodexStreamTranslator(
                        aliases, injected_call_ids=injected_call_ids
                    )
                    yielded_any = False
                    terminal = False
                    try:
                        async with codex_step_process(
                            resolved,
                            codex_home=self._config.codex_home,
                            pass_env=self._config.pass_env,
                        ) as (proc, tmp):
                            async def open_lines() -> AsyncIterator[dict]:
                                return self._handshake_lines(
                                    proc, tmp,
                                    model=model,
                                    base_instructions=base_instructions,
                                    dev_instructions=dev_instructions,
                                    dyn_tools=dyn_tools,
                                    inject_items=inject_items,
                                    turn_input=turn_input,
                                    effort=effort,
                                    summary=summary,
                                    schema=schema,
                                )

                            try:
                                lines = await _open_lazy_with_connect_timeout(
                                    open_lines, self._connect_timeout_seconds,
                                    provider_id=self._provider.id, model=model,
                                )
                            except ProviderTimeoutError:
                                raise
                            except Exception as exc:
                                err = describe_failure(
                                    ProviderError(str(exc) or type(exc).__name__, code="codex_step_failed"),
                                    exc, self._provider,
                                )
                                logger.error(
                                    "codex failed before the first line",
                                    extra={
                                        "provider_id": self._provider.id,
                                        "model": model,
                                        "exception": type(exc).__name__,
                                    },
                                )
                                raise err from exc
                            try:
                                async for msg in _iter_with_timeout(
                                    lines,
                                    self._request_timeout_seconds,
                                    self._total_timeout_seconds,
                                ):
                                    events, reply = translator.feed(msg)
                                    if reply is not None and proc.stdin is not None:
                                        try:
                                            proc.stdin.write(
                                                json.dumps(reply, ensure_ascii=False).encode("utf-8")
                                                + b"\n"
                                            )
                                            await proc.stdin.drain()
                                        except (OSError, ConnectionError):
                                            # The denial could not go out (the pipe is
                                            # already broken); the translator has
                                            # refused the request either way.
                                            pass
                                    for ev in events:
                                        if isinstance(ev, ChatError) and not yielded_any:
                                            # A failing turn before any event: raise
                                            # the classified error, never yield it, so
                                            # RetryingLLM can retry the transient and
                                            # rate-limit failures and the reactive
                                            # compaction sees the context overflow.
                                            err = translator.classify_last_error()
                                            raise describe_failure(
                                                err, RuntimeError(str(err)), self._provider,
                                            )
                                        if isinstance(ev, Usage):
                                            tokens_in = ev.input_tokens
                                            tokens_out = ev.output_tokens
                                        yielded_any = True
                                        yield ev
                                        if isinstance(ev, (Done, ChatError)):
                                            terminal = True
                                            break
                                    if translator.done:
                                        break
                            except TimeoutError as exc:
                                if terminal:
                                    # Done was already yielded: a late stall or total
                                    # timeout is a log plus return, never a failure
                                    # after the terminal event.
                                    logger.warning(
                                        "codex: timeout after Done (logged, not raised)",
                                        extra={"provider_id": self._provider.id, "model": model},
                                    )
                                    return
                                if isinstance(exc, GenerationBudgetExceeded):
                                    total_val = self._total_timeout_seconds
                                    logger.error(
                                        "codex generation exceeded its total budget (%.1f s)",
                                        total_val,
                                        extra={"provider_id": self._provider.id, "model": model},
                                    )
                                    raise ProviderTimeoutError(
                                        f"codex generation exceeded its total budget of "
                                        f"{total_val} s (provider_id={self._provider.id!r}, "
                                        f"model={model!r})",
                                        code="generation_timeout",
                                    ) from exc
                                timeout_val = self._request_timeout_seconds
                                logger.error(
                                    "codex stream timed out (no line in %.1f s)",
                                    timeout_val,
                                    extra={"provider_id": self._provider.id, "model": model},
                                )
                                raise ProviderTimeoutError(
                                    f"codex stream stalled: no line received within "
                                    f"{timeout_val} s (provider_id={self._provider.id!r}, "
                                    f"model={model!r})",
                                    code="stream_timeout",
                                ) from exc
                            except PrimerError:
                                # A classified error this loop raised on purpose
                                # (a pre-event failing turn); it must not be
                                # folded into a mid-stream Error.
                                raise
                            except Exception as exc:
                                if terminal:
                                    # Done was already yielded: a late failure is a
                                    # log plus return, never an Error after the
                                    # terminal event.
                                    logger.warning(
                                        "codex: exception after Done (logged, not yielded): %s",
                                        type(exc).__name__,
                                        extra={"provider_id": self._provider.id, "model": model},
                                    )
                                    return
                                if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                                    # Defensive: the stdout reader normally just
                                    # EOFs when the app-server dies, so a pipe
                                    # error here is unexpected; route it to the
                                    # crash path, which quotes the stderr tail.
                                    logger.error(
                                        "codex pipe broken mid-stream",
                                        extra={
                                            "provider_id": self._provider.id,
                                            "model": model,
                                            "exception": type(exc).__name__,
                                        },
                                    )
                                else:
                                    err = describe_failure(
                                        ProviderError(str(exc) or type(exc).__name__, code="codex_step_failed"),
                                        exc, self._provider,
                                    )
                                    logger.error(
                                        "codex stream aborted",
                                        extra={
                                            "provider_id": self._provider.id,
                                            "model": model,
                                            "exception": type(exc).__name__,
                                        },
                                    )
                                    yield ChatError(fatal=True, code=err.code, message=err.message)
                                    return
                            if not terminal:
                                # The process stopped without a completed turn (a
                                # crash, or a cut-off stream). The stderr tail is
                                # only readable while the staging dir exists.
                                stderr_tail = read_stderr_tail(tmp).strip()
                                try:
                                    returncode = await asyncio.wait_for(proc.wait(), timeout=2.0)
                                except TimeoutError:
                                    returncode = None
                                if returncode is not None:
                                    message = (
                                        f"the codex app-server exited without completing "
                                        f"the turn (code {returncode})"
                                    )
                                else:
                                    message = "the codex app-server stopped without completing the turn"
                                if stderr_tail:
                                    message += f": {stderr_tail[-500:]}"
                                # The message (with the stderr tail) goes through
                                # describe_failure before it leaves the adapter.
                                err = describe_failure(
                                    ProviderError(message, code="codex_cli_failed"),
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
                                f"the codex app-server could not be spawned: {exc}",
                                code="codex_spawn_failed",
                            ),
                            exc, self._provider,
                        )
                        logger.error(
                            "codex could not spawn the app-server",
                            extra={
                                "provider_id": self._provider.id,
                                "model": model,
                                "exception": type(exc).__name__,
                            },
                        )
                        raise err from exc
            except Exception as exc:
                _metrics.llm_failure_total.labels(kind, type(exc).__name__).inc()
                raise
            finally:
                span.set_attribute("llm.usage.tokens_in", tokens_in)
                span.set_attribute("llm.usage.tokens_out", tokens_out)
                _metrics.llm_tokens_total.labels(kind, "in").inc(tokens_in)
                _metrics.llm_tokens_total.labels(kind, "out").inc(tokens_out)
                _metrics.llm_duration_seconds.labels(kind).observe(time.monotonic() - t0)

    async def _handshake_lines(
        self,
        proc: asyncio.subprocess.Process,
        tmp: Path,
        *,
        model: str,
        base_instructions: str,
        dev_instructions: str,
        dyn_tools: list[dict[str, Any]],
        inject_items: list[dict[str, Any]],
        turn_input: list[dict[str, Any]],
        effort: str | None,
        summary: str | None,
        schema: dict[str, Any] | None,
    ) -> AsyncIterator[dict[str, Any]]:
        """The app-server startup handshake, then the stream of its JSON lines.

        Sends ``initialize`` -> (its response) -> ``initialized`` ->
        ``thread/start`` -> (``thread/inject_items``) -> ``turn/start`` over
        stdin, reading the response of each request from stdout; a
        notification or server request that arrives while the handshake reads
        is buffered and yielded first, so nothing the app-server said is lost.
        A JSON-RPC error or an early EOF fails the open, and the connect
        timeout bounds the whole handshake (the first pull of the returned
        iterator performs it).
        """
        stdin = proc.stdin
        stdout = proc.stdout
        if stdin is None or stdout is None:
            raise ProviderError(
                "the codex app-server was spawned without its stdio pipes",
                code="codex_handshake_failed",
            )
        buffered: list[dict[str, Any]] = []

        async def send(obj: dict[str, Any]) -> None:
            stdin.write(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")
            await stdin.drain()

        async def read_response(rpc_id: int) -> dict[str, Any]:
            while True:
                msg = await self._next_line(stdout)
                if msg is None:
                    raise ProviderError(
                        f"the codex app-server closed stdout before answering request {rpc_id}",
                        code="codex_handshake_failed",
                    )
                if "method" not in msg and msg.get("id") == rpc_id:
                    error = msg.get("error")
                    if error is not None:
                        detail = error.get("message") if isinstance(error, dict) else str(error)
                        raise ProviderError(
                            f"the codex app-server rejected request {rpc_id}: {detail}",
                            code="codex_handshake_failed",
                        )
                    return msg.get("result") or {}
                buffered.append(msg)

        await send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "primer", "version": "0.6.0"},
                "capabilities": {"experimentalApi": True},
            },
        })
        await read_response(1)
        await send({"jsonrpc": "2.0", "method": "initialized"})
        await send({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "thread/start",
            "params": {
                "model": model,
                "ephemeral": True,
                "cwd": str(tmp / "cwd"),
                "sandbox": "read-only",
                "approvalPolicy": "untrusted",
                "environments": [],
                "baseInstructions": base_instructions,
                "developerInstructions": dev_instructions,
                "dynamicTools": dyn_tools,
                "experimentalRawEvents": True,
            },
        })
        thread = await read_response(2)
        thread_id = (thread.get("thread") or {}).get("id")
        if not isinstance(thread_id, str) or not thread_id:
            raise ProviderError(
                "the codex app-server did not return a thread id",
                code="codex_handshake_failed",
            )
        if inject_items:
            await send({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "thread/inject_items",
                "params": {"threadId": thread_id, "items": inject_items},
            })
            await read_response(3)
        turn_params: dict[str, Any] = {"threadId": thread_id, "input": turn_input}
        if effort:
            turn_params["effort"] = effort
        if summary:
            turn_params["summary"] = summary
        if schema is not None:
            turn_params["outputSchema"] = schema
        await send({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "turn/start",
            "params": turn_params,
        })
        await read_response(4)
        for msg in buffered:
            yield msg
        while True:
            msg = await self._next_line(stdout)
            if msg is None:
                return
            yield msg

    @staticmethod
    async def _next_line(stdout: asyncio.StreamReader) -> dict[str, Any] | None:
        """One parsed JSON-RPC object of the app-server's stdout, or None at EOF.

        Blank and non-JSON lines are skipped: the app-server is the only
        writer of a well-formed stream, and a torn line must not kill the
        step.
        """
        while True:
            raw = await stdout.readline()
            if not raw:
                return None
            text = raw.decode("utf-8", "replace").strip()
            if not text:
                continue
            try:
                parsed = json.loads(text)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
