"""A session transcript with a real delegated run, written by the code that writes one: hand-built dicts would not show
how nesting works on real records. ``system__invoke_agent`` (raw id ``call_0``) -> run R1, which calls again reusing
``call_0`` -> run R2 (``call_0`` again). Scoped call ids also restart per run (a child's and its parent's are both
``x:tool:1:1``), so a call pairs with its result only by run and scoped id."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from primer.model.chat import Done, Error, ExtendedEvent, TextDelta, ToolCallEnd, ToolCallStart, _ExecutorToolResult
from primer.model.workspace_session import SessionMessageKind, SessionMessageRecord
from primer.session.delegation import DelegationRecorder
from primer.session.persistence import _CoalesceState, translate_stream_event
from tests._support.fake_bus import TypedSilentBus as _Bus

USER_TEXT = "please delegate this to the helper"
CHILD_BEFORE = "child run: looking into it"
GRANDCHILD = "grandchild run: found the answer"
CHILD_AFTER = "child run: wrapping up"
PARENT_FINAL = "parent turn: all done"
# ``build(failures=True)``: the grandchild fails for good (a fatal Error), and a second call's run ends like the
# OpenResponses stream, the only source of a non-fatal Error: Done first, Error last, then raise. That call gets an
# ERROR result, and its run gets no fatal record.
GRANDCHILD_FAILURE = "grandchild run: the model fell over"
FAILED_TEXT = "flaky helper: working on it"
CHILD_NOTICE = "flaky helper: provider hiccup"

# What a failed ``invoke_agent`` answers: ``{type, message}`` JSON quoting the stream error.
def failed_invoke_output(agent: str, message: str) -> str:
    return json.dumps({"type": "provider-error", "message": f"subagent {agent!r} LLM stream failed: {message}"})


RUN_CHILD = "11111111111111111111111111111111"
RUN_GRANDCHILD = "22222222222222222222222222222222"
RUN_FLAKY = "33333333333333333333333333333333"


@dataclass
class Seeded:
    records: list[dict[str, Any]]
    parent_call_seq: int
    child_call_seq: int
    delegated_assistant_seqs: list[int] = field(default_factory=list)
    top_level_assistant_seqs: list[int] = field(default_factory=list)
    delegated_failure_seq: int | None = None
    delegated_notice_seq: int | None = None
    failed_call_seq: int | None = None


class _Writer:
    """The log ``DelegationRecorder`` appends to, shared with the parent's records."""

    def __init__(self) -> None:
        self.records: list[SessionMessageRecord] = []
        self._start = datetime(2026, 10, 6, 12, 0, 0, tzinfo=timezone.utc)

    def add(self, rec: SessionMessageRecord) -> int:
        seq = len(self.records) + 1
        self.records.append(rec.model_copy(update={"seq": seq, "created_at": self._start + timedelta(seconds=seq)}))
        return seq

    async def append(self, rec: SessionMessageRecord) -> int:
        return self.add(rec)


def _as_list(result) -> list[SessionMessageRecord]:
    if result is None:
        return []
    return result if isinstance(result, list) else [result]


def _run_to_completion(coro):
    """Run ``coro`` even from a thread with a running loop (a Playwright test body has one, where ``asyncio.run``
    raises): in that case a worker thread runs it.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def build(failures: bool = False) -> Seeded:
    """The seeded session; with ``failures`` also a fatal grandchild and a non-fatal second run."""
    writer = _Writer()
    parent_state = _CoalesceState()

    def parent(event) -> list[int]:
        return [writer.add(r) for r in _as_list(translate_stream_event(event, parent_state, turn_no=1))]

    placeholder = datetime(2026, 10, 6, tzinfo=timezone.utc)  # ``add`` overwrites these
    writer.add(SessionMessageRecord(seq=1, kind=SessionMessageKind.USER_INPUT, payload={"text": USER_TEXT}, created_at=placeholder))
    parent(ToolCallStart(id="call_0", name="system__invoke_agent", index=0))
    (parent_call_seq,) = parent(ToolCallEnd(id="call_0", arguments={"agent_id": "helper", "prompt": "do it"}, index=0))
    parent_call = writer.records[parent_call_seq - 1]

    recorder = DelegationRecorder(writer=writer, event_bus=_Bus(), session_id="seed", turn_no=1)

    async def delegated() -> int:
        child = {"delegate_tool_call_id": "call_0", "delegate_run_id": RUN_CHILD, "delegate_parent_run_id": None, "delegate_depth": 1}
        grandchild = {"delegate_tool_call_id": "call_0", "delegate_run_id": RUN_GRANDCHILD,
                      "delegate_parent_run_id": RUN_CHILD, "delegate_depth": 2}
        await recorder.on_event(TextDelta(index=0, text=CHILD_BEFORE), **child)
        await recorder.on_event(ToolCallStart(id="call_0", name="system__invoke_agent", index=0), **child)
        await recorder.on_event(ToolCallEnd(id="call_0", arguments={"agent_id": "grand"}, index=0), **child)
        child_call_seq = len(writer.records)
        if failures:
            # No text before the failure, so the rows stay as the journeys count them; a partial answer before a failed
            # run is covered by tests/session/test_delegation_recorder_failed_run.py.
            await recorder.on_event(Error(message=GRANDCHILD_FAILURE, code="server_error", fatal=True), **grandchild)
        else:
            await recorder.on_event(TextDelta(index=0, text=GRANDCHILD), **grandchild)
            await recorder.on_event(Done(stop_reason="stop", raw_reason="stop"), **grandchild)
        # Recorded as the CHILD run's own result (an error when the run failed).
        child_output = failed_invoke_output("grand", GRANDCHILD_FAILURE) if failures else json.dumps({"output": GRANDCHILD})
        await recorder.on_event(ExtendedEvent(extended=_ExecutorToolResult(call_id="call_0", output=child_output, error=failures)), **child)
        await recorder.on_event(TextDelta(index=0, text=CHILD_AFTER), **child)
        await recorder.on_event(Done(stop_reason="stop", raw_reason="stop"), **child)
        return child_call_seq

    child_call_seq = _run_to_completion(delegated())

    writer.add(SessionMessageRecord(
        seq=1, kind=SessionMessageKind.TOOL_RESULT, created_at=placeholder,
        payload={"call_id": parent_call.payload["id"], "output": "helper finished", "error": False},
    ))
    failed_call_seq = None
    if failures:
        parent(ToolCallStart(id="call_1", name="system__invoke_agent", index=1))
        (failed_call_seq,) = parent(ToolCallEnd(id="call_1", arguments={"agent_id": "flaky", "prompt": "try"}, index=1))
        failed_call = writer.records[failed_call_seq - 1]

        async def flaky() -> None:
            run = {"delegate_tool_call_id": "call_1", "delegate_run_id": RUN_FLAKY, "delegate_parent_run_id": None, "delegate_depth": 1}
            await recorder.on_event(TextDelta(index=0, text=FAILED_TEXT), **run)
            # The real order for [Error(fatal=False), Done(error)]: Done, then the held Error, then raise.
            await recorder.on_event(Done(stop_reason="error", raw_reason="failed"), **run)
            await recorder.on_event(Error(message=CHILD_NOTICE, code="provider_warning", fatal=False), **run)

        _run_to_completion(flaky())
        writer.add(SessionMessageRecord(
            seq=1, kind=SessionMessageKind.TOOL_RESULT, created_at=placeholder,
            payload={"call_id": failed_call.payload["id"], "output": failed_invoke_output("flaky", CHILD_NOTICE), "error": True},
        ))
    parent(TextDelta(index=0, text=PARENT_FINAL))
    parent(Done(stop_reason="stop", raw_reason="stop"))

    records = [r.model_dump(mode="json") for r in writer.records]
    delegated_assistant = [r["seq"] for r in records if r["kind"] == "assistant_token" and r["payload"].get("delegated")]
    top_assistant = [r["seq"] for r in records if r["kind"] == "assistant_token" and not r["payload"].get("delegated")]
    failure_seq = next((r["seq"] for r in records if r["kind"] == "error" and r["payload"].get("fatal") is True), None)
    notice_seq = next((r["seq"] for r in records if r["kind"] == "error" and r["payload"].get("fatal") is False), None)
    return Seeded(records, parent_call_seq, child_call_seq, delegated_assistant, top_assistant, failure_seq, notice_seq, failed_call_seq)


GRAND_PARTIAL = "grand: partial"
GRAND_NOTICE = "grand: provider hiccup"
HELPER_AFTER = "helper: grand failed, did it myself"


def build_nested_notice(helper_calls_something_first: bool = False) -> Seeded:
    """A grandchild that ends like the OpenResponses stream (Done, the held non-fatal Error, raise).

    Parent -> ``invoke_agent`` (``call_0``) -> R1, which calls it again (``call_0``) -> R2. R1's call gets an ERROR
    result quoting the notice; the parent's gets OK and shares its scoped id with R1's call. With
    ``helper_calls_something_first``, R1 reads a file first, so its failing call's scoped id (``x:tool:1:2``) is in no
    parent. ``child_call_seq``: R1's failed call; ``delegated_notice_seq``: R2's notice; ``parent_call_seq``: parent's.
    """
    writer = _Writer()
    parent_state = _CoalesceState()

    def parent(event) -> list[int]:
        return [writer.add(r) for r in _as_list(translate_stream_event(event, parent_state, turn_no=1))]

    placeholder = datetime(2026, 10, 6, tzinfo=timezone.utc)
    writer.add(SessionMessageRecord(seq=1, kind=SessionMessageKind.USER_INPUT, payload={"text": USER_TEXT}, created_at=placeholder))
    parent(ToolCallStart(id="call_0", name="system__invoke_agent", index=0))
    (parent_call_seq,) = parent(ToolCallEnd(id="call_0", arguments={"agent_id": "helper", "prompt": "do it"}, index=0))
    parent(Done(stop_reason="tool_use", raw_reason="tool_use"))
    recorder = DelegationRecorder(writer=writer, event_bus=_Bus(), session_id="seed", turn_no=1)
    helper = {"delegate_tool_call_id": "call_0", "delegate_run_id": RUN_CHILD, "delegate_parent_run_id": None, "delegate_depth": 1}
    grand = {"delegate_tool_call_id": "call_0", "delegate_run_id": RUN_GRANDCHILD, "delegate_parent_run_id": RUN_CHILD, "delegate_depth": 2}
    seqs: dict[str, int] = {}

    async def delegated() -> None:
        if helper_calls_something_first:
            await recorder.on_event(ToolCallStart(id="call_0", name="workspace__read_file", index=0), **helper)
            await recorder.on_event(ToolCallEnd(id="call_0", arguments={"path": "a.txt"}, index=0), **helper)
            await recorder.on_event(Done(stop_reason="tool_use", raw_reason="tool_use"), **helper)
            await recorder.on_event(ExtendedEvent(extended=_ExecutorToolResult(call_id="call_0", output="hello", error=False)), **helper)
        await recorder.on_event(ToolCallStart(id="call_0", name="system__invoke_agent", index=0), **helper)
        await recorder.on_event(ToolCallEnd(id="call_0", arguments={"agent_id": "grand", "prompt": "sub"}, index=0), **helper)
        seqs["helper_call"] = len(writer.records)
        await recorder.on_event(Done(stop_reason="tool_use", raw_reason="tool_use"), **helper)
        await recorder.on_event(TextDelta(index=0, text=GRAND_PARTIAL), **grand)
        await recorder.on_event(Done(stop_reason="error", raw_reason="failed"), **grand)
        await recorder.on_event(Error(message=GRAND_NOTICE, code="provider_warning", fatal=False), **grand)
        seqs["notice"] = len(writer.records)
        await recorder.on_event(
            ExtendedEvent(extended=_ExecutorToolResult(call_id="call_0", output=failed_invoke_output("grand", GRAND_NOTICE), error=True)), **helper)
        await recorder.on_event(TextDelta(index=0, text=HELPER_AFTER), **helper)
        await recorder.on_event(Done(stop_reason="stop", raw_reason="stop"), **helper)

    _run_to_completion(delegated())
    parent(ExtendedEvent(extended=_ExecutorToolResult(call_id="call_0", output=json.dumps({"output": "helper finished"}), error=False)))
    parent(TextDelta(index=0, text=PARENT_FINAL))
    parent(Done(stop_reason="stop", raw_reason="stop"))
    records = [r.model_dump(mode="json") for r in writer.records]
    return Seeded(records, parent_call_seq, seqs["helper_call"], delegated_notice_seq=seqs["notice"])


ANSWER_A = "node A's helper: the answer is A"
ANSWER_B = "node B's helper: the answer is B"
RUN_FAN_A = "44444444444444444444444444444444"
RUN_FAN_B = "55555555555555555555555555555555"


@dataclass
class SeededFanout:
    records: list[dict[str, Any]]
    call_a_seq: int
    call_b_seq: int


def build_fanout() -> SeededFanout:
    """Two fan-out nodes, ``A`` and ``B``, each delegating under the same raw id ``call_0``.

    Each call row is written before its own run's records, but the nodes run at once: here both calls come first and
    the runs interleave, which makes the raw id ambiguous. Each run also makes its own ``call_0`` call and gets its
    result. Parent rows carry the node; delegated records carry ``delegate_node_id``.
    """
    writer = _Writer()
    parent_state = _CoalesceState()

    def parent(event, node: str) -> list[int]:
        return [writer.add(r) for r in _as_list(translate_stream_event(event, parent_state, turn_no=1, node_id=node))]

    placeholder = datetime(2026, 10, 6, tzinfo=timezone.utc)
    writer.add(SessionMessageRecord(seq=1, kind=SessionMessageKind.USER_INPUT, payload={"text": USER_TEXT}, created_at=placeholder))
    seqs: dict[str, int] = {}
    for node in ("A", "B"):
        parent(ToolCallStart(id="call_0", name="system__invoke_agent", index=0), node)
        (seqs[node],) = parent(ToolCallEnd(id="call_0", arguments={"agent_id": "helper", "prompt": f"for {node}"}, index=0), node)

    recorder = DelegationRecorder(writer=writer, event_bus=_Bus(), session_id="seed", turn_no=1)

    async def delegated() -> None:
        a = {"delegate_tool_call_id": "call_0", "delegate_run_id": RUN_FAN_A, "delegate_parent_run_id": None, "delegate_depth": 1, "delegate_node_id": "A"}
        b = {"delegate_tool_call_id": "call_0", "delegate_run_id": RUN_FAN_B, "delegate_parent_run_id": None, "delegate_depth": 1, "delegate_node_id": "B"}
        await recorder.on_event(TextDelta(index=0, text=ANSWER_B), **b)
        await recorder.on_event(TextDelta(index=0, text=ANSWER_A), **a)
        for ids in (b, a):
            await recorder.on_event(ToolCallStart(id="call_0", name="workspace__list_files", index=0), **ids)
            await recorder.on_event(ToolCallEnd(id="call_0", arguments={"path": "."}, index=0), **ids)
            await recorder.on_event(ExtendedEvent(extended=_ExecutorToolResult(call_id="call_0", output="listed", error=False)), **ids)
        await recorder.on_event(Done(stop_reason="stop", raw_reason="stop"), **b)
        await recorder.on_event(Done(stop_reason="stop", raw_reason="stop"), **a)

    _run_to_completion(delegated())
    for node in ("A", "B"):
        parent(ExtendedEvent(extended=_ExecutorToolResult(call_id="call_0", output=f"helper {node} finished", error=False)), node)
    parent(TextDelta(index=0, text=PARENT_FINAL), "A")
    parent(Done(stop_reason="stop", raw_reason="stop"), "A")
    return SeededFanout([r.model_dump(mode="json") for r in writer.records], seqs["A"], seqs["B"])
