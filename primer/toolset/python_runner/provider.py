"""ToolsetProvider over a python module.

Registration is done once at construction: the AST pass is pure, and the source
only changes when the toolset record does, at which point the provider is
rebuilt.

Yielding tools register a single module-level resume hook per scoped tool name.
The hook is a module global on purpose - registration is idempotent on the
(name, hook) pair, so rebuilding a provider re-registers the same object rather
than tripping the registry's overwrite guard.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import datetime
from functools import partial
from typing import Any, ClassVar

from primer.access.person import Person, person_for_tool, person_from_ref
from primer.access.tools import toolset_use
from primer.agent.stoppable_call import run_under_stop
from primer.int.toolset import ToolsetProvider
from primer.model.chat import Tool, ToolCallResult
from primer.model.principal import ActorRef, PrincipalRef
from primer.model.providers.toolset import PythonConfig
from primer.model.yield_ import ToolContext, YieldToWorker
from primer.secret.placeholders import SecretNotAvailableError, mask_values, redact_result, resolve
from primer.secret.registry import register_pairs
from primer.toolset.python_runner import runners
from primer.toolset.python_runner.door import call_primer
from primer.toolset.python_runner.protocol import (
    PHASE_CALL,
    PHASE_RESUME,
    build_request,
)
from primer.toolset.python_runner.registration import (
    RegisteredTool,
    RegistrationError,
    register_module,
)
from primer.toolset.python_runner.runners import LocalHardenedRunner
from primer.toolset.python_runner.yielding import YieldKindError, to_yielded
from primer.worker.yield_resume_registry import ResumeContext

logger = logging.getLogger(__name__)

_DEFAULT_ADDRESS_SPACE_BYTES = 512 * 1024 * 1024


def scoped_tool_name(toolset_id: str, tool_id: str) -> str:
    """The name a python tool parks under.

    Scoped because the resume registry is keyed by tool name process-wide and
    python tool names are operator-chosen: two toolsets both defining ``ask``
    would otherwise collide and the second registration would raise.
    """
    return f"{toolset_id}__{tool_id}"


async def python_tool_resume(
    yield_metadata: dict[str, Any],
    event_payload: Any,
    ctx: ResumeContext,
) -> ToolCallResult:
    """Resume hook shared by every python tool.

    Everything it needs to find the right toolset comes from the metadata the park stamped.
    """
    toolset_id = (yield_metadata or {}).get("toolset_id")
    tool_id = (yield_metadata or {}).get("tool_id")
    if not toolset_id or not tool_id:
        return ToolCallResult(
            output="this park is missing its toolset attribution and cannot "
            "be resumed",
            is_error=True,
        )
    if ctx.resolve_provider is None:
        return ToolCallResult(
            output=(
                f"{tool_id!r} cannot be resumed from here: this resume path "
                f"has no toolset registry in scope"
            ),
            is_error=True,
        )
    try:
        provider = await ctx.resolve_provider(toolset_id)
    except Exception as exc:  # noqa: BLE001 - surfaced as a tool error
        return ToolCallResult(
            output=f"could not reach toolset {toolset_id!r}: {exc}", is_error=True
        )
    if not isinstance(provider, PythonToolsetProvider):
        return ToolCallResult(
            output=f"toolset {toolset_id!r} is no longer a python toolset",
            is_error=True,
        )
    # The one door of every resume path, so a Stop reaches the second function here.
    result = await run_under_stop(
        lambda: provider.resume_tool(tool_id=tool_id, payload=event_payload, resume_metadata=yield_metadata), name=ctx.tool_name,
    )
    if result is None:
        from primer.agent.loop import _PARK_STOPPED_REFUSAL  # lazy: the loop imports the toolsets

        return ToolCallResult(output=_PARK_STOPPED_REFUSAL, is_error=True)
    return result


class PythonToolsetProvider(ToolsetProvider):
    """One python toolset: its registered tools and the runner their calls get.

    A call needs no workspace: it runs next to the worker (or the API) wherever it came from, a page included.
    """

    outside: ClassVar[bool] = True

    def __init__(
        self,
        *,
        toolset_id: str,
        config: PythonConfig,
        runner: LocalHardenedRunner,
        registry: Callable[[], Any] | None = None,
    ) -> None:
        self._toolset_id = toolset_id
        self._config = config
        self._runner = runner
        #: The ``ProviderRegistry`` the code's calls to primer go through, asked for late: it makes this provider.
        self._registry = registry
        self._registered: dict[str, RegisteredTool] = {}
        self.registration_error: RegistrationError | None = None

        try:
            for reg in register_module(
                config.source, toolset_id, config.default_timeout_seconds
            ):
                self._registered[reg.tool.id] = reg
        except RegistrationError as exc:
            # A toolset whose source no longer registers lists NOTHING rather
            # than exposing a partial, misleading tool set. The error is kept
            # so the API can show it instead of an empty toolset.
            self.registration_error = exc
            logger.warning(
                "python toolset %s failed to register: %s", toolset_id, exc
            )

    @property
    def isolation_level(self) -> str:
        return self._runner.isolation_level.value

    @property
    def confines_code(self) -> bool:
        return runners.confines_tools()

    def required_role(self, tool_name: str) -> str:
        """No floor of its own: whoever may use the toolset may run its tools."""
        del tool_name
        return "user"

    async def list_tools(self, *, principal: str | None = None) -> AsyncIterator[Tool]:
        for reg in self._registered.values():
            yield reg.tool

    async def call(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        principal: str | None = None,
        ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        reg = self._registered.get(tool_name)
        if reg is None:
            return ToolCallResult(
                output=f"no tool named {tool_name!r} in toolset {self._toolset_id!r}",
                is_error=True,
            )
        return await self._invoke(reg, phase=PHASE_CALL, arguments=arguments, ctx=ctx, person=person_for_tool(ctx))

    async def resume_tool(
        self,
        *,
        tool_id: str,
        payload: Any,
        resume_metadata: dict[str, Any],
    ) -> ToolCallResult:
        """Second half of a yielding tool, run only on the source version that parked.

        A park made on another version (the source was edited since) is refused: the call ends with an error naming both versions and the
        answer is not applied. The old code is not kept, so it cannot run either.
        """
        reg = self._registered.get(tool_id)
        if reg is None or reg.resume_fn_name is None:
            return ToolCallResult(
                output=f"{tool_id!r} has no resume hook in toolset "
                f"{self._toolset_id!r}",
                is_error=True,
            )
        parked_version = (resume_metadata or {}).get("source_version")
        if parked_version != self._config.source_version:
            # Running the current source against an answer to the old
            # question is worse than refusing: the operator answered a
            # prompt this code may no longer ask.
            return ToolCallResult(
                output=(
                    f"{tool_id!r} was edited while this call was parked "
                    f"(parked on v{parked_version}, now "
                    f"v{self._config.source_version}); the answer was not "
                    f"applied"
                ),
                is_error=True,
            )
        waited_for = resume_metadata.get("initiated_by")
        person = await self._still_may_use(PrincipalRef.model_validate(waited_for), tool_id) if waited_for else person_from_ref(None)
        if person is None:
            return ToolCallResult(
                output=f"{tool_id!r} did not go on: the person it runs for may not use it any more; the answer was not applied", is_error=True,
            )
        result = await self._invoke(
            reg,
            phase=PHASE_RESUME,
            arguments=None,
            ctx=_ctx_of_the_park(resume_metadata, person),
            person=person,
            payload=_jsonable(payload),
            meta=resume_metadata.get("tool_meta"),
            fn_name=reg.resume_fn_name,
        )
        return redact_result(result, [])      # no dispatcher stands before this door to do it

    async def _still_may_use(self, ref: PrincipalRef, tool_id: str) -> Person | None:
        """Who the rest of a tool that waited runs for, with the role they hold now. ``None`` when they are gone or may not
        use the tool any more: a wait has no upper bound."""
        from primer.trigger.owner import principal_is_gone  # lazy: the trigger package imports the toolsets
        from primer.trigger.reach import current_person

        if self._registry is None:
            return person_from_ref(ref)
        storage = self._registry().storage_provider
        if await principal_is_gone(ref, storage):
            return None
        person = await current_person(ref, storage)
        allowed = (await toolset_use(storage, person, [self._toolset_id]))[self._toolset_id]
        return person if allowed is None or tool_id in allowed else None

    async def _env(self, person: Person) -> dict[str, str]:
        """The variables of one call. A secret that one of them names is read as ``person``, whoever wrote the toolset.
        :class:`SecretNotAvailableError` names the first that ``person`` may not use."""
        secrets = self._registry().secret_provider if self._registry is not None else None
        env = {name: value.get_secret_value() for name, value in self._config.env.items()}
        if secrets is None:
            return env
        # A page names no secret, but these are the toolset's.
        person, used = replace(person, artifact_id=None), []
        for name, text in env.items():
            env[name], read = await resolve(text, identity=person, provider=secrets)
            used += read
        register_pairs(used)
        return env

    async def _invoke(
        self,
        reg: RegisteredTool,
        *,
        phase: str,
        arguments: dict[str, Any] | None,
        ctx: ToolContext | None,
        person: Person,
        payload: Any = None,
        meta: Any = None,
        fn_name: str | None = None,
    ) -> ToolCallResult:
        # Asked here too: the server that runs a tool may be another one than the server that took its source.
        if self._config.needs_confinement and not runners.confines_tools():
            return ToolCallResult(
                output=(
                    f"{reg.tool.id!r} did not run: somebody who is not an admin changed its code last, and this server cannot "
                    "confine the code of a tool. That takes macOS, or a Linux kernel with Landlock (5.13 or newer) and the libseccomp library."
                ),
                is_error=True,
            )
        try:
            env = await self._env(person)
        except SecretNotAvailableError as exc:
            return ToolCallResult(
                output=(
                    f"{reg.tool.id!r} did not run: its toolset uses the secret {exc.name}, which the person it runs for has no access "
                    "to, or which does not exist. Its owner or an admin can share it."
                ),
                is_error=True,
            )
        request = build_request(
            module=self._config.source,
            fn=fn_name or reg.fn_name,
            phase=phase,
            args=arguments,
            ctx=_ctx_to_json(ctx),
            payload=payload,
            meta=meta,
            env=env,
            cpu_seconds=int(reg.timeout_seconds) + 1,
            address_space_bytes=_DEFAULT_ADDRESS_SPACE_BYTES,
        )
        answer = None
        if self._registry is None or ctx is None:
            request["no_calls"] = "this call was made without a way to use primer"
        else:
            answer = partial(call_primer, self._registry(), ctx, scoped_tool_name(self._toolset_id, reg.tool.id))
        response = await self._runner.run(request, timeout_seconds=reg.timeout_seconds, answer=answer)

        if response.yield_request is not None:
            if phase == PHASE_RESUME or ctx is None or not ctx.can_wait:
                why = "a tool waits once, in its first function" if phase == PHASE_RESUME else "nothing here can wait for it; call it from a session"
                return ToolCallResult(output=f"{reg.tool.id!r} tried to wait: {why}", is_error=True)
            try:
                yielded = to_yielded(
                    response.yield_request,
                    tool_name=scoped_tool_name(self._toolset_id, reg.tool.id),
                    ctx=ctx,
                    source_version=self._config.source_version,
                )
            except YieldKindError as exc:
                return ToolCallResult(output=str(exc), is_error=True)
            # The resume hook is module-level and gets no provider, so the
            # attribution has to travel in the metadata, and so does the person.
            yielded.resume_metadata["toolset_id"] = self._toolset_id
            yielded.resume_metadata["tool_id"] = reg.tool.id
            yielded.resume_metadata["ctx"] = {
                **_ctx_to_json(ctx), "turn_no": ctx.turn_no, "agent_id": ctx.agent_id,
                "actor": ctx.actor.model_dump(mode="json") if ctx.actor is not None else None,
            }
            if ctx.initiated_by is not None:
                yielded.resume_metadata["initiated_by"] = ctx.initiated_by.model_dump(mode="json")
            params = yielded.resume_metadata["params"]
            if isinstance(params.get("question"), str):      # everybody who reads the workspace sees it
                yielded.resume_metadata["params"] = {**params, "question": mask_values(params["question"])}
            raise YieldToWorker(yielded, tool_call_id=ctx.tool_call_id)

        if not response.ok:
            err = response.error or {}
            return ToolCallResult(
                output=f"{err.get('type', 'Error')}: {err.get('message', '')}",
                is_error=True,
                extended={"traceback": err.get("traceback", "")},
            )

        value = response.value
        return ToolCallResult(
            output=value if isinstance(value, str) else json.dumps(value),
            is_error=False,
        )


def _jsonable(payload: Any) -> Any:
    """Reduce a resume payload to something the shim can receive.

    YieldTimeout / YieldCancelled are dataclasses, not dicts; the tool's
    resume function sees a plain object either way.
    """
    if payload is None or isinstance(payload, (dict, list, str, int, float, bool)):
        return payload
    out: dict[str, Any] = {"kind": type(payload).__name__}
    for attr in ("reason", "elapsed_seconds", "cancelled_at"):
        if hasattr(payload, attr):
            value = getattr(payload, attr)
            out[attr] = value.isoformat() if hasattr(value, "isoformat") else value
    return out


def _ctx_of_the_park(meta: dict[str, Any], person: Person) -> ToolContext | None:
    """The context the second function runs with: the first one's, and the run's person with the role they hold now.
    ``None`` for a wait that was stored before waits kept it."""
    kept, ref, parked_at = meta.get("ctx"), meta.get("initiated_by"), meta.get("parked_at_iso")
    if not kept:
        return None
    return ToolContext(
        tool_call_id=kept["tool_call_id"], session_id=kept["session_id"], workspace_id=kept["workspace_id"], chat_id=kept["chat_id"],
        parked_at=datetime.fromisoformat(parked_at) if parked_at else None,
        initiated_by=PrincipalRef.model_validate({**ref, "role": person.role}) if ref else None,
        turn_no=kept["turn_no"], agent_id=kept["agent_id"],
        actor=ActorRef.model_validate(kept["actor"]) if kept["actor"] else None,
    )


def _ctx_to_json(ctx: ToolContext | None) -> dict[str, Any]:
    """ToolContext crosses as data only.

    ``inform`` is a callable and ``graph_services`` a live bundle; neither can
    cross a process boundary, so python tools do not receive them.
    """
    if ctx is None:
        return {}
    return {
        "tool_call_id": ctx.tool_call_id,
        "session_id": ctx.session_id,
        "workspace_id": ctx.workspace_id,
        "chat_id": ctx.chat_id,
        "parked_at": ctx.parked_at.isoformat() if ctx.parked_at else None,
    }
