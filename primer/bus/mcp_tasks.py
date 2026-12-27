"""Background bridge for MCP-task yields.

:class:`McpTaskBridge` polls the scheduler for sessions parked on ``mcp_task:*`` keys, then each upstream MCP server's
task status; on a terminal state (``completed`` / ``failed`` / ``cancelled``) it fetches the result and publishes it on
the event bus, and the listener flips the row to resumable. Polling rather than push: MCP's
``notifications/tasks/status`` needs a server-side subscription not all servers implement, polling is uniform across
stdio and HTTP transports, and the overhead is negligible for long-running tasks (default cadence 5s).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from primer.access.acting import acting_as
from primer.access.person import person_from_ref
from primer.access.tools import user_may_use_toolset
from primer.bus.scheduler_tasks import _BackgroundTask, _iter_waits
from primer.common.log import redact_credentials
from primer.int.coordinator import ROLE_MCP_BRIDGE
from primer.int.event_bus import EventBus
from primer.model.except_ import NotFoundError
from primer.model.principal import PrincipalRef
from primer.toolset.mcp import McpTaskGone, McpToolsetProvider

if TYPE_CHECKING:
    from primer.scheduler.in_memory import InMemoryScheduler
    from primer.scheduler.postgres import PostgresScheduler


logger = logging.getLogger(__name__)


DEFAULT_POLL_SECONDS = 5.0
TERMINAL_TASK_STATUSES = {"completed", "failed", "cancelled"}


class McpTaskBridge(_BackgroundTask):
    """Periodically polls parked MCP-task sessions and publishes results; one instance per app suffices.

    Dispatches each park to the right MCP provider: ``mcp_task:{toolset_id}:{task_id}`` carries the toolset id in the
    middle segment.
    """

    role = ROLE_MCP_BRIDGE

    def __init__(
        self,
        *,
        bus: EventBus,
        scheduler,
        provider_registry,
        poll_seconds: float = DEFAULT_POLL_SECONDS,
        storage_provider=None,
    ) -> None:
        super().__init__(name="yield-mcp-task-bridge")
        self._bus = bus
        self._scheduler = scheduler
        self._sp = storage_provider
        self._registry = provider_registry
        self._poll = poll_seconds
        # The last failure logged per wait: a task has no time limit, so a server that stays down is logged once per change.
        self._logged: dict[str, str] = {}

    async def _run(self) -> None:
        while not self._stopping:
            try:
                await self._tick()
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "mcp-task-bridge: tick failed: %s", exc,
                )
            try:
                await asyncio.sleep(self._poll)
            except asyncio.CancelledError:
                break

    async def _publish_wake(self, event_key: str, payload: dict) -> None:
        """Dual delivery when wired: durable session.wake + legacy key."""
        if self._sp is not None:
            from primer.events.wake import emit_session_wake

            await emit_session_wake(self._sp, self._bus, event_key, payload)
        else:
            await self._bus.publish(event_key, payload)

    async def _tick(self) -> None:
        """One iteration: find parked mcp_task sessions, poll, publish."""
        # A detached MCP task call stores a WAIT, not a park: poll its task the same way; the publish fires the wait.
        descriptors = [
            *await _find_parked_mcp_task_keys(self._scheduler),
            *await _find_waiting_mcp_task_waits(self._sp),
        ]
        keys = {d.get("event_key") for d in descriptors}
        self._logged = {key: text for key, text in self._logged.items() if key in keys}
        for park in descriptors:
            key = park.get("event_key")
            try:
                await self._handle_one_park(park)
            except Exception as exc:  # noqa: BLE001
                # Per-park failures don't block other parks — log and
                # continue. A flaky MCP server doesn't break the
                # rest of the system.
                text = f"{type(exc).__name__}: {exc}"
                if self._logged.get(key) != text:
                    logger.warning("mcp-task-bridge: poll failed for %s, trying again: %s", key, text)
                    self._logged[key] = text
            else:
                self._logged.pop(key, None)

    async def _handle_one_park(self, park: dict) -> None:
        toolset_id: str | None = park.get("toolset_id")
        task_id: str | None = park.get("task_id")
        event_key: str | None = park.get("event_key")
        if not (toolset_id and task_id and event_key):
            return  # damaged metadata: nothing to poll
        # A wait for a task has no time limit, so one that can no longer be followed is ended here.
        try:
            provider = await self._registry.get_toolset(toolset_id)
        except NotFoundError:
            await self._publish_wake(event_key, _task_error(f"the MCP toolset {toolset_id} no longer exists, so task {task_id} is not followed"))
            return
        except Exception:
            return  # a passing failure: the next tick tries again
        if not isinstance(provider, McpToolsetProvider):
            await self._publish_wake(event_key, _task_error(f"toolset {toolset_id} is no longer an MCP toolset, so task {task_id} is not followed"))
            return
        # Upstream calls act for the parked run's person, so a browser-OAuth toolset sends that person's token and
        # nobody else's; a park that names nobody gets no browser token. The wake below is the bridge's own write and
        # stays system.
        person = person_from_ref(park.get("person"))
        # A person disabled, or without access to the toolset, since the call parked is not polled for with their token.
        if self._sp is not None and person.user_id is not None and not await user_may_use_toolset(self._sp, person.user_id, toolset_id):
            reason = (
                f"the person this run acts for may no longer use the MCP toolset {toolset_id} (disabled, or their access was removed), so task "
                f"{task_id} is no longer followed"
            )
            logger.info("mcp-task-bridge: %s ends as failed: %s", event_key, reason)
            await self._publish_wake(event_key, _task_error(reason))
            return
        try:
            with acting_as(person):
                status_result = await provider.poll_task_status(task_id)
        except McpTaskGone as exc:
            await self._publish_wake(event_key, _task_gone(task_id, exc))
            return
        status = (status_result.status or "").lower()
        if status not in TERMINAL_TASK_STATUSES:
            return  # still working, try again next tick

        if status == "cancelled":
            # A server-side cancel (the user-driven side is the cancel-yielded-tool path): surface as a normal
            # completion with no payload so the agent sees a tool result rather than a hang.
            await self._publish_wake(
                event_key,
                {"result": {"isError": False, "content": [
                    {"type": "text",
                     "text": f"task {task_id} was cancelled upstream"},
                ]}},
            )
            return

        if status == "failed":
            # The upstream's own words, persisted in the session.wake event (served by GET /v1/events) and read by the
            # model, so credentials are masked where the payload is built.
            await self._publish_wake(event_key, _task_error(redact_credentials(status_result.status_message or f"task {task_id} failed")))
            return

        # status == "completed" — fetch the actual payload
        try:
            with acting_as(person):
                payload_dict = await provider.fetch_task_result(task_id)
        except McpTaskGone as exc:
            await self._publish_wake(event_key, _task_gone(task_id, exc))
            return
        # Strip MCP-internal _meta the resume hook doesn't need; keep
        # everything else (isError, content, structuredContent, ...).
        result_for_bus = {
            k: v for k, v in payload_dict.items() if not k.startswith("_")
        }
        if result_for_bus.get("isError"):
            # A task that completed AS an error carries error text like a failed one, in any of its parts: every string
            # in it is masked. A task that completed with data is data and is published as it was.
            result_for_bus = _masked_strings(result_for_bus)
        await self._publish_wake(event_key, {"result": result_for_bus})


def _task_error(text: str) -> dict:
    """The wake payload of a task that ended as an error."""
    return {"result": {"isError": True, "content": [{"type": "text", "text": text}]}}


def _task_gone(task_id: str, exc: McpTaskGone) -> dict:
    """The server's own words are persisted and read by the model, so credentials are masked."""
    return _task_error(f"the MCP server no longer knows task {task_id}, so it is not followed: {redact_credentials(exc.message)}")


def _masked_strings(value: Any) -> Any:
    """``value`` (JSON-shaped) with ``redact_credentials`` applied to every string value in it, however deep.

    Keys, numbers and booleans are left alone, so the shape and the other fields of the result are intact.
    """
    if isinstance(value, str):
        return redact_credentials(value)
    if isinstance(value, dict):
        return {k: _masked_strings(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_masked_strings(v) for v in value]
    return value




async def _find_parked_mcp_task_keys(scheduler) -> list[dict]:
    """Return descriptors (``event_key``, ``toolset_id``, ``task_id``) for each open ``mcp_task:*`` wait of a
    parked session, its park's own or one of its tool jobs'.

    A resumable park of its own is skipped: it was already published once; the worker pool claims it.
    """
    return [_extract_mcp_park(*wait) async for wait in _iter_waits(scheduler, "mcp_task:")]


async def _find_waiting_mcp_task_waits(storage_provider) -> list[dict]:
    """Return descriptors for the WAITING waits on ``mcp_task:`` keys, in the shape :func:`_extract_mcp_park` returns
    for parks.

    A provider without storage has no waits to find; the wait's person is its session row's (a session that is gone
    names nobody).
    """
    if storage_provider is None:
        return []
    from primer.model.workspace_session import WorkspaceSession
    from primer.session.waits import find_waits

    out: list[dict] = []
    for wait in await find_waits(storage_provider, key_prefix="mcp_task:"):
        meta = wait.resume_metadata or {}
        sess = await storage_provider.get_storage(WorkspaceSession).get(wait.session_id)
        out.append({
            "event_key": wait.event_keys[0],
            "toolset_id": meta.get("toolset_id"),
            "task_id": meta.get("task_id"),
            "person": (
                _run_person(
                    getattr(sess, "turn_person", None),
                    getattr(sess, "initiated_by", None),
                ) if sess is not None else None
            ),
        })
    return out


def _extract_mcp_park(sess, event_key: str, meta: dict) -> dict:
    """The MCP task descriptor of one open wait of ``sess``."""
    return {
        "event_key": event_key,
        "toolset_id": meta.get("toolset_id"),
        "task_id": meta.get("task_id"),
        "person": _run_person(getattr(sess, "turn_person", None), getattr(sess, "initiated_by", None)),
    }


def _run_person(turn_person: Any, initiated_by: Any) -> PrincipalRef | None:
    """The parked run's person, as a turn of the session runs: its ``turn_person``, else its ``initiated_by``; ``None`` when it names nobody."""
    for ref in (turn_person, initiated_by):
        if isinstance(ref, PrincipalRef):
            return ref
        if isinstance(ref, dict):
            return PrincipalRef.model_validate(ref)
    return None


__all__ = [
    "DEFAULT_POLL_SECONDS",
    "McpTaskBridge",
    "TERMINAL_TASK_STATUSES",
]
