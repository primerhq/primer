"""Inbound side of the channels subsystem."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from primer.channel.adapter import ResponseEnvelope
from primer.model.ask_choices import (
    ChoicesAnswerRefusedError,
    parse_choices_reply,
)
from primer.model.except_ import BadRequestError
from primer.session.gate_token import StaleGateError, count_gate_token


if TYPE_CHECKING:
    from primer.int.event_bus import EventBus
    from primer.int.storage_provider import StorageProvider


logger = logging.getLogger(__name__)

# env.kind -> the pending-entry tool_name(s) that answer it. A "tool_approval" reply resolves an approval gate (tool_name "_approval").
# A nameless entry is deliberately NOT an approval gate: the gate resolver (primer.session.pending_gates) never reads one, so a name
# match here would publish a reply that no approver check had judged.
_KIND_TOOL_NAMES: dict[str, frozenset[str]] = {
    "ask_user": frozenset({"ask_user"}),
    "tool_approval": frozenset({"_approval"}),
}


def _single_park_tool_call_id(blob: dict[str, Any], yielded: dict[str, Any]) -> str | None:
    """Where a single (non-graph) park's tool_call_id lives.

    Mirrors ``primer.api.routers.yields._tool_call_id_for``: the worker
    writes it at the top level of ``parked_state`` (M3+); older parks may
    have only had it inside ``yielded.resume_metadata``.
    """
    tcid = blob.get("tool_call_id")
    if tcid:
        return tcid
    metadata = yielded.get("resume_metadata") or {}
    return metadata.get("tool_call_id")


def _matching_event_keys(row: Any, env: ResponseEnvelope) -> list[str]:
    """Every pending entry on ``row`` that ``env`` could be answering, as event keys in no particular order.

    The key STORED on the row is the source of truth: a graph park's key is node-qualified and cannot be rebuilt. It
    looks at the single park (``parked_state['yielded']``), the gates of a round's jobs (``pending_task_gates``) and,
    for a graph, the checkpoint's ``pending_agent_yields`` and ``pending_dispatch``. Two fan-out siblings sharing a raw
    tool_call_id stay ambiguous from a channel reply alone; the caller logs that and takes the first.
    """
    from primer.session.pending_gates import PENDING_TASK_GATES

    wanted_names = _KIND_TOOL_NAMES.get(env.kind, frozenset())
    blob = getattr(row, "parked_state", None) or {}
    keys: list[str] = []

    yielded = blob.get("yielded") or {}
    if (
        yielded.get("tool_name") in wanted_names
        and _single_park_tool_call_id(blob, yielded) == env.tool_call_id
        and yielded.get("event_key")
    ):
        keys.append(yielded["event_key"])

    for entry in blob.get(PENDING_TASK_GATES) or []:
        if (
            entry.get("kind") in wanted_names
            and entry.get("tool_call_id") == env.tool_call_id
            and entry.get("event_key")
        ):
            keys.append(entry["event_key"])

    checkpoint = blob.get("graph_checkpoint") or {}
    for entry in checkpoint.get("pending_agent_yields") or []:
        if (
            entry.get("tool_name") in wanted_names
            and entry.get("tool_call_id") == env.tool_call_id
            and entry.get("event_key")
        ):
            keys.append(entry["event_key"])
    for entry in checkpoint.get("pending_dispatch") or []:
        if (
            entry.get("kind") in wanted_names
            and entry.get("tool_call_id") == env.tool_call_id
        ):
            # pending_dispatch entries don't carry their own event_key - the graph-native ToolCall node's park key is
            # always the unscoped tool_approval:<session_id>:<tool_call_id> shape (its tool_call_id is a uuid4 the node
            # mints for each dispatch, never provider-raw, so it was never collision-prone). Reconstruct exactly that
            # shape, not the generic fallback.
            keys.append(f"tool_approval:{env.session_id}:{env.tool_call_id}")
    return keys


class ChannelInbox:
    """Single fan-in point for every adapter's inbound responses."""

    def __init__(
        self,
        *,
        event_bus: "EventBus",
        storage_provider: "StorageProvider | None" = None,
    ) -> None:
        self._event_bus = event_bus
        # Without it (a lightweight test app) the event key is rebuilt instead of looked up.
        self._storage_provider = storage_provider

    async def handle_response(self, env: ResponseEnvelope) -> None:
        if env.kind not in ("ask_user", "tool_approval"):
            raise BadRequestError(
                f"unknown ResponseEnvelope kind {env.kind!r}"
            )
        # An approval reply is judged against ONE pending gate, resolved ONCE: the same entry supplies the approver
        # spec, the event_key and the data of the audit record, so two gates sharing a tool_call_id cannot be mixed.
        captured = (
            await self._resolve_approval_gate(env)
            if env.kind == "tool_approval" else None
        )
        asked = await self._fence_ask_user(env) if env.kind == "ask_user" else None
        if asked is not None and isinstance(env.response, str):
            # A choices question is answered with the {choices, other} object: the person's text
            # is read into that shape here, so every channel (and the thread-mapped reply path)
            # enforces the same rules the respond route enforces. A reply that is no answer
            # refuses with a notice and keeps the question open: nothing is published, nothing
            # is cleared (primer.model.ask_choices).
            meta = asked.get("resume_metadata") or {}
            if meta.get("choices"):
                answer, notice = parse_choices_reply(
                    env.response, meta["choices"],
                    multiple=bool(meta.get("multiple", False)),
                    allow_other=bool(meta.get("allow_other", True)),
                )
                if answer is None:
                    raise ChoicesAnswerRefusedError(notice or "Please answer with a number.")
                env.response = answer
        if asked is not None:
            # Counted after the choices parse (like the approval count after
            # the approver check): a refused reply is not a response.
            count_gate_token(kind="ask_user", session_id=env.session_id, token=env.gate_id)
        if captured is not None:
            self._enforce_approvers(env, captured["gate"])
            # Counted after the approver check, as the REST route does: a refused decision is not counted as one that named the right gate.
            count_gate_token(kind="approval", session_id=env.session_id, token=env.gate_id)
        event_key = (
            captured["gate"].get("event_key") if captured is not None else None
        ) or (asked.get("event_key") if asked is not None else None) or await self._resolve_event_key(env)
        # The wake names the gate it decides, whether or not the reply did, so a redelivery after a re-park under the
        # same key cannot decide a later gate.
        from primer.model.yield_ import gate_id_of, with_wake_gate

        resolved = captured["gate"] if captured is not None else asked
        payload: dict = with_wake_gate(
            {"response": env.response} if env.kind == "ask_user"
            else {"decision": env.decision, "reason": env.reason},
            gate_id_of((resolved or {}).get("resume_metadata")),
        )
        # The gate's data is captured BEFORE the publish: read after it, a successor gate re-parked under the same
        # tool_call_id could be described instead.
        logger.info(
            "channel inbox publishing %s for session=%s tool_call=%s "
            "event_key=%s",
            env.kind, env.session_id, env.tool_call_id, event_key,
        )
        # Publish FIRST, record AFTER: a record written before a publish that then raised would be permanently wrong,
        # since the gate times out and the true verdict loses to it. ``warn_on_decision_mismatch`` on the resume-time
        # write covers a publish the listener never acts on.
        #
        # With a storage provider the publish is DUAL: a durable ``session.wake`` event and the key publish. Without one
        # only the volatile publish is left.
        if self._storage_provider is not None:
            from primer.events.wake import emit_session_wake

            await emit_session_wake(
                self._storage_provider, self._event_bus, event_key, payload,
            )
        else:
            await self._event_bus.publish(event_key, payload)
        if captured is not None:
            await self._write_captured_record(
                env, captured, event_key=event_key,
            )

    async def _resolve_approval_gate(self, env: ResponseEnvelope) -> "dict | None":
        """The SPECIFIC pending approval gate ``env`` answers, read ONCE, before anything is published.

        Returns ``{"gate", "agent_id", "parked_at"}``, or ``None`` when there is no gate to judge. A lookup that FAILS
        raises, and so does a row whose checkpoint names a gate for the call id that no pending entry with a spec
        resolves: neither can be shown to be unrestricted, so nothing is published.

        A reply naming a gate that is no longer pending raises :class:`StaleGateError`; one naming none takes the first
        match and is counted.
        """
        if self._storage_provider is None:
            return None
        from primer.model.workspace_session import WorkspaceSession
        from primer.session.pending_gates import resolve_pending_gate

        row = await self._storage_provider.get_storage(WorkspaceSession).get(env.session_id)
        if row is None:
            return None
        blob = getattr(row, "parked_state", None) or {}
        gate = resolve_pending_gate(blob, tool_call_id=env.tool_call_id, kind="_approval", gate_id=env.gate_id)
        if gate is None and env.gate_id is not None and resolve_pending_gate(
            blob, tool_call_id=env.tool_call_id, kind="_approval",
        ) is not None:
            # The button is from an earlier round of this call id: nothing is decided.
            count_gate_token(kind="approval", session_id=env.session_id, token=env.gate_id, stale=True)
            logger.warning(
                "channel inbox: refused a stale %s reply for session=%s tool_call=%s: the gate it named has been replaced",
                env.decision, env.session_id, env.tool_call_id,
            )
            raise StaleGateError("approval")
        if gate is None:
            if _matching_event_keys(row, env) or self._is_nameless_park_at_reconstructed_key(row, env):
                from primer.session.approvers import ApproverRefusedError

                logger.warning(
                    "channel inbox: refused a %s reply for session=%s tool_call=%s: the park names the gate but no pending "
                    "entry carries its approver spec", env.decision, env.session_id, env.tool_call_id,
                )
                raise ApproverRefusedError(
                    "this approval gate's approver spec cannot be read; decide it in the console as an approver or an admin"
                )
            return None
        return {
            "gate": gate,
            "agent_id": getattr(row.binding, "agent_id", None),
            "workspace_id": row.workspace_id,
            "parked_at": gate.get("parked_at") or getattr(row, "parked_at", None),
        }

    async def _fence_ask_user(self, env: ResponseEnvelope) -> "dict | None":
        """Refuse an ask_user reply that names a prompt which is no longer pending, before anything is published; return
        the gate it answers, or ``None`` when there is nothing to resolve.

        Only a reply with a token is judged. One without answers whatever is pending, and :meth:`handle_response` counts
        it ``absent`` once it is admitted. The reply is published to the returned entry's own ``event_key``: fan-out
        siblings that share a raw tool_call_id wait on different keys.
        """
        if self._storage_provider is None:
            return None
        from primer.model.workspace_session import WorkspaceSession
        from primer.session.pending_gates import resolve_pending_gate

        row = await self._storage_provider.get_storage(WorkspaceSession).get(env.session_id)
        if row is None:
            return None
        blob = getattr(row, "parked_state", None) or {}
        if env.gate_id is None:
            return resolve_pending_gate(blob, tool_call_id=env.tool_call_id, kind="ask_user")
        gate = resolve_pending_gate(blob, tool_call_id=env.tool_call_id, kind="ask_user", gate_id=env.gate_id)
        if gate is not None:
            return gate
        if resolve_pending_gate(blob, tool_call_id=env.tool_call_id, kind="ask_user") is not None:
            count_gate_token(kind="ask_user", session_id=env.session_id, token=env.gate_id, stale=True)
            logger.warning(
                "channel inbox: refused a stale ask_user reply for session=%s tool_call=%s: the prompt it named has been replaced",
                env.session_id, env.tool_call_id,
            )
            raise StaleGateError("ask_user")
        return None

    @staticmethod
    def _is_nameless_park_at_reconstructed_key(row: Any, env: ResponseEnvelope) -> bool:
        """True for a park with no ``tool_name`` whose own event key is the one the fallback publishes to.

        A nameless park is not matched by name (the gate resolver never reads one), but the fallback key is
        ``<kind>:<session_id>:<tool_call_id>``: when the park's key IS that, publishing to it wakes the park with no check of a spec
        nobody read. Such a reply is refused.
        """
        yielded = (getattr(row, "parked_state", None) or {}).get("yielded") or {}
        return (
            not yielded.get("tool_name")
            and yielded.get("event_key") == f"{env.kind}:{env.session_id}:{env.tool_call_id}"
        )

    def _enforce_approvers(self, env: ResponseEnvelope, gate: dict) -> None:
        """Refuse a reply that the gate's stamped approver spec does not admit, BEFORE anything is published.

        The envelope carries only a messaging-platform user id, which maps to no primer account, so the decider is
        UNIDENTIFIED and :func:`primer.session.approvers.may_decide` admits it only on a gate with no restriction; a
        restricted gate is decided in the console. The spec is read from the SPECIFIC gate the reply names, as the REST
        respond route does.
        """
        from primer.session.approvers import ensure_may_decide

        try:
            ensure_may_decide(gate.get("resume_metadata") or {}, username=None, role=None)
        except Exception:
            logger.warning(
                "channel inbox: refused a %s reply for session=%s tool_call=%s: the gate is routed to specific approvers and a "
                "messaging-platform user is not one primer can identify (platform metadata: %s)",
                env.decision, env.session_id, env.tool_call_id, env.platform_metadata,
            )
            raise

    async def _write_captured_record(
        self, env: ResponseEnvelope, captured: dict, *, event_key: str,
    ) -> None:
        """Persist the ToolApprovalRecord of a channel-answered gate, from data captured BEFORE the publish
        (:meth:`_resolve_approval_gate`).

        Called AFTER the publish, and advisory only: any problem is logged and swallowed. The resume-time write can
        still add a missed record, but nothing recovers a missed wake. The REST route differs: it stamps parked_status
        durably first.
        """
        try:
            from primer.agent.approval_record import (
                record_from_parked_blob,
                write_approval_record,
            )
            from primer.model.tool_approval import ToolApprovalRecord
            from primer.worker.yield_runtime import classify_approval_payload

            gate = captured["gate"]
            decision, reason, _kind = classify_approval_payload(
                {"decision": env.decision, "reason": env.reason},
            )
            record = record_from_parked_blob(
                blob={
                    "tool_call_id": env.tool_call_id,
                    "yielded": {"resume_metadata": gate.get("resume_metadata") or {}},
                },
                decision=decision,
                reason=reason,
                agent_id=captured["agent_id"],
                session_id=env.session_id,
                workspace_id=captured["workspace_id"],
                requested_at=captured["parked_at"],
                gate_event_key=gate.get("event_key") or event_key,
            )
            await write_approval_record(
                self._storage_provider.get_storage(ToolApprovalRecord), record,
            )
        except Exception:  # noqa: BLE001 -- advisory; must never block the wake publish
            logger.exception(
                "channel inbox: best-effort approval record write failed "
                "for session=%s tool_call=%s", env.session_id, env.tool_call_id,
            )

    async def _resolve_event_key(self, env: ResponseEnvelope) -> str:
        """The event_key to publish for ``env``.

        Looks up the key STORED on the session (:func:`_matching_event_keys`), because a graph park's is node-qualified.
        Falls back to ``f"{kind}:{session_id}:{tool_call_id}"`` when there is no storage provider, the lookup fails, the
        session row is gone or no pending entry matches.
        """
        fallback = f"{env.kind}:{env.session_id}:{env.tool_call_id}"
        if self._storage_provider is None:
            return fallback
        try:
            from primer.model.workspace_session import WorkspaceSession

            row = await self._storage_provider.get_storage(
                WorkspaceSession,
            ).get(env.session_id)
        except Exception:  # noqa: BLE001 -- advisory; never block delivery
            logger.exception(
                "channel inbox: session lookup failed for %s; falling "
                "back to a reconstructed event_key", env.session_id,
            )
            return fallback
        if row is None:
            return fallback
        matches = _matching_event_keys(row, env)
        if not matches:
            return fallback
        if len(matches) > 1:
            logger.warning(
                "channel inbox: %d pending entries match "
                "tool_call_id=%r kind=%r on session %s; resolving the "
                "first",
                len(matches), env.tool_call_id, env.kind, env.session_id,
            )
        return matches[0]


__all__ = ["ChannelInbox"]
