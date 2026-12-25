"""MCP-protocol :class:`ToolsetProvider` implementation.

Connects to an MCP server over stdio (subprocess; per-dispatch lifetime,
started and closed around each dispatch) or HTTP (streamable-http
transport; one short-lived session per call). Both transports share the
request-translation logic in this file.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any, ClassVar

import mcp.types as mcp_types
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from primer.access.person import person_for_tool
from primer.common.log import redact_url_secrets
from primer.common.netguard import EgressRefused
from primer.common.mcp_errors import classify_mcp_exception
from primer.int.toolset import ToolsetProvider
from primer.llm._failure import mask_values
from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import AuthRequiredError, ConfigError, PrimerError
from primer.model.mcp_oauth import McpSignInRequiredError
from primer.model.provider import (
    HttpConfig,
    McpConfig,
    StdioConfig,
    Toolset,
    ToolsetProviderType,
    TransportType,
)
from primer.model.yield_ import ToolContext, Yielded
from primer.toolset.oauth.bearer import McpBearerAuth
from primer.toolset.oauth.service import OAuthTarget, ToolsetOAuthService

if TYPE_CHECKING:
    from primer.worker.yield_resume_registry import ResumeContext


# Canonical tool_name for MCP task parks in the resume registry.
# Each individual MCP task tool keeps its own user-facing name but
# yields under this synthetic name so a single resume hook can
# service all of them — the per-task metadata in resume_metadata
# carries the specifics (task_id, toolset_id, original tool name).
MCP_TASK_PARK_NAME = "__mcp_task__"


def is_mcp_task_tool(tool: mcp_types.Tool) -> bool:
    """Whether ``tool`` advertises task-style execution.

    Per the MCP 2025-11-25 ``tools/tasks`` extension, a tool's
    ``execution.task_support`` may be ``forbidden`` / ``optional`` /
    ``required``. The first two short-circuit to synchronous calls
    when the caller doesn't ask for task mode; ``required`` means
    the server only supports task-style invocation.
    """
    execution = getattr(tool, "execution", None)
    if execution is None:
        return False
    return execution.task_support in ("optional", "required")


logger = logging.getLogger(__name__)

#: How long a tool listing is kept, and a listing failure (a dead server is asked once per this, not once per turn).
LIST_CACHE_TTL_SECONDS = 30.0
LIST_FAILURE_TTL_SECONDS = 15.0


class McpEgressRefused(ConfigError):
    """The toolset's MCP server is at an internal address and the toolset was not authored by an admin (SSRF guard, review of workspaces W25)."""


def _egress_refusal(exc: BaseException, _seen: set[int] | None = None) -> EgressRefused | None:
    """The :class:`EgressRefused` inside ``exc`` (through exception groups and the cause / context chain), else ``None``."""
    seen = _seen if _seen is not None else set()
    if id(exc) in seen:
        return None
    seen.add(id(exc))
    if isinstance(exc, EgressRefused):
        return exc
    for inner in getattr(exc, "exceptions", ()):
        found = _egress_refusal(inner, seen)
        if found is not None:
            return found
    for inner in (exc.__cause__, exc.__context__):
        if inner is not None:
            found = _egress_refusal(inner, seen)
            if found is not None:
                return found
    return None


class McpToolsetProvider(ToolsetProvider):
    """MCP-protocol tool source.

    Stdio servers run as a per-dispatch subprocess: the subprocess and
    MCP session are started at the beginning of a dispatch (a single
    :meth:`call` / :meth:`list_tools` / task operation) and torn down
    when that dispatch finishes -- even on error. They are NOT kept
    alive for the provider's lifetime. This avoids stranding a live
    subprocess on one worker that cannot serve a call landing on
    another worker, at the cost of re-running the init handshake per
    dispatch (accepted; within one dispatch the session is reused).
    HTTP servers open a short-lived ``streamable_http`` session per
    call (cheap; the SDK has no long-lived equivalent for stateless
    HTTP MCP).

    For an HTTP toolset with an OAuth block, the OAuth service supplies the
    bearer token of the person the dispatch acts for
    (:func:`primer.access.person.person_for_tool`: the run's ``initiated_by``
    when a ``ToolContext`` comes with the call, else the acting person), or
    the shared token of a client-credentials toolset. The provider is cached
    per toolset and shared by every caller, so the person is read per
    dispatch, never stored. A dispatch for nobody gets no browser token. A
    rejected token is refreshed once by the transport auth flow; a sign-in
    failure is surfaced after the SDK transport closes so its internal task
    group cannot swallow the error.
    """

    # Listing means a round trip to another process or host that can be down, can need a sign-in, or can accept the
    # connection and never answer: a turn bounds it and leaves the toolset out when it cannot list (design 20 Q4).
    lists_remotely: ClassVar[bool] = True
    outside: ClassVar[bool] = True

    def __init__(
        self,
        toolset_id: str,
        config: McpConfig,
        *,
        oauth: ToolsetOAuthService | None = None,
        client_name: str = "primer",
        client_version: str = "0.0.1",
        allowed_stdio_commands: frozenset[str] | None = None,
        egress_guard: bool | Callable[[], Awaitable[bool]] = False,
        list_cache_ttl_seconds: float = LIST_CACHE_TTL_SECONDS,
        list_failure_ttl_seconds: float = LIST_FAILURE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``list_cache_ttl_seconds`` / ``list_failure_ttl_seconds``: how long a tool listing, and a listing failure, is kept (see ``_fetch_mcp_tools``).

        ``egress_guard``: whether an http / sse connection goes through the egress guard (:mod:`primer.toolset.mcp_egress`: internal
        addresses refused at connect time, ``PRIMER_EGRESS_ALLOW`` opts them in). A callable is awaited per dispatch, so a role change of the
        toolset's author takes effect without rebuilding the provider. The registry guards every toolset an admin did not author; ``False``
        (the default) leaves a transient or test provider as it was.

        ``allowed_stdio_commands``: when set, ``stdio_cfg.command[0]``
        must match one of these strings exactly or :meth:`_open_session`
        raises :class:`ConfigError`. ``None`` (the default) means no
        allowlist is enforced -- the caller has decided either that all
        Toolset rows are operator-trusted or that the auth layer
        upstream gates who can create stdio toolsets at all. Operators
        running multi-tenant deployments SHOULD set an allowlist.
        """
        self._toolset_id = toolset_id
        self._config = config
        self._oauth = oauth
        self._client_name = client_name
        self._client_version = client_version
        self._allowed_stdio_commands = allowed_stdio_commands
        self._egress_guard = egress_guard

        # Cache of MCP tool names that advertise task-style execution.
        # Populated as a side-effect of ``list_tools`` so subsequent
        # ``call`` invocations can route task tools to the yielding
        # path without re-listing.
        self._task_tools: set[str] = set()

        # The listing cache. The provider is cached per toolset (and dropped with it when the toolset changes: ProviderRegistry), the tool manager
        # is rebuilt every turn, so without this every turn paid a handshake and tools/list per MCP toolset, and a dead server a full listing
        # timeout. Key: (user, OAuth token fingerprint, egress guard state, config hash), so one person's listing is never another's.
        self._list_ttl = list_cache_ttl_seconds
        self._failure_ttl = list_failure_ttl_seconds
        self._clock = clock
        self._config_hash = hashlib.sha256(config.model_dump_json().encode()).hexdigest()[:16]
        self._list_cache: dict[tuple, tuple[float, list[mcp_types.Tool], set[str]]] = {}
        self._list_failures: dict[tuple, tuple[float, BaseException]] = {}

    def invalidate_listing(self) -> None:
        """Forget every cached listing and failure (the next listing asks the server)."""
        self._list_cache.clear()
        self._list_failures.clear()

    async def _list_key(self) -> tuple:
        """The cache key for the acting person. Reading the token here is what keeps a sign-out from being hidden by the cache: a person with no
        usable sign-in raises exactly as an uncached listing would, before any cached entry is looked at."""
        person = person_for_tool(None)
        fingerprint = None
        http_cfg = self._config.config
        if isinstance(http_cfg, HttpConfig) and http_cfg.oauth is not None and self._oauth is not None:
            target = OAuthTarget.from_toolset(
                Toolset(id=self._toolset_id, provider=ToolsetProviderType.MCP, config=self._config), person,
            )
            assert target is not None
            token = await self._oauth.access_token(target)
            fingerprint = hashlib.sha256(token.encode()).hexdigest()[:16]
        guard = self._egress_guard
        guarded = await guard() if callable(guard) else bool(guard)
        return (person.user_id, fingerprint, guarded, self._config_hash)

    async def note_list_timeout(self) -> None:
        """A listing of this toolset ran out of time (the turn gave up on it): remember that briefly, so the next turn does not wait the full
        listing timeout again for a server that has not come back."""
        try:
            key = await self._list_key()
        except Exception:  # noqa: BLE001 - the timeout is already the answer; a key that cannot be built just means no note
            return
        self._list_failures[key] = (self._clock() + self._failure_ttl, TimeoutError("did not list its tools in time"))

    def _classified(self, exc: Exception) -> PrimerError:
        """``classify_mcp_exception(exc)`` with the toolset's configured header values masked in its text.

        A header value pasted with trailing whitespace is refused by h11 before the request leaves, and the library's message quotes the value whole
        (``Illegal header value b'Bearer sk-...\\n'``). This text is served by ``GET /v1/toolsets/{id}/tools`` (502), by ``GET /v1/tools`` as the
        toolset's ``unavailable_reason`` to every user who opens the agent picker, by the ``list_toolset_tools`` system tool to the agent (and so to the
        model vendor) and by the catalogue's log (security ticket 01a11eda-2031). URL credentials are masked as well.
        """
        err = classify_mcp_exception(exc)
        masked = redact_url_secrets(mask_values(err.message, self._header_secrets()))
        if masked != err.message:
            err.message = masked
            err.args = (masked,)
        return err

    def _header_secrets(self) -> list[str]:
        """The values configured as HTTP headers (``Authorization``, ``X-Api-Key``, ...): secrets, whatever the header is called."""
        config = self._config.config
        return [value.get_secret_value() for value in config.headers.values()] if isinstance(config, HttpConfig) else []

    # ---------- public API ------------------------------------------------

    def required_role(self, tool_name: str) -> str:
        """RBAC floor for an external (operator-configured) MCP tool.

        Override the base ABC default of ``"admin"`` (fail-closed) with
        ``"user"``. External MCP tools are operator-exposed third-party
        tools: the operator's decision to configure and expose this MCP
        toolset IS the authorization decision, so the per-tool floor
        should default them to ``"user"`` -- preserving the pre-floor
        behaviour where any authenticated, non-restricted user could call
        them. Fail-closing these to ``"admin"`` (the ABC default) would
        instead lock every non-admin invoker out of every operator-exposed
        external tool, which is a regression, not a safeguard.

        This provider has no per-tool ``required_role`` registry of its
        own, so the floor is uniform across the toolset's tools. An
        operator who wants to gate a specific external tool higher can do
        so separately (e.g. via a policy layer above this provider); this
        method only sets the default floor.
        """
        del tool_name  # uniform floor across this toolset's tools
        return "user"

    def is_yielding(self, tool_name: str) -> bool:
        """A task-mode tool parks the turn (:meth:`call` raises ``YieldToWorker``); known from the latest listing."""
        return tool_name in self._task_tools

    async def list_tools(
        self,
        *,
        principal: str | None = None,
    ) -> AsyncIterator[Tool]:
        # Materialise the MCP round-trip in a PLAIN coroutine, then yield from
        # the finished list. list_tools must not hold the MCP session open
        # across `yield`s: the session runs an anyio task group, and driving it
        # from inside an async generator lets the generator's finalisation tear
        # the task group down in a different task on error (see _open_session's
        # note) -- which surfaced as a hung request / generic 500.
        for mcp_tool in await self._fetch_mcp_tools(principal=principal):
            yield self._mcp_tool_to_primer(mcp_tool)

    async def _fetch_mcp_tools(
        self,
        *,
        principal: str | None = None,
    ) -> list[mcp_types.Tool]:
        """The tool listing: the cached one while it is fresh, else :meth:`_fetch_mcp_tools_uncached` (whose answer, or failure, is kept briefly).

        A sign-in or auth failure is never kept (signing in again must work at once), and neither is a cancellation.
        """
        key = await self._list_key()
        now = self._clock()
        hit = self._list_cache.get(key)
        if hit is not None and hit[0] > now:
            self._task_tools = set(hit[2])
            return list(hit[1])
        failed = self._list_failures.get(key)
        if failed is not None and failed[0] > now:
            raise failed[1]
        try:
            tools = await self._fetch_mcp_tools_uncached(principal=principal)
        except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
            raise
        except Exception as exc:
            if not isinstance(exc, (McpSignInRequiredError, AuthRequiredError)):
                self._list_failures[key] = (self._clock() + self._failure_ttl, exc)
            raise
        self._list_failures.pop(key, None)
        self._list_cache[key] = (self._clock() + self._list_ttl, list(tools), set(self._task_tools))
        return tools

    async def _fetch_mcp_tools_uncached(
        self,
        *,
        principal: str | None = None,
    ) -> list[mcp_types.Tool]:
        """One MCP ``tools/list`` round-trip, fully contained in this coroutine.

        Connection / handshake / listing failures are mapped onto the primer
        error hierarchy so a broken toolset degrades (502 / ``available:false``)
        instead of escaping as an unhandled 500.
        """
        try:
            async with self._open_session(principal=principal) as session:
                try:
                    result = await session.list_tools()
                except Exception as exc:
                    raise self._classified(exc) from exc
        except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
            raise
        except PrimerError:
            raise
        except Exception as exc:
            # Session ENTER failures (launch, handshake) classify too:
            # exactly which exception a dead-on-arrival stdio server
            # produces is timing- and loop-dependent (McpError
            # "Connection closed" on one box, a scope cancel on
            # another), and the docstring's promise is that every one
            # of them degrades instead of escaping as an unhandled 500.
            raise self._classified(exc) from exc

        # Refresh the task-tools cache off the latest list. Server may
        # have added / removed task-style annotations between calls;
        # refreshing here keeps the call-time decision fresh without
        # an extra round trip.
        self._task_tools = {
            t.name for t in result.tools if is_mcp_task_tool(t)
        }
        return result.tools

    async def call(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        principal: str | None = None,
        ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        # Task-style dispatch: when the tool advertises task support
        # AND the worker passed a ToolContext (so we can form a unique
        # event_key), invoke task mode and return Yielded. The provider
        # base class catches the Yielded sentinel and raises
        # YieldToWorker. Without ctx (legacy callers), fall through to
        # the synchronous path — a task-required tool will then fail
        # at the server, which is the right behaviour for the caller.
        if ctx is not None and tool_name in self._task_tools:
            from primer.model.yield_ import YieldToWorker  # local: cycle

            yielded = await self._call_task_mode(
                session_id=ctx.session_id,
                tool_call_id=ctx.tool_call_id,
                tool_name=tool_name,
                arguments=arguments,
                principal=principal,
                ctx=ctx,
            )
            raise YieldToWorker(yielded, tool_call_id=ctx.tool_call_id)

        async with self._open_session(principal=principal, ctx=ctx) as session:
            try:
                result = await session.call_tool(tool_name, arguments=arguments)
            except Exception as exc:
                # The call failed: the server may have changed under a cached listing (a removed tool, a restart). Re-list on the next turn.
                self.invalidate_listing()
                raise self._classified(exc) from exc

            return self._mcp_call_result_to_primer(result)

    async def _call_task_mode(
        self,
        *,
        session_id: str | None,
        tool_call_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        principal: str | None,
        ctx: ToolContext | None = None,
    ) -> Yielded:
        """Issue a task-style tools/call and return a Yielded sentinel.

        The MCP server replies with a Task reference (carried in
        ``CallToolResult.meta['task']``). We build the event_key off
        ``(toolset_id, task_id)`` so the bridge can match parks
        cross-process and so each MCP server has its own task
        namespace.
        """
        async with self._open_session(principal=principal, ctx=ctx) as session:
            try:
                result = await session.call_tool(
                    tool_name,
                    arguments=arguments,
                    meta={"task": {}},  # request task-style execution
                )
            except Exception as exc:
                raise self._classified(exc) from exc

        # Extract the task id. Tolerate slight variations in where
        # the server returns it: result.meta or result._meta, with a
        # nested `task` object.
        meta = getattr(result, "_meta", None) or getattr(result, "meta", None) or {}
        task_obj = meta.get("task") if isinstance(meta, dict) else None
        if not task_obj or not isinstance(task_obj, dict):
            raise ConfigError(
                f"MCP toolset {self._toolset_id!r}: task-style call to "
                f"{tool_name!r} returned no task reference; the server "
                "may not implement the tasks extension correctly."
            )
        task_id = task_obj.get("taskId") or task_obj.get("task_id")
        if not task_id:
            raise ConfigError(
                f"MCP toolset {self._toolset_id!r}: task reference missing "
                f"taskId for {tool_name!r}"
            )

        # Pluck the server-suggested poll interval if present — the
        # bridge uses it to back off cheaper than its default.
        poll_interval = task_obj.get("pollInterval")

        return Yielded(
            tool_name=MCP_TASK_PARK_NAME,
            event_key=f"mcp_task:{self._toolset_id}:{task_id}",
            timeout=None,  # honour the global yield cap
            resume_metadata={
                "task_id": task_id,
                "toolset_id": self._toolset_id,
                "tool_name": tool_name,
                "poll_interval_ms": poll_interval,
                "tool_call_id": tool_call_id,
                "session_id": session_id,
            },
        )

    async def poll_task_status(
        self,
        task_id: str,
        *,
        principal: str | None = None,
    ) -> mcp_types.GetTaskResult:
        """Send a ``tasks/get`` request for ``task_id``. Used by the bridge."""
        # mcp>=2.0: ClientRequest is a bare type-hint union now (not a
        # RootModel wrapper class) - send_request calls .model_dump()
        # directly on the request it's given, so pass the concrete
        # request object unwrapped.
        request = mcp_types.GetTaskRequest(
            params=mcp_types.GetTaskRequestParams(taskId=task_id),
        )
        async with self._open_session(principal=principal) as session:
            try:
                return await session.send_request(
                    request, mcp_types.GetTaskResult,
                )
            except Exception as exc:
                raise self._classified(exc) from exc

    async def fetch_task_result(
        self,
        task_id: str,
        *,
        principal: str | None = None,
    ) -> dict[str, Any]:
        """Send a ``tasks/result`` request once the task is terminal."""
        request = mcp_types.GetTaskPayloadRequest(
            params=mcp_types.GetTaskPayloadRequestParams(taskId=task_id),
        )
        async with self._open_session(principal=principal) as session:
            try:
                # mcp>=2.0: GetTaskPayloadResult no longer retains the
                # payload's wire fields as pydantic "extra" data (its own
                # docstring: "which MCPModel does not retain"; empirically
                # confirmed - model_dump() returns only {"meta": None}).
                # Validate directly into the original request's own result
                # type instead, per the SDK's own guidance in that
                # docstring. Task mode is only ever used for tool calls
                # here (_call_task_mode's only caller is call()), so
                # CallToolResult is always the right shape.
                result = await session.send_request(
                    request, mcp_types.CallToolResult,
                )
            except Exception as exc:
                raise self._classified(exc) from exc
        # by_alias=True keeps the historical camelCase wire shape
        # (isError/content/structuredContent) the bridge
        # (primer/bus/mcp_tasks.py) and mcp_task_resume below both
        # depend on - mcp>=2.0's model_dump default switched to the
        # snake_case Python field names.
        return result.model_dump(mode="json", exclude_none=False, by_alias=True)

    async def cancel_task(
        self,
        task_id: str,
        *,
        principal: str | None = None,
    ) -> None:
        """Send a ``tasks/cancel`` request. Best-effort — caller swallows."""
        request = mcp_types.CancelTaskRequest(
            params=mcp_types.CancelTaskRequestParams(taskId=task_id),
        )
        async with self._open_session(principal=principal) as session:
            try:
                await session.send_request(
                    request, mcp_types.CancelTaskResult,
                )
            except Exception as exc:
                raise self._classified(exc) from exc

    async def aclose(self) -> None:
        """No-op: stdio subprocesses are per-dispatch and already closed.

        Both transports now close their subprocess / session at the end
        of each dispatch (see :meth:`_open_session`), so there is no
        long-lived state to tear down here. Retained for interface
        compatibility with callers that close providers explicitly.
        """
        return None

    # ---------- session management ---------------------------------------

    @asynccontextmanager
    async def _open_session(self, *, principal: str | None = None, ctx: ToolContext | None = None):
        """Yield a ready :class:`mcp.ClientSession` for one dispatch.

        Stdio: starts a fresh subprocess + session at the start of the
        ``with`` block and tears it down (subprocess terminated, pipes
        closed, async contexts exited) when the block exits, even on
        error. The subprocess is local to this dispatch -- concurrent
        dispatches each get their own subprocess, so there is no shared
        cached session to stomp. HTTP: opens a fresh session per call.
        ``principal`` remains accepted for the common provider interface; it
        never selects an OAuth token. The token is that of
        ``person_for_tool(ctx)``.

        Subclasses may override this entirely (used in tests to inject a
        pre-built session over in-memory streams).
        """
        if self._config.transport == TransportType.STDIO:
            stack = AsyncExitStack()
            session = await self._enter_stdio_session(stack)
            try:
                yield session
            finally:
                await stack.aclose()
            return

        if self._config.transport in (TransportType.HTTP, TransportType.SSE):
            assert isinstance(self._config.config, HttpConfig)
            http_cfg: HttpConfig = self._config.config

            # headers values are SecretStr (masked on every API read path);
            # unwrap here, at the network boundary, where the real token is
            # what has to go on the wire.
            base_headers: dict[str, str] = {
                k: v.get_secret_value() for k, v in http_cfg.headers.items()
            }
            headers = base_headers if base_headers else None
            guard = self._egress_guard
            guarded = await guard() if callable(guard) else bool(guard)
            auth: McpBearerAuth | None = None
            if http_cfg.oauth is not None and self._oauth is not None:
                target = OAuthTarget.from_toolset(
                    Toolset(
                        id=self._toolset_id,
                        provider=ToolsetProviderType.MCP,
                        config=self._config,
                    ),
                    person_for_tool(ctx),
                )
                assert target is not None
                token = await self._oauth.access_token(target)
                auth = McpBearerAuth(self._oauth, target, token)

            # Structured, lexically-nested `async with` -- NOT AsyncExitStack.
            # The HTTP/SSE transport client runs an anyio task group whose
            # cancel scope must be entered AND exited in the same task. AsyncExitStack defers
            # its __aexit__ callbacks, so on any failure (a refused connection is
            # the common case -- e.g. a containerised Primer reaching a host
            # `localhost:PORT` MCP URL) the task group got torn down in a
            # different task -> "Attempted to exit cancel scope in a different
            # task than it was entered in". That RuntimeError escaped the
            # caller's error handling as a generic 500 and took the whole
            # /v1/tools catalogue down with it. Lexical nesting keeps enter+exit
            # in one task; the try/except maps connection/handshake failures
            # onto the documented ProviderError/NetworkError envelope.
            #
            # The two wire protocols no longer share one call shape (mcp>=2.0):
            # legacy HTTP+SSE's sse_client still takes headers= directly, but
            # streamable_http_client (renamed from streamablehttp_client) DROPPED
            # its own headers= param in favour of an injected httpx.AsyncClient
            # (http_client=) - see mcp.client.streamable_http.streamable_http_client's
            # docstring. create_mcp_http_client is the SDK's own private factory
            # for that client (same one streamable_http_client itself builds
            # internally when http_client=None); importing it directly is the
            # only way to keep the "recommended MCP timeouts" default while also
            # injecting our headers.
            try:
                if self._config.transport == TransportType.SSE:
                    from mcp.client.sse import sse_client

                    sse_kwargs: dict[str, Any] = {}
                    if guarded:
                        from primer.toolset.mcp_egress import guarded_mcp_http_client

                        sse_kwargs["httpx_client_factory"] = guarded_mcp_http_client
                    async with sse_client(
                        url=http_cfg.url, headers=headers, auth=auth, **sse_kwargs,
                    ) as (read, write):
                        async with ClientSession(read, write, read_timeout_seconds=self._config.read_timeout_seconds) as session:
                            await session.initialize()
                            yield session
                else:
                    from mcp.client.streamable_http import streamable_http_client
                    from mcp.shared._httpx_utils import create_mcp_http_client

                    if guarded:
                        from primer.toolset.mcp_egress import guarded_mcp_http_client as create_mcp_http_client  # noqa: PLC0415

                    async with create_mcp_http_client(headers=headers, auth=auth) as http_client:
                        async with streamable_http_client(
                            url=http_cfg.url, http_client=http_client,
                        ) as (read, write):
                            async with ClientSession(read, write, read_timeout_seconds=self._config.read_timeout_seconds) as session:
                                await session.initialize()
                                yield session
            except (ConfigError, GeneratorExit):
                raise
            except Exception as exc:
                refusal = _egress_refusal(exc) if guarded else None
                if refusal is not None:
                    raise McpEgressRefused(f"toolset {self._toolset_id!r}: {refusal}") from exc
                if auth is not None and auth.sign_in_required is not None:
                    from primer.model.mcp_oauth import McpSignInRequiredError

                    raise McpSignInRequiredError(
                        self._toolset_id, reason=auth.sign_in_required, per_user=target.per_user,
                    ) from exc
                if auth is not None and auth.failure is not None:
                    raise auth.failure from exc
                raise self._classified(exc) from exc
            return

        raise ConfigError(f"unknown transport {self._config.transport!r}")

    async def _enter_stdio_session(self, stack: AsyncExitStack) -> ClientSession:
        """Start a per-dispatch stdio subprocess + initialised session.

        The subprocess and session are registered on ``stack`` so the
        caller (``_open_session``) tears them down when the dispatch
        finishes. No session is cached on the provider -- every dispatch
        launches and closes its own subprocess. On any failure during
        setup the stack is closed here so a half-built subprocess never
        leaks.
        """
        assert isinstance(self._config.config, StdioConfig)
        stdio_cfg: StdioConfig = self._config.config
        # Allowlist enforcement: when an operator-supplied allowlist
        # is in effect, refuse to launch any binary not on it.
        if self._allowed_stdio_commands is not None:
            if stdio_cfg.command[0] not in self._allowed_stdio_commands:
                raise ConfigError(
                    f"toolset {self._toolset_id!r}: stdio command "
                    f"{stdio_cfg.command[0]!r} is not in the allowlist; "
                    "set `allowed_stdio_commands` on the registry / "
                    "AppConfig to permit it."
                )
        # env values are SecretStr (masked on every API read path); unwrap
        # here, at the subprocess boundary, where the MCP server needs the
        # real credential in its environment.
        params = StdioServerParameters(
            command=stdio_cfg.command[0],
            args=list(stdio_cfg.command[1:]),
            env=(
                {k: v.get_secret_value() for k, v in stdio_cfg.env.items()}
                if stdio_cfg.env
                else None
            ),
        )

        try:
            read, write = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(read, write, read_timeout_seconds=self._config.read_timeout_seconds))
            await session.initialize()
        except FileNotFoundError as exc:
            await stack.aclose()
            raise ConfigError(
                f"toolset {self._toolset_id!r}: stdio command "
                f"{stdio_cfg.command[0]!r} could not be launched "
                f"(executable not found on PATH)"
            ) from exc
        except PermissionError as exc:
            await stack.aclose()
            raise ConfigError(
                f"toolset {self._toolset_id!r}: stdio command "
                f"{stdio_cfg.command[0]!r} could not be launched "
                f"(permission denied)"
            ) from exc
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as exc:  # noqa: BLE001
            # BaseException on purpose. A launched process that is not
            # an MCP server (or dies mid-handshake) makes the mcp
            # client's OWN task group cancel ``initialize()``, so the
            # failure arrives as CancelledError - a BaseException. The
            # old ``except Exception`` missed it: the half-entered
            # stack leaked, the event loop finalized its generators in
            # a DIFFERENT task, and anyio's cancel-scope wreckage then
            # cancelled the CALLER at a later await - every consumer of
            # this provider (the /v1/tools catalogue first among them)
            # answered a blanket 500 for one broken toolset.
            try:
                await stack.aclose()
            except BaseException:  # noqa: BLE001 - teardown wreckage
                logger.debug(
                    "stdio teardown wreckage for toolset %r",
                    self._toolset_id, exc_info=True,
                )
            if isinstance(exc, asyncio.CancelledError):
                # Absorb the scope's leaked cancel (it would re-fire at
                # the caller's next await) and surface a real error.
                current = asyncio.current_task()
                if current is not None:
                    while current.cancelling() > 0:
                        current.uncancel()
                raise ConfigError(
                    f"toolset {self._toolset_id!r}: stdio command "
                    f"{stdio_cfg.command[0]!r} did not complete the MCP "
                    "handshake (not an MCP server, or it exited "
                    "immediately)"
                ) from exc
            if isinstance(exc, Exception):
                # Classified here, not by each caller: call and the task requests enter the session outside their own try (AG-M15).
                raise self._classified(exc) from exc
            raise

        logger.info(
            "Started per-dispatch stdio MCP subprocess for toolset %r",
            self._toolset_id,
        )
        return session

    # ---------- translation ----------------------------------------------

    def _mcp_tool_to_primer(self, t: mcp_types.Tool) -> Tool:
        return Tool(
            id=t.name,
            description=t.description or "",
            toolset_id=self._toolset_id,
            args_schema=t.input_schema or {"type": "object", "properties": {}},
            yields=is_mcp_task_tool(t),
            # The server's own hint: such a call may run beside others, and is run again after a worker died inside it.
            read_only=bool(t.annotations and t.annotations.read_only_hint),
        )

    def _mcp_call_result_to_primer(
        self,
        r: mcp_types.CallToolResult,
    ) -> ToolCallResult:
        text_chunks: list[str] = []
        non_text: list[dict[str, Any]] = []
        for item in r.content:
            if isinstance(item, mcp_types.TextContent):
                text_chunks.append(item.text)
                continue
            non_text.append(item.model_dump(mode="json"))

        if non_text:
            text_chunks.append(
                "```json\n" + json.dumps(non_text, indent=2) + "\n```"
            )
        if not text_chunks and r.structured_content is not None:
            # A result with only structuredContent reached the model as "" (AG-L3).
            text_chunks.append(json.dumps(r.structured_content))

        extended: dict[str, Any] | None = None
        if non_text:
            extended = {
                "content": [item.model_dump(mode="json") for item in r.content],
            }

        return ToolCallResult(
            output="\n".join(text_chunks),
            is_error=bool(r.is_error),
            extended=extended,
        )


# ===========================================================================
# MCP task resume hook
# ===========================================================================


def mcp_task_resume(
    yield_metadata: dict[str, Any],
    event_payload: Any,
    ctx: "ResumeContext",
) -> ToolCallResult:
    """Resume hook for MCP-task yields.

    The bridge publishes ``{"result": <CallToolResult-shaped dict>}``
    on the bus when a task transitions to a terminal state. This hook
    translates that payload into a Primer :class:`ToolCallResult`:
    ``timed_out`` at the deadline, and on a cancel the cancel contract's
    result (``cancelled``, ``cancel_reason``, ``task_id``,
    ``elapsed_seconds``). The upstream MCP task is not asked to cancel
    on either; it runs on to its own terminal state and, once the park
    resumes, the bridge's next tick no longer polls it, so its
    completion is never delivered.
    """
    from primer.model.yield_ import YieldCancelled, YieldTimeout  # local: cycle

    task_id = yield_metadata.get("task_id", "")
    if isinstance(event_payload, YieldTimeout):
        return ToolCallResult(
            output=json.dumps(
                {
                    "timed_out": True,
                    "task_id": task_id,
                    "elapsed_seconds": event_payload.elapsed_seconds,
                }
            ),
            is_error=False,
        )
    if isinstance(event_payload, YieldCancelled):
        return ToolCallResult(
            output=json.dumps(
                {
                    "cancelled": True,
                    "task_id": task_id,
                    "cancel_reason": event_payload.reason,
                    "elapsed_seconds": event_payload.elapsed_seconds,
                }
            ),
            is_error=False,
        )
    # Real completion. The bridge wraps the CallToolResult payload
    # under a `result` key.
    result_blob = (
        event_payload.get("result")
        if isinstance(event_payload, dict)
        else None
    )
    if not isinstance(result_blob, dict):
        return ToolCallResult(
            output=json.dumps({"task_id": task_id, "result": result_blob}),
            is_error=False,
        )
    # If the upstream tool errored, propagate is_error so the LLM
    # surfaces it as a tool-error rather than success.
    is_error = bool(result_blob.get("isError", False))
    # Best-effort to extract text content for the LLM. The bridge may
    # send back a full CallToolResult-shaped dict (content array) or a
    # custom payload — handle both.
    content = result_blob.get("content")
    if isinstance(content, list):
        chunks: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                chunks.append(str(item.get("text", "")))
            elif isinstance(item, dict):
                chunks.append(json.dumps(item))
        output = "\n".join(chunks) if chunks else json.dumps(result_blob)
    else:
        output = json.dumps(result_blob)
    return ToolCallResult(output=output, is_error=is_error)


# Register the resume hook at module import. The hook is keyed under
# MCP_TASK_PARK_NAME — the synthetic tool_name we stamp into Yielded
# for task parks. Per-MCP-server / per-tool routing happens via
# resume_metadata.toolset_id, not via the tool_name.
from primer.worker.yield_resume_registry import register_resume_hook  # noqa: E402

register_resume_hook(MCP_TASK_PARK_NAME, mcp_task_resume)


__all__ = [
    "MCP_TASK_PARK_NAME",
    "McpToolsetProvider",
    "is_mcp_task_tool",
    "mcp_task_resume",
]
