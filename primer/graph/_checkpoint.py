"""Checkpoint serialisation mixin for the graph executor.

`_CheckpointMixin` owns the park/resume snapshot surface that
:class:`primer.graph.base._BaseGraphExecutor` mixes in:
``_build_pending_park_yield`` (build the outer approval yield for the
current pending set), ``snapshot_state`` (serialise mid-flight executor
state to a JSON-able dict), and ``restore_state`` (the inverse).

It is a mixin, not a standalone class: the methods read and write the
executor's mid-flight attributes (``_context``, ``_ready_set``,
``_node_states``, ``_fanout_instances``, ``_fanout_target_expected_count``,
``_instance_to_spec``, ``_fanout_drain_state``, ``_max_iter_routed``, ``_pending_toolcalls``,
``_pending_agent_yields``, ``_admitted``, ``_graph``), all of which are
initialised by ``_BaseGraphExecutor.__init__``. Keeping them here keeps
base.py focused on the superstep control flow.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from primer.graph._node_refs import (
    _FanoutDrainState,
    _FanoutInstance,
    _PendingAgentYield,
    _PendingToolCall,
    _PendingToolWait,
)
from primer.model.chat import ToolResultPart
from primer.model.graph import (
    FanOutSpec,
    GraphContext,
    NodeOutput,
    NodeRuntimeState,
)
from primer.model.yield_ import GATE_ID_KEY, ToolWaitPark, Yielded, YieldToWorker, gate_id_of, parse_wait_deadline, wait_deadline


# The keys of a gate's own metadata that its projection carries besides the call itself and the card's allowlist: why it gated, who may decide it and how an inner ``call_tool`` call is dispatched.
# The Inbox row reads only the top-level projection and the channel prompt only ``pending_dispatch``, so a key left out here reads as "no such thing" (``approvers`` absent: anyone may decide).
_PROJECTED_GATE_KEYS = ("policy_id", "approval_type", "gate_reason", "approvers", "via_call_tool")


def _project_gated_call(p: "_PendingToolCall", node_tool_id: str | None) -> dict[str, Any]:
    """The ``resume_metadata`` a pending ToolCall node's park is SHOWN with: the call the gate gates, with its own stamps (security review of #724, B2).

    The gate's ``original_call`` is the call approving it RUNS: the node's own call for the node's own gate, the INNER call for a gate raised inside the node's dispatch (a tool that runs a gated tool,
    ``call_tool`` gating the tool it was asked to run). The projection used to be rebuilt from the node alone, so the card said 'Approve _y__outer(...)?' for the run of ``_y__inner(...)``. A pending
    call that carries no ``original_call`` (a park from before it was recorded) falls back to the node's tool and arguments, as before; ``None`` for the tool when even the node is unknown.
    """
    meta = p.resume_metadata or {}
    projected: dict[str, Any] = {}
    original = meta.get("original_call")
    if isinstance(original, dict) and original.get("name"):
        projected["original_call"] = {"id": p.tool_call_id, "name": original["name"], "arguments": dict(original.get("arguments") or {})}
    elif node_tool_id is not None:
        projected["original_call"] = {"id": p.tool_call_id, "name": node_tool_id, "arguments": dict(p.arguments)}
    # The Inbox card's allowlist the gate stamped (design 01a11cd3-66b0): passed on, or the card of a graph approval would fall back to the default rule.
    if "preview" in meta:
        projected["preview"] = meta["preview"]
    for key in _PROJECTED_GATE_KEYS:
        if key in meta:
            projected[key] = meta[key]
    gate_id = gate_id_of(meta)
    if gate_id is not None:
        projected[GATE_ID_KEY] = gate_id
    return projected


def _list_or_empty(value: Any) -> list[Any]:
    """A copy of a stored list field of a pending entry; empty when absent or not a list (ticket 01a15327)."""
    return list(value) if isinstance(value, list) else []


def _dict_or_empty(value: Any) -> dict[str, Any]:
    """A copy of a stored mapping field of a pending entry; empty when absent or not a dict (ticket 01a15327)."""
    return dict(value) if isinstance(value, dict) else {}


def _pending_agent_yield_record(p: _PendingAgentYield) -> dict[str, Any]:
    """The canonical checkpoint record for one pending agent-node yield."""
    return {
        "node_id": p.node_id,
        "tool_call_id": p.tool_call_id,
        "event_key": p.event_key,
        "tool_name": p.tool_name,
        "resume_metadata": dict(p.resume_metadata),
        "llm_messages": list(p.llm_messages),
        "iteration": p.iteration,
        "frames": list(p.frames),
        "leaf": dict(p.leaf) if p.leaf is not None else None,
        "scoped_tool_call_id": p.scoped_tool_call_id,
        "completed_results": list(p.completed_results),
        "remaining_calls": list(p.remaining_calls),
        "remaining_scoped_call_ids": dict(p.remaining_scoped_call_ids),
        "deadline": p.deadline,
        "context_edits": list(p.context_edits),
    }


def _pending_agent_yield_matches_record(
    pending: _PendingAgentYield, record: dict[str, Any]
) -> bool:
    """Whether ``pending`` is the exact serialized entry ``record`` names.

    Only keys present in the stored record are compared so a checkpoint from
    before a newer optional field existed still selects its original entry.
    Required identity fields such as ``node_id`` are always present.
    """
    current = _pending_agent_yield_record(pending)
    return all(current.get(key) == value for key, value in record.items())


class _CheckpointMixin:
    """Snapshot / restore / park-yield methods for `_BaseGraphExecutor`."""

    def _order_pending(self) -> None:
        """Put the pending human gates in the node ids' order, whatever order the sibling node tasks reached their park in.

        The entries are appended as each node's task parks, and tasks of one superstep that do any real I/O finish in a different order from run to
        run. The primary gate (the entry the parked row is keyed on and the Inbox shows), ``event_keys`` and the checkpoint all read the list, so the
        order must be a function of the graph, not of the scheduler: the same gate is the primary every time, and a replay is reproducible.
        """
        self._pending_toolcalls.sort(key=lambda p: (str(p.node_id), str(p.tool_call_id or "")))
        self._pending_agent_yields.sort(key=lambda p: (str(p.node_id), str(p.tool_call_id or "")))

    def _build_pending_park_yield(self) -> "YieldToWorker":
        """Build the outer approval ``YieldToWorker`` for the current
        pending human-interaction set (tool_call approvals + agent-node
        yields). Stamps ``event_keys`` (the full set) + the snapshot so
        the worker parks on all of them; used both when a superstep first
        yields and when re-parking on the remaining keys after one reply.
        """
        self._order_pending()
        all_keys = (
            [p.parked_event_key for p in self._pending_toolcalls]
            + [p.event_key for p in self._pending_agent_yields]
        )
        if self._pending_toolcalls:
            first = self._pending_toolcalls[0]
            primary_event_key = first.parked_event_key
            primary_tcid = first.tool_call_id
            # _resolve_node_def (mixed in from _NodeDispatchMixin) resolves
            # a fan-out instance id (e.g. "worker[2]") to its TARGET node's
            # definition via _fanout_instances -- a bare `n.id == node_id`
            # scan over the graph definition never matches an instance id,
            # which silently dropped tool_id (and therefore the whole
            # original_call block) for every fan-out TOOL_CALL approval
            # (01a05935 item 2). KeyError -> None mirrors this file's other
            # "topology drifted between checkpoint and resume" fallbacks.
            try:
                node_def = self._resolve_node_def(first.node_id)
            except KeyError:
                node_def = None
            # What the Inbox row (which reads only this top-level yield) shows: the call the primary gate gates (the inner call for a gate raised inside the node's dispatch) with its stamps and its id.
            # The card's allowlist (design 01a11cd3-66b0) is one of them: passed on, or the card of a graph approval would fall back to the default rule.
            resume_meta: dict[str, Any] = _project_gated_call(first, getattr(node_def, "tool_id", None))
        else:
            first_ay = self._pending_agent_yields[0]
            primary_event_key = first_ay.event_key
            primary_tcid = first_ay.tool_call_id
            resume_meta = dict(first_ay.resume_metadata)
        yld = YieldToWorker(
            Yielded(
                tool_name="_approval",
                event_key=primary_event_key,
                resume_metadata=resume_meta,
                event_keys=all_keys,
                timeout=self._seconds_to_earliest_deadline(),
            ),
            tool_call_id=primary_tcid,
        )
        yld.graph_checkpoint = self.snapshot_state()  # type: ignore[attr-defined]
        return yld

    def _seconds_to_earliest_deadline(self) -> float:
        """How long the park on the pending human-interaction set lasts: until the earliest entry's own deadline (GR-4).

        Each entry carries the deadline its node's wait stamped as it parked, so a re-park on the remaining entries keeps their clocks. An
        entry without one (restored from a checkpoint written before entries carried it, or unreadable) is given the cap from now, stored on
        the entry so the snapshot carries it: such a park lasts the 3600 s it always did.
        """
        now = datetime.now(timezone.utc)
        cap = wait_deadline(None, now)
        self._pending_toolcalls = [p if parse_wait_deadline(p.deadline) else replace(p, deadline=cap) for p in self._pending_toolcalls]
        self._pending_agent_yields = [p if parse_wait_deadline(p.deadline) else replace(p, deadline=cap) for p in self._pending_agent_yields]
        earliest = min(parse_wait_deadline(p.deadline) for p in [*self._pending_toolcalls, *self._pending_agent_yields])
        return max(0.0, (earliest - now).total_seconds())

    def _build_pending_tool_wait_park(self) -> "ToolWaitPark":
        """Build the flattened ``ToolWaitPark`` for the current pending
        set (01a0518b boundary d) - used ONLY when ``_pending_tool_waits``
        is non-empty and BOTH ``_pending_toolcalls``/``_pending_agent_
        yields`` are empty. A co-pending human gate always takes the
        classic ``_build_pending_park_yield`` path instead (see
        ``_run_superstep_loop``'s own park-choice) - that path's
        ``snapshot_state()`` call already carries this SAME
        ``pending_tool_waits`` list along for the mixed case, so nothing
        here needs to special-case it.

        Flattened across every pending node - no structural change to
        ``ToolWaitPark.outstanding_task_ids``/``notifying_results``
        needed: each scoped id already self-describes its own node via
        the ``node_id:tool:turn_no:seq`` format, so per-node grouping
        isn't lost by combining them into one batch. ``llm_messages``
        stays empty here (unlike the agent-only surface's own use of
        this field) - a graph resume rebuilds each node's own
        continuation from ITS OWN entry's ``llm_messages`` inside
        ``graph_checkpoint['pending_tool_waits']``, not from a single
        flat session-level list.
        """
        outstanding: list[str] = []
        notifying: list[tuple[str, ToolResultPart]] = []
        call_ids: dict[str, str] = {}
        after: dict[str, list[str]] = {}
        repeatable: set[str] = set()
        for p in self._pending_tool_waits:
            outstanding.extend(p.outstanding_task_ids)
            call_ids.update(p.call_ids)
            after.update(p.after)
            repeatable.update(p.repeatable)
            for scoped_id, result_dict in p.notifying_results:
                notifying.append(
                    (scoped_id, ToolResultPart.model_validate(result_dict))
                )
        park = ToolWaitPark(
            outstanding_task_ids=outstanding,
            event_key=f"tool_wait:{outstanding[0]}",
            notifying_results=notifying,
            call_ids=call_ids,
            after=after,
            repeatable=repeatable,
        )
        park.graph_checkpoint = self.snapshot_state()  # type: ignore[attr-defined]
        return park

    def _build_pending_park_exception(self) -> "YieldToWorker | ToolWaitPark":
        """Choose which outer exception to raise for the current pending
        mix (01a0518b boundary d, mixed-superstep ruling): a co-pending
        human gate (tool-call approval OR agent-node yield) always wins -
        the classic ``YieldToWorker`` path, whose own ``snapshot_state()``
        call already carries ``pending_tool_waits`` along, so the mixed
        case is never lost - just deferred to the resume drain-tail's own
        handling once the gate resolves (see ``resume_from_checkpoint``).
        Only when NEITHER kind of human gate is pending does a
        tool_wait-only batch raise ``ToolWaitPark`` directly. Both
        callers of this method already guard on "at least one of the
        three pending lists is non-empty" before calling it.
        """
        if self._pending_toolcalls or self._pending_agent_yields:
            return self._build_pending_park_yield()
        return self._build_pending_tool_wait_park()

    # ---- Checkpoint payload (Phase 6 / Spec B §2.3 step 3) --------------

    def snapshot_state(self) -> dict[str, Any]:
        """Serialise the executor's mid-flight state into a JSON-compatible dict.

        Used by :meth:`invoke` when a ToolCall node yields for approval —
        the worker persists this payload onto the session's parked state,
        and a fresh executor calls :meth:`restore_state` on the resume
        path to reconstruct the world before draining the pending
        ToolCalls.

        Fields:

        * ``context`` — :class:`GraphContext` via ``model_dump(mode="json")``.
        * ``ready_set`` — the sorted list of node ids the outer loop was
          about to run when the yield fired (so resume can re-enter the
          superstep loop at the same point).
        * ``node_states`` — per-node :class:`NodeRuntimeState`, json-dumped.
        * ``fanout_instances`` — synthesized_id → instance dict.
        * ``fanout_target_expected_count`` — target_id → expected count.
        * ``instance_to_spec`` — synthesized_id →
          ``{"fanout_node_id": ..., "spec": <FanOutSpec.model_dump>}``.
        * ``fanout_drain_state`` — drain_key → drain_state dict.
        * ``pending_toolcalls`` — list of pending ToolCall dicts.
        * ``max_iter_routed`` - the ``on_max_iterations`` reroute already fired.
        * ``pending_ended_reason`` / ``pending_ended_detail`` (01a0812c) —
          a sticky, un-suppressed node failure discovered before a park,
          so the eventual terminal outcome doesn't silently downgrade to
          "completed" once the park resolves. ``None`` when no failure
          has been discovered yet.
        * ``run_id`` (X3.8): the executor's run identity at the park, so
          the park-resume rebuild binds the ORIGINAL child's identity: the
          resumed run's state saves stay keyed to the run that parked, and
          a later ``invoke()`` of the same child recognises them as its
          own run instead of starting fresh.
        """
        self._order_pending()
        ctx_payload: dict[str, Any] | None = None
        if self._context is not None:
            ctx_payload = self._context.model_dump(mode="json")
        return {
            "context": ctx_payload,
            "ready_set": sorted(self._ready_set),
            "run_id": self._run_id,
            "pending_ended_reason": self._pending_ended_reason,
            "pending_ended_detail": self._pending_ended_detail,
            # The one-shot on_max_iterations reroute already happened: without it a landing node that parks re-trips the cap on resume (AG-H3).
            "max_iter_routed": self._max_iter_routed,
            "node_states": {
                nid: ns.model_dump(mode="json")
                for nid, ns in self._node_states.items()
            },
            **self._fanout_bookkeeping(),
            "pending_toolcalls": [
                {
                    "node_id": p.node_id,
                    "tool_call_id": p.tool_call_id,
                    "parked_event_key": p.parked_event_key,
                    "arguments": dict(p.arguments),
                    # The bare tool_name the suspended tool stamped + its
                    # resume_metadata. "_approval" / None -> approval gate
                    # (bypass re-dispatch on resume); a value-yielding name
                    # (e.g. "ask_user") -> the node result IS the operator
                    # reply (resume hook on the operator payload).
                    "tool_name": p.tool_name,
                    "resume_metadata": dict(p.resume_metadata or {}),
                    # 01a0690a: the scoped id the paired durable TOOL_CALL
                    # record carries -- see _PendingToolCall's docstring.
                    "scoped_tool_call_id": p.scoped_tool_call_id,
                    # 01a11faa: the id of the call row the node wrote -- see _PendingToolCall's docstring.
                    "row_call_id": p.row_call_id,
                    # GR-4: when this wait ends (see _PendingToolCall).
                    "deadline": p.deadline,
                }
                for p in self._pending_toolcalls
            ],
            "pending_agent_yields": [
                _pending_agent_yield_record(p)
                for p in self._pending_agent_yields
            ],
            "pending_tool_waits": [
                {
                    "node_id": p.node_id,
                    "outstanding_task_ids": list(p.outstanding_task_ids),
                    "notifying_results": [
                        [scoped_id, dict(result)]
                        for scoped_id, result in p.notifying_results
                    ],
                    "llm_messages": list(p.llm_messages),
                    "iteration": p.iteration,
                    "call_ids": dict(p.call_ids),
                    "after": dict(p.after),
                    "repeatable": list(p.repeatable),
                    "context_edits": list(p.context_edits),
                }
                for p in self._pending_tool_waits
            ],
            # Denormalised per-node dispatch info for tool-call nodes ONLY:
            # each bakes the graph node's tool_id into ``original_call``,
            # which the channel layer can't recompute without the graph.
            # Agent-yield dispatch entries are NOT stored here -- they are
            # derived from ``pending_agent_yields`` at send time (see
            # ``primer.worker.yield_runtime.merge_pending_dispatch``) so their
            # resume_metadata lives in the blob once, not twice.
            "pending_dispatch": [
                self._toolcall_dispatch_entry(p)
                for p in self._pending_toolcalls
            ],
        }

    def _fanout_bookkeeping(self) -> dict[str, Any]:
        """The fan-out bookkeeping as JSON: the park checkpoint carries it, and so does every ``state.json`` commit (lane K2 round 1)."""
        return {
            "fanout_instances": {
                sid: {
                    "synthesized_id": inst.synthesized_id,
                    "target_node_id": inst.target_node_id,
                    "fanout_index": inst.fanout_index,
                    "fanout_item": (
                        inst.fanout_item.model_dump(mode="json")
                        if isinstance(inst.fanout_item, NodeOutput)
                        else inst.fanout_item
                    ),
                    "fanout_item_kind": (
                        "node_output"
                        if isinstance(inst.fanout_item, NodeOutput)
                        else "raw"
                    ),
                }
                for sid, inst in self._fanout_instances.items()
            },
            "fanout_target_expected_count": dict(
                self._fanout_target_expected_count
            ),
            "instance_to_spec": {
                sid: {
                    "fanout_node_id": fanout_id,
                    "spec": spec.model_dump(mode="json"),
                }
                for sid, (fanout_id, spec) in self._instance_to_spec.items()
            },
            "fanout_drain_state": {
                key: {
                    "on_failure": ds.on_failure,
                    "fanout_node_id": ds.fanout_node_id,
                    "target_node_id": ds.target_node_id,
                    "expected_count": ds.expected_count,
                    "completed_count": ds.completed_count,
                    "any_failed": ds.any_failed,
                    "first_failure": list(ds.first_failure) if ds.first_failure else None,
                }
                for key, ds in self._fanout_drain_state.items()
            },
        }

    def _restore_fanout_bookkeeping(self, payload: dict[str, Any]) -> None:
        """Inverse of :meth:`_fanout_bookkeeping`; absent keys restore empty."""
        self._fanout_instances = {}
        for sid, raw in (payload.get("fanout_instances") or {}).items():
            kind = raw.get("fanout_item_kind", "raw")
            item_raw = raw.get("fanout_item")
            if kind == "node_output" and item_raw is not None:
                item: Any = NodeOutput.model_validate(item_raw)
            else:
                item = item_raw
            self._fanout_instances[sid] = _FanoutInstance(
                synthesized_id=raw["synthesized_id"],
                target_node_id=raw["target_node_id"],
                fanout_index=raw.get("fanout_index"),
                fanout_item=item,
            )
        self._fanout_target_expected_count = dict(
            payload.get("fanout_target_expected_count") or {}
        )
        self._instance_to_spec = {}
        for sid, raw in (payload.get("instance_to_spec") or {}).items():
            spec = FanOutSpec.model_validate(raw["spec"])
            self._instance_to_spec[sid] = (raw["fanout_node_id"], spec)
        self._fanout_drain_state = {}
        for key, raw in (payload.get("fanout_drain_state") or {}).items():
            ff = raw.get("first_failure")
            first_failure = tuple(ff) if ff else None
            self._fanout_drain_state[key] = _FanoutDrainState(
                on_failure=raw["on_failure"],
                fanout_node_id=raw["fanout_node_id"],
                target_node_id=raw["target_node_id"],
                expected_count=raw["expected_count"],
                completed_count=raw.get("completed_count", 0),
                any_failed=raw.get("any_failed", False),
                first_failure=first_failure,  # type: ignore[arg-type]
            )

    def _toolcall_dispatch_entry(self, p) -> dict[str, Any]:
        """Build the channel/REST dispatch entry for a pending tool-call node.

        A **value-yielding** tool_call (e.g. ``system__ask_user``) carries the
        tool's own ``tool_name`` + ``resume_metadata`` so the channel sends a
        real ask_user prompt (not an "Approve ask_user(...)" gate) and the REST
        ask_user endpoints can recognise + answer it. Anything else (an
        approval gate, or a legacy park with no ``tool_name``) keeps the
        ``_approval`` shape with the denormalised ``original_call``.
        """
        from primer.graph._node_refs import _is_value_yield_toolcall

        if _is_value_yield_toolcall(p):
            return {
                "kind": p.tool_name,
                "node_id": p.node_id,
                "tool_call_id": p.tool_call_id,
                "resume_metadata": dict(p.resume_metadata or {}),
            }
        # Same fan-out-instance resolution as _build_pending_park_yield
        # above (01a05935 item 2) -- p.node_id may be "worker[2]", which a
        # bare graph-definition scan never matches.
        try:
            node_def = self._resolve_node_def(p.node_id)
        except KeyError:
            node_def = None
        # The channel prompt is built from this entry: the call the gate gates (the inner call for a gate raised inside the node's dispatch), its stamps (who may decide it) and the gate's id, which a reply names.
        return {
            "kind": "_approval",
            "node_id": p.node_id,
            "tool_call_id": p.tool_call_id,
            "resume_metadata": _project_gated_call(p, getattr(node_def, "tool_id", "<unknown>")),
        }

    def restore_state(self, payload: dict[str, Any]) -> None:
        """Inverse of :meth:`snapshot_state` — repopulate executor attrs.

        The graph topology + resolvers stay as-passed at construction
        time; only the dynamic execution state is reconstructed. Callers
        that mutated the topology between checkpoint + resume are on
        their own (Spec B does not yet support graph hot-edits across
        a pause).
        """
        ctx_raw = payload.get("context")
        if ctx_raw is None:
            self._context = None
        else:
            self._context = GraphContext.model_validate(ctx_raw)
        self._ready_set = set(payload.get("ready_set") or [])
        # X3.8: the park-resume rebuild binds the original child's run
        # identity (absent in a checkpoint that predates the field: the
        # constructor's own key stands, as with every other new field).
        run_id = payload.get("run_id")
        if run_id is not None:
            self.bind_run_id(run_id)
        # 01a0812c: absent -> None (no failure discovered yet), same
        # degrade-gracefully policy as every other new-field-on-old-
        # checkpoint case in this codebase - a checkpoint written before
        # this field existed simply resumes as if nothing had failed,
        # which is the correct behaviour for a checkpoint that predates
        # this field's existence (it could not have discovered a failure
        # this field didn't exist yet to record).
        self._pending_ended_reason = payload.get("pending_ended_reason")
        self._pending_ended_detail = payload.get("pending_ended_detail")
        # Absent in a checkpoint written before it was carried: not rerouted, as such a resume always read it.
        self._max_iter_routed = bool(payload.get("max_iter_routed", False))
        # Re-seed the admitted-set used by the FanIn callable-router gate.
        # The restored ready-set is the in-flight frontier; completed nodes
        # already have output (so they never block). This keeps a resumed
        # executor from forgetting that a still-pending callable-router
        # source must gate a downstream FanIn.
        self._admitted = set(self._ready_set)
        if self._context is not None:
            self._admitted.update(self._context.nodes.keys())
        self._node_states = {
            nid: NodeRuntimeState.model_validate(raw)
            for nid, raw in (payload.get("node_states") or {}).items()
        }
        self._restore_fanout_bookkeeping(payload)
        self._pending_toolcalls = [
            _PendingToolCall(
                node_id=raw["node_id"],
                tool_call_id=raw["tool_call_id"],
                parked_event_key=raw["parked_event_key"],
                arguments=dict(raw.get("arguments") or {}),
                # Older checkpoints predate these fields; ``None`` /
                # ``{}`` keep the approval-gate (bypass re-dispatch) path.
                tool_name=raw.get("tool_name"),
                resume_metadata=dict(raw.get("resume_metadata") or {}),
                # 01a0690a: None for a checkpoint written before this field
                # existed -- the resume write falls back to the raw id.
                scoped_tool_call_id=raw.get("scoped_tool_call_id"),
                # 01a11faa: None for a checkpoint written before nodes wrote a call row -- no row to answer.
                row_call_id=raw.get("row_call_id"),
                # GR-4: None for a checkpoint written before entries carried one (the next park stamps the cap).
                deadline=raw.get("deadline"),
            )
            for raw in (payload.get("pending_toolcalls") or [])
        ]
        self._pending_agent_yields = [
            _PendingAgentYield(
                node_id=raw["node_id"],
                tool_call_id=raw["tool_call_id"],
                event_key=raw["event_key"],
                tool_name=raw["tool_name"],
                resume_metadata=dict(raw.get("resume_metadata") or {}),
                llm_messages=list(raw.get("llm_messages") or []),
                iteration=raw["iteration"],
                frames=list(raw.get("frames") or []),
                leaf=dict(raw["leaf"]) if raw.get("leaf") is not None else None,
                scoped_tool_call_id=raw.get("scoped_tool_call_id"),
                # Ticket 01a15327: absent in a checkpoint written before the round was carried, or of the wrong type (a damaged checkpoint): an
                # empty round, the parked call alone is answered. The elements are judged on resume (``ParkedRound.from_record``).
                completed_results=_list_or_empty(raw.get("completed_results")),
                remaining_calls=_list_or_empty(raw.get("remaining_calls")),
                remaining_scoped_call_ids=_dict_or_empty(raw.get("remaining_scoped_call_ids")),
                deadline=raw.get("deadline"),
                # Compaction controls: absent in a checkpoint written before the park carried the node's in-turn edits.
                context_edits=_list_or_empty(raw.get("context_edits")),
            )
            for raw in (payload.get("pending_agent_yields") or [])
        ]
        self._pending_tool_waits = [
            _PendingToolWait(
                node_id=raw["node_id"],
                outstanding_task_ids=list(raw.get("outstanding_task_ids") or []),
                notifying_results=[
                    (scoped_id, dict(result))
                    for scoped_id, result in (raw.get("notifying_results") or [])
                ],
                llm_messages=list(raw.get("llm_messages") or []),
                iteration=raw["iteration"],
                call_ids=dict(raw.get("call_ids") or {}),
                after=dict(raw.get("after") or {}),
                repeatable=list(raw.get("repeatable") or []),
                context_edits=_list_or_empty(raw.get("context_edits")),
            )
            for raw in (payload.get("pending_tool_waits") or [])
        ]
