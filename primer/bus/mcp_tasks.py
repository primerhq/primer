"""Background bridge for MCP-task yields.

Spec: ``docs/superpowers/specs/2026-05-22-yielding-tools-design.md`` §8.4.

The :class:`McpTaskBridge` polls the scheduler for sessions parked on
``mcp_task:*`` event keys, then for each one polls the upstream MCP
server's task status. When a task reaches a terminal state
(``completed`` / ``failed`` / ``cancelled``), the bridge fetches the
result and publishes it on the event bus. The bus listener flips the
parked row → resumable; the worker pool claims and the resume hook
turns the published payload into a :class:`ToolCallResult`.

Why polling rather than push?

* MCP's push notifications (``notifications/tasks/status``) require a
  server-side subscription that not all MCP servers implement.
* Polling is uniform across stdio + HTTP transports without extra
  wiring per server.
* For task-style tools (long-running by definition) the polling
  overhead is negligible — default cadence is 5s.

Push support can be added later as a fast-path: when a server's
``status`` notification fires, publish immediately and let the next
poll skip the now-resumable row.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from primer.access.acting import acting_as
from primer.access.person import person_from_ref
from primer.access.tools import user_may_use_toolset
from primer.bus.scheduler_tasks import _BackgroundTask, _iter_parks
from primer.common.log import redact_credentials
from primer.int.coordinator import ROLE_MCP_BRIDGE
from primer.int.event_bus import EventBus
from primer.model.principal import PrincipalRef
from primer.toolset.mcp import McpToolsetProvider

if TYPE_CHECKING:
    from primer.scheduler.in_memory import InMemoryScheduler
    from primer.scheduler.postgres import PostgresScheduler


logger = logging.getLogger(__name__)


DEFAULT_POLL_SECONDS = 5.0
TERMINAL_TASK_STATUSES = {"completed", "failed", "cancelled"}


class McpTaskBridge(_BackgroundTask):
    """Periodically polls parked MCP-task sessions and publishes results.

    One instance per app suffices. The bridge is provider-registry-
    aware so it can dispatch each park to the right MCP provider:
    ``mcp_task:{toolset_id}:{task_id}`` carries the toolset id in the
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
        # A detached MCP task call stores a WAIT, not a park: poll its task
        # the same way (non-blocking waits, Task 3); the publish fires the
        # wait the way the listener's key hook fires a park's wake.
        descriptors = [
            *await _find_parked_mcp_task_keys(self._scheduler),
            *await _find_waiting_mcp_task_waits(self._sp),
        ]
        for park in descriptors:
            try:
                await self._handle_one_park(park)
            except Exception as exc:  # noqa: BLE001
                # Per-park failures don't block other parks — log and
                # continue. A flaky MCP server doesn't break the
                # rest of the system.
                logger.warning(
                    "mcp-task-bridge: poll failed for %s: %s",
                    park.get("event_key"), exc,
                )

    async def _handle_one_park(self, park: dict) -> None:
        toolset_id: str | None = park.get("toolset_id")
        task_id: str | None = park.get("task_id")
        event_key: str | None = park.get("event_key")
        if not (toolset_id and task_id and event_key):
            # Malformed metadata — skip and let the timeout sweeper
            # clean up eventually.
            return
        try:
            provider = await self._registry.get_toolset(toolset_id)
        except Exception:
            # Toolset row gone (renamed / deleted). The session will
            # time out via the sweeper.
            return
        if not isinstance(provider, McpToolsetProvider):
            # Toolset id collision — someone else's toolset, not ours.
            return
        # The upstream calls act for the parked run's person, so a browser-OAuth toolset sends that person's token and nobody else's; a park
        # that names nobody gets no browser token (access-control P5 Task 1). The wake below is the bridge's own write and stays system.
        person = person_from_ref(park.get("person"))
        # Review finding 4: a person disabled, or no longer able to use the toolset, since the call parked is not polled for with their token.
        if self._sp is not None and person.user_id is not None and not await user_may_use_toolset(self._sp, person.user_id, toolset_id):
            reason = (
                f"the person this run acts for may no longer use the MCP toolset {toolset_id} (disabled, or their access was removed), so task "
                f"{task_id} is no longer followed"
            )
            logger.info("mcp-task-bridge: %s ends as failed: %s", event_key, reason)
            await self._publish_wake(event_key, {"result": {"isError": True, "content": [{"type": "text", "text": reason}]}})
            return
        with acting_as(person):
            status_result = await provider.poll_task_status(task_id)
        status = (status_result.status or "").lower()
        if status not in TERMINAL_TASK_STATUSES:
            return  # still working, try again next tick

        if status == "cancelled":
            # Task was cancelled upstream — surface as a normal
            # completion with no payload so the agent sees a tool
            # result rather than a hang. The cancel-yielded-tool path
            # is the user-driven side; this branch is for server-side
            # cancels.
            await self._publish_wake(
                event_key,
                {"result": {"isError": False, "content": [
                    {"type": "text",
                     "text": f"task {task_id} was cancelled upstream"},
                ]}},
            )
            return

        if status == "failed":
            # The upstream's own words: whatever the remote server or the library under it printed. They are persisted in the session.wake event
            # (served by GET /v1/events) and read by the model, so credentials are masked where the payload is built (security ticket 01a1201c-8918).
            await self._publish_wake(
                event_key,
                {"result": {"isError": True, "content": [
                    {"type": "text",
                     "text": redact_credentials(
                         status_result.status_message or f"task {task_id} failed",
                     )},
                ]}},
            )
            return

        # status == "completed" — fetch the actual payload
        with acting_as(person):
            payload_dict = await provider.fetch_task_result(task_id)
        # Strip MCP-internal _meta the resume hook doesn't need; keep
        # everything else (isError, content, structuredContent, ...).
        result_for_bus = {
            k: v for k, v in payload_dict.items() if not k.startswith("_")
        }
        if result_for_bus.get("isError"):
            # A task that completed AS an error result carries error text like a failed one, in any of its parts (content, an embedded resource's text,
            # structuredContent): every string in it is masked. A task that completed with data is data and is published as it was.
            result_for_bus = _masked_strings(result_for_bus)
        await self._publish_wake(event_key, {"result": result_for_bus})


def _masked_strings(value: Any) -> Any:
    """``value`` (JSON-shaped: dicts, lists, strings, numbers) with ``redact_credentials`` applied to every string value in it, however deep.

    Keys, numbers and booleans are left alone; a string with no credential comes back as it was, so the shape and the other fields of the result are intact.
    """
    if isinstance(value, str):
        return redact_credentials(value)
    if isinstance(value, dict):
        return {k: _masked_strings(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_masked_strings(v) for v in value]
    return value


# ===========================================================================
# Scheduler-flavour park lookup
# ===========================================================================


async def _find_parked_mcp_task_keys(scheduler) -> list[dict]:
    """Return descriptors for sessions parked on ``mcp_task:*`` keys.

    Each descriptor carries the fields the bridge needs:
    ``event_key``, ``toolset_id``, ``task_id``. Resumable rows are
    skipped — they've already been published once; the worker pool
    is responsible for claiming them.
    """
    return [_extract_mcp_park(sess) async for sess in _iter_parks(scheduler, "mcp_task:")]


async def _find_waiting_mcp_task_waits(storage_provider) -> list[dict]:
    """Return descriptors for the WAITING waits on ``mcp_task:`` keys, in
    the shape :func:`_extract_mcp_park` returns for parks (``event_key``,
    ``toolset_id``, ``task_id``, ``person``). A provider without storage
    has no waits to find; the wait's person is its session row's, like a
    park's (a session that is gone names nobody and gets no browser
    token)."""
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


def _extract_mcp_park(sess) -> dict:
    blob = sess.parked_state or {}
    yielded = blob.get("yielded") or {}
    meta = yielded.get("resume_metadata") or {}
    return {
        "event_key": sess.parked_event_key,
        "toolset_id": meta.get("toolset_id"),
        "task_id": meta.get("task_id"),
        "person": _run_person(getattr(sess, "turn_person", None), getattr(sess, "initiated_by", None)),
    }


def _json_of(value: Any) -> Any:
    """A JSONB column as asyncpg answers it: a string unless a codec is registered."""
    if isinstance(value, str):
        import json as _json

        return _json.loads(value)
    return value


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
