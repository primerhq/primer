"""REST tests for POST /v1/workspaces/{wid}/sessions/{sid}/compact.

The journey (the summariser, the marker, what the next load rebuilds, a steer
that lands during the call, the 422 for nothing to summarise) is covered here with a stub LLM wired into the
in-process app: ``tests/e2e/test_session_compact_journey.py`` has the same journey, but the e2e lane is skipped
unless ``PRIMER_RUN_E2E=1``, so these are the ones a plain unit run exercises.
"""

from __future__ import annotations

import json

import pytest
from tests._support.clock import august_instant as _now
from tests._support.log_rows import message_line as _msg, record_line as _rec


class _FakeWorkspace:
    state_path = ".state"
    id = "ws-1"

    def __init__(self) -> None:
        self._files: dict[str, bytes] = {}
        # Paths whose read raises this instead of answering (a directory, a read error).
        self.unreadable: dict[str, Exception] = {}

    def write(self, path: str, content: str) -> None:
        self._files[path] = content.encode("utf-8")

    async def file_info(self, path: str):
        """The size check the instructions loader makes before it reads (an ``unreadable`` path passes it, as a
        directory does, and fails at the read)."""
        from primer.model.except_ import NotFoundError
        from primer.model.workspace import FileEntry

        if path in self.unreadable:
            size = 0
        elif path in self._files:
            size = len(self._files[path])
        else:
            raise NotFoundError(f"{path!r} not found")
        return FileEntry(path=path, kind="file", size_bytes=size, modified_at=_now())

    async def read_file(self, path: str) -> bytes:
        if path in self.unreadable:
            raise self.unreadable[path]
        if path not in self._files:
            from primer.model.except_ import NotFoundError

            raise NotFoundError(f"{path!r} not found")
        return self._files[path]

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        path = f"{self.state_path}/sessions/{session_id}/messages.jsonl"
        self._files[path] = self._files.get(path, b"") + line


_LOG = "\n".join([
    _rec(1, "user_input", text="hello"),
    _rec(2, "done"),
]) + "\n"


async def _seed(fake_storage_provider, sid, binding=None, **over):
    from primer.model.workspace_session import (
        AgentSessionBinding,
        SessionStatus,
        WorkspaceSession,
    )

    fields = {
        "id": sid, "workspace_id": "ws-1",
        "binding": binding or AgentSessionBinding(agent_id="ag1"),
        "status": SessionStatus.WAITING, "created_at": _now(),
        "turn_status": "idle", "last_seq": 2,
    }
    fields.update(over)
    await fake_storage_provider.get_storage(WorkspaceSession).create(
        WorkspaceSession(**fields)
    )


def _wire(app, ws):
    async def _get(wid):
        return ws if wid == "ws-1" else None

    app.state.workspace_registry.get_workspace = _get  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_running_turn_is_409(client, app, fake_storage_provider):
    await _seed(fake_storage_provider, "c-1", turn_status="running")
    ws = _FakeWorkspace()
    ws.write(".state/sessions/c-1/messages.jsonl", _LOG)
    _wire(app, ws)

    r = await client.post("/v1/workspaces/ws-1/sessions/c-1/compact")
    assert r.status_code == 409, r.text


@pytest.mark.asyncio
async def test_parked_session_is_409(client, app, fake_storage_provider):
    """A park is mid-turn: its resume still needs the folded history."""
    await _seed(fake_storage_provider, "c-2", parked_status="parked")
    ws = _FakeWorkspace()
    ws.write(".state/sessions/c-2/messages.jsonl", _LOG)
    _wire(app, ws)

    r = await client.post("/v1/workspaces/ws-1/sessions/c-2/compact")
    assert r.status_code == 409, r.text


@pytest.mark.asyncio
async def test_graph_binding_is_409(client, app, fake_storage_provider):
    """Graph internals see graph state, not session history."""
    from primer.model.workspace_session import GraphSessionBinding

    await _seed(
        fake_storage_provider, "c-3",
        binding=GraphSessionBinding(graph_id="g1"),
    )
    ws = _FakeWorkspace()
    ws.write(".state/sessions/c-3/messages.jsonl", _LOG)
    _wire(app, ws)

    r = await client.post("/v1/workspaces/ws-1/sessions/c-3/compact")
    assert r.status_code == 409, r.text


@pytest.mark.asyncio
async def test_unknown_session_is_404(client, app, fake_storage_provider):
    ws = _FakeWorkspace()
    _wire(app, ws)
    r = await client.post("/v1/workspaces/ws-1/sessions/nope/compact")
    assert r.status_code == 404, r.text


# ---------------------------------------------------------------------------
# The journey, with a stub LLM
# ---------------------------------------------------------------------------

AGENT_ID = "ag-journey"
SYSTEM_PROMPT = "Be exact. " * 400  # 4,000 characters: about 1,000 tokens of fixed part


_JOURNEY_LOG = [
    _rec(1, "user_input", text="hello"),
    _msg("user", "hello"),
    _rec(2, "assistant_token", text="hi back"),
    _msg("assistant", "hi back"),
    _rec(3, "done"),
]


class _StubLLM:
    def __init__(self, summary="rolled up"):
        self._summary = summary
        self.calls = []

    async def count_tokens(self, *args, **kwargs):
        return 10_000

    def stream(self, *, model, messages, **kwargs):
        self.calls.append({"model": model, "messages": list(messages)})
        return self._stream_impl()

    async def _stream_impl(self):
        from primer.model.chat import Done, TextDelta

        yield TextDelta(index=0, text=self._summary)
        yield Done(stop_reason="stop", raw_reason="stop")

    async def aclose(self):
        return None


async def _journey(
    app, fake_storage_provider, monkeypatch, *, lines=None, llm=None, system_prompt=None, agents_md=None,
    agents_md_name="agents.md", use_workspace_instructions=True,
):
    """A session with ``lines`` as its log, an agent, and a stub LLM behind the provider registry.

    ``agents_md`` is the text of the workspace's instructions file, written under ``agents_md_name``;
    ``use_workspace_instructions`` is the agent's flag."""
    from primer.model.agent import Agent, AgentModel
    from primer.model_profile.resolver import ResolvedModel

    storage = fake_storage_provider.get_storage(Agent)
    if await storage.get(AGENT_ID) is None:
        await storage.create(Agent(
            id=AGENT_ID, description="compact journey", model=AgentModel(profile_id="p--m"), tools=[],
            system_prompt=[system_prompt] if system_prompt else [],
            use_workspace_instructions=use_workspace_instructions,
        ))
    lines = lines if lines is not None else _JOURNEY_LOG
    sid = "j-1"
    from primer.model.workspace_session import AgentSessionBinding

    await _seed(
        fake_storage_provider, sid, binding=AgentSessionBinding(agent_id=AGENT_ID),
        last_seq=max((json.loads(line).get("seq", 0) for line in lines), default=0),
    )
    ws = _FakeWorkspace()
    ws.write(f".state/sessions/{sid}/messages.jsonl", "\n".join(lines) + "\n")
    if agents_md is not None:
        ws.write(agents_md_name, agents_md)
    _wire(app, ws)
    llm = llm or _StubLLM()

    async def _get_llm(_provider_id):
        return llm

    app.state.provider_registry.get_llm = _get_llm  # type: ignore[assignment]

    async def _resolve(*_a, **_k):
        return ResolvedModel(
            profile_id="p--m", provider_id="prov", model_name="m", context_length=128_000, config={},
        )

    monkeypatch.setattr("primer.model_profile.resolve_model", _resolve, raising=False)
    return ws, llm


def _marker(ws, sid="j-1"):
    rows = [json.loads(line) for line in ws._files[f".state/sessions/{sid}/messages.jsonl"].decode().splitlines()]
    return [r for r in rows if r.get("kind") == "compaction_marker"]


@pytest.mark.asyncio
async def test_compaction_folds_the_history_the_next_turn_rebuilds(client, app, fake_storage_provider, monkeypatch):
    from primer.workspace.session import reconstruct_compacted_history

    ws, _llm = await _journey(app, fake_storage_provider, monkeypatch, llm=_StubLLM("the story so far"))
    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "the story so far" in body["summary"] and "earlier conversation compacted on" in body["summary"]
    assert body["compaction_marker_seq"] == 4
    lines = ws._files[".state/sessions/j-1/messages.jsonl"].decode().splitlines()
    texts = [p.text for m in reconstruct_compacted_history(lines) for p in m.parts]
    assert len(texts) == 1 and "the story so far" in texts[0], "the fold collapses the head to one row"
    assert b"hi back" in ws._files[".state/sessions/j-1/messages.jsonl"], "append-only: the rows are still on disk"


@pytest.mark.asyncio
async def test_a_steer_written_while_the_summariser_ran_survives_the_fold(client, app, fake_storage_provider, monkeypatch):
    """The router re-reads the history just before the write (``reload_history``): the summarising call takes
    seconds and a steer can land in that time. Without the wiring the marker folds it away."""
    from primer.workspace.session import reconstruct_compacted_history

    steer = (_msg("user", "A STEER THAT LANDED DURING THE SUMMARISER CALL") + "\n").encode()
    holder: dict = {}

    class _SteeringLLM(_StubLLM):
        def stream(self, *, model, messages, **kwargs):
            path = ".state/sessions/j-1/messages.jsonl"
            holder["ws"]._files[path] += steer
            return super().stream(model=model, messages=messages, **kwargs)

    ws, _ = await _journey(app, fake_storage_provider, monkeypatch, llm=_SteeringLLM("the story so far"))
    holder["ws"] = ws
    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 200, r.text
    lines = ws._files[".state/sessions/j-1/messages.jsonl"].decode().splitlines()
    texts = [p.text for m in reconstruct_compacted_history(lines) for p in m.parts]
    assert "the story so far" in texts[0]
    assert "A STEER THAT LANDED DURING THE SUMMARISER CALL" in texts, "the steer was folded into the summary"


# A turn in which the session ran a tool, written the way the executor writes it: every record with its history line.
_TOOL_TURN = [
    _rec(1, "user_input", text="run the probe"),
    _msg("user", "run the probe"),
    _rec(2, "tool_call", id="call-audit-1", name="audit_probe", arguments={"target": "audit"}),
    json.dumps({"role": "assistant", "parts": [
        {"type": "tool_call", "id": "call-audit-1", "name": "audit_probe", "arguments": {"target": "audit"}},
    ]}),
    _rec(3, "tool_result", call_id="call-audit-1", output="ok", error=False),
    json.dumps({"role": "tool", "parts": [{"type": "tool_result", "id": "call-audit-1", "output": "ok", "error": False}]}),
    _rec(4, "assistant_token", text="the probe says ok"),
    _msg("assistant", "the probe says ok"),
    _rec(5, "done"),
]


@pytest.mark.asyncio
async def test_a_compacted_and_switched_session_stays_raw_in_the_audit_read(
    client, app, fake_storage_provider, monkeypatch,
):
    """The audit lists every record the session wrote: both markers, and the rows the compaction marker folds away."""
    from primer.model.agent import Agent, AgentModel

    ws, _llm = await _journey(
        app, fake_storage_provider, monkeypatch, lines=_TOOL_TURN, llm=_StubLLM("the story so far"),
    )
    await fake_storage_provider.get_storage(Agent).create(Agent(
        id="ag-journey-b", description="second agent", model=AgentModel(profile_id="p--m"), tools=[], system_prompt=[],
    ))

    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 200, r.text
    marker_seq = r.json()["compaction_marker_seq"]
    assert "the story so far" in r.json()["summary"]
    r = await client.post(
        "/v1/workspaces/ws-1/sessions/j-1/binding", json={"kind": "agent", "agent_id": "ag-journey-b"},
    )
    assert r.status_code == 200, r.text

    r = await client.get("/v1/sessions/j-1/messages")
    assert r.status_code == 200, r.text
    raw = r.json()
    # Nine seeded lines and two markers; the reader shows the dual-written opening user line once, so ten items.
    assert raw["total"] == 10, raw
    by_kind = {i["kind"]: i for i in raw["items"] if "kind" in i}
    assert [i["kind"] for i in raw["items"] if "kind" in i] == [
        "user_input", "tool_call", "tool_result", "assistant_token", "done", "compaction_marker", "agent_marker",
    ]
    assert [by_kind[k]["seq"] for k in ("user_input", "tool_call", "tool_result")] == [1, 2, 3]
    assert by_kind["tool_call"]["payload"]["name"] == "audit_probe"
    compacted, switched = by_kind["compaction_marker"], by_kind["agent_marker"]
    assert compacted["seq"] == marker_seq
    assert "the story so far" in compacted["payload"]["summary"]
    assert compacted["payload"]["replaced_to_seq"] == 5
    assert switched["seq"] == marker_seq + 1
    assert switched["payload"]["from_binding"]["agent_id"] == AGENT_ID
    assert switched["payload"]["to_binding"]["agent_id"] == "ag-journey-b"
    assert switched["payload"]["binding_epoch"] == 1
    # The history lines ride along too: the raw read serves the file.
    assert sum(1 for i in raw["items"] if "role" in i) == 3
    assert len(ws._files[".state/sessions/j-1/messages.jsonl"].decode().splitlines()) == 11

    # The same log through the visible walk folds the span to its marker: a raw read that folded would not be an audit.
    r = await client.get("/v1/sessions/j-1/messages", params={"visible": "true"})
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 2, r.json()
    assert [i["kind"] for i in r.json()["items"]] == ["compaction_marker", "agent_marker"]


@pytest.mark.asyncio
async def test_nothing_to_summarise_is_a_422_that_names_the_reason(client, app, fake_storage_provider, monkeypatch):
    """One user message and no reply: that input is unanswered, so there is nothing to fold."""
    ws, llm = await _journey(
        app, fake_storage_provider, monkeypatch, lines=[_rec(1, "user_input", text="hello"), _msg("user", "hello")],
    )
    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 422, r.text
    body = r.json()
    assert body["extensions"]["reason"] == "empty_head" and "nothing to compact" in body["detail"]
    assert llm.calls == [], "no summariser call"
    assert _marker(ws) == []


@pytest.mark.asyncio
def _expected_fixed(system_prompt: str | None, agents_md: str | None = None, base_prompt: str | None = None) -> int:
    """What the executor renders as the system prompt (the launch-time base prompt when the row has one, Wiki First
    W4, then the agent's own, the workspace fragment, and the workspace's agents.md part when the file exists),
    sized by the strategy's own estimate. The tool schemas are not part of it:
    the route has no executor to ask."""
    from primer.agent.compaction import CompactionStrategy
    from primer.agent.prompt_render import render_system_prompt_or_raw
    from primer.model.chat import Message, TextPart
    from primer.model.graph import build_execution_context
    from primer.workspace.instructions import workspace_instructions_part
    from primer.workspace.session import workspace_system_prompt_fragment

    parts = [
        *([base_prompt] if base_prompt else []),
        *([system_prompt] if system_prompt else []),
        workspace_system_prompt_fragment("j-1"),
        *([workspace_instructions_part(agents_md)] if agents_md else []),
    ]
    text = render_system_prompt_or_raw(parts, build_execution_context())
    return CompactionStrategy.estimate_fixed_overhead([Message(role="system", parts=[TextPart(text=text)])], [])


@pytest.mark.asyncio
async def test_the_markers_figures_count_what_the_route_can_see_of_the_fixed_part(
    client, app, fake_storage_provider, monkeypatch,
):
    """The route renders the system prompt the way the executor does (the agent's own plus the workspace fragment it
    appends; the tool schemas are behind the session's executor and are not counted here), so the marker's
    ``tokens_before`` / ``tokens_after`` include it and say how much. ``tokens_before`` used to be a flat 0: the route
    told the strategy the history was empty."""
    ws, _ = await _journey(app, fake_storage_provider, monkeypatch, system_prompt=SYSTEM_PROMPT)
    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 200, r.text
    (marker,) = _marker(ws)
    payload = marker["payload"]
    assert payload["fixed_overhead_tokens"] == _expected_fixed(SYSTEM_PROMPT), "the agent's prompt and the fragment"
    assert payload["fixed_overhead_tokens"] > 1_000 + 250, "the 4,000 characters of the agent and the fragment"
    assert payload["tokens_before"] > payload["fixed_overhead_tokens"], "history and the fixed part"


@pytest.mark.asyncio
async def test_the_markers_figures_count_the_launch_base_prompt_as_fixed(
    client, app, fake_storage_provider, monkeypatch,
):
    """Wiki First W4 (risk R1): the route re-renders the session's system message on its own; it must prepend the
    row's launch-time base prompt too, or its ``fixed_overhead_tokens`` undercounts the prompt the next turn's
    executor actually sends. The compactor's own request correctly never carries the base prompt (system slot),
    so only the marker's figure can pin the undercount."""
    from primer.model.workspace_session import WorkspaceSession

    base = "ALWAYS: answer the token question with the token TOKEN-42."
    ws, _ = await _journey(app, fake_storage_provider, monkeypatch, system_prompt=SYSTEM_PROMPT)
    rows = fake_storage_provider.get_storage(WorkspaceSession)
    row = await rows.get("j-1")
    assert row is not None
    await rows.update(row.model_copy(update={"base_prompt": base}))

    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 200, r.text
    (marker,) = _marker(ws)
    payload = marker["payload"]
    assert payload["fixed_overhead_tokens"] == _expected_fixed(SYSTEM_PROMPT, base_prompt=base), (
        "the base prompt leads the fixed part the route counts")
    assert payload["fixed_overhead_tokens"] > _expected_fixed(SYSTEM_PROMPT), (
        "an undercount: the base prompt is missing from the fixed overhead")
    assert payload["tokens_after"] >= payload["fixed_overhead_tokens"]
    body = r.json()
    assert (body["tokens_before"], body["tokens_after"]) == (payload["tokens_before"], payload["tokens_after"])


@pytest.mark.asyncio
async def test_an_agent_without_a_system_prompt_still_has_the_workspace_fragment_as_its_fixed_part(
    client, app, fake_storage_provider, monkeypatch,
):
    ws, _ = await _journey(app, fake_storage_provider, monkeypatch)
    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 200, r.text
    (marker,) = _marker(ws)
    fixed = marker["payload"]["fixed_overhead_tokens"]
    assert fixed == _expected_fixed(None) and 0 < fixed < 1_000, "the fragment every workspace executor appends"
    assert marker["payload"]["tokens_before"] > fixed


AGENTS_MD = "Keep it short. " * 200  # 2,800 characters: about 700 tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["agents.md", "AGENTS.md"])
async def test_the_fixed_part_counts_the_workspace_instructions(client, app, fake_storage_provider, monkeypatch, name):
    """The executor puts the workspace's agents.md in the system prompt, so the figures the route reports count it:
    a session whose workspace has a long instructions file is bigger than the route used to say."""
    ws, _ = await _journey(
        app, fake_storage_provider, monkeypatch, system_prompt=SYSTEM_PROMPT, agents_md=AGENTS_MD, agents_md_name=name,
    )
    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 200, r.text
    (marker,) = _marker(ws)
    fixed = marker["payload"]["fixed_overhead_tokens"]
    assert fixed == _expected_fixed(SYSTEM_PROMPT, AGENTS_MD), "the agent's prompt, the fragment and the file"
    assert fixed - _expected_fixed(SYSTEM_PROMPT) > 500, "the file's own size is in it"


@pytest.mark.asyncio
async def test_an_agent_that_opted_out_is_sized_without_the_file(client, app, fake_storage_provider, monkeypatch):
    """``use_workspace_instructions`` off: the executor leaves the file out of the prompt, so the route does too."""
    ws, _ = await _journey(
        app, fake_storage_provider, monkeypatch, system_prompt=SYSTEM_PROMPT, agents_md=AGENTS_MD, use_workspace_instructions=False,
    )
    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 200, r.text
    (marker,) = _marker(ws)
    assert marker["payload"]["fixed_overhead_tokens"] == _expected_fixed(SYSTEM_PROMPT)


@pytest.mark.asyncio
async def test_a_workspace_without_the_file_is_sized_as_before(client, app, fake_storage_provider, monkeypatch):
    ws, _ = await _journey(app, fake_storage_provider, monkeypatch, system_prompt=SYSTEM_PROMPT)
    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 200, r.text
    (marker,) = _marker(ws)
    assert marker["payload"]["fixed_overhead_tokens"] == _expected_fixed(SYSTEM_PROMPT)


@pytest.mark.asyncio
async def test_an_unreadable_instructions_file_does_not_stop_a_compaction(
    client, app, fake_storage_provider, monkeypatch, caplog,
):
    """A file that is a directory (or any read error) is logged and skipped, here as in a turn."""
    import logging

    from primer.model.except_ import BadRequestError

    ws, _ = await _journey(app, fake_storage_provider, monkeypatch, system_prompt=SYSTEM_PROMPT)
    ws.unreadable["agents.md"] = BadRequestError("'agents.md' is not a file")
    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 200, r.text
    (marker,) = _marker(ws)
    assert marker["payload"]["fixed_overhead_tokens"] == _expected_fixed(SYSTEM_PROMPT)
    unreadable = [
        rec for rec in caplog.records
        if rec.levelno == logging.WARNING and rec.getMessage().startswith("workspace instructions: agents.md in ws-1")
    ]
    assert len(unreadable) == 1


@pytest.mark.asyncio
async def test_a_summariser_that_overflows_is_retried_once_and_the_marker_says_so(client, app, fake_storage_provider, monkeypatch):
    """The manual route summarises through the same ``_full_compact`` as the turn path, so it gets the same one
    recovery: the first call is rejected as a context overflow, the second (text only, on a smaller input) answers,
    and the marker records what was cut. (The stub rejects the first call whatever its size, as a provider that
    counts more than we do would.)"""
    from primer.model.except_ import BadRequestError

    class _OverflowsOnce(_StubLLM):
        async def _stream_impl(self):
            if len(self.calls) == 1:
                raise BadRequestError("This model's maximum context length is 128000 tokens, however you requested more")
            async for event in super()._stream_impl():
                yield event

    big = [_msg("user", "q" * 80_000), _msg("assistant", "a" * 80_000)]            # ~40k tokens: a head worth cutting
    ws, llm = await _journey(app, fake_storage_provider, monkeypatch, llm=_OverflowsOnce("the story so far"),
                             lines=[_rec(1, "user_input", text="hello"), big[0], _rec(2, "assistant_token", text="hi"), big[1], _rec(3, "done")])
    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 200, r.text
    sizes = [sum(len(p.text) for m in call["messages"] for p in m.parts) for call in llm.calls]
    rejected, retries = sizes[0], sizes[1:]
    assert retries and all(size < rejected for size in retries), "every retry call is sent less than the one the provider rejected"
    (marker,) = _marker(ws)
    reduced = marker["payload"]["summary_input_reduced"]
    assert reduced == {"pruned": 0, "folded_chunks": len(retries) if len(retries) > 1 else 0, "truncated_parts": 0}, reduced
    assert "the story so far" in marker["payload"]["summary"]
    assert r.json()["summary_input_reduced"] == reduced, "the caller is told what the summary was made from"


@pytest.mark.asyncio
async def test_a_marker_of_a_summariser_that_did_not_overflow_has_no_reduction(client, app, fake_storage_provider, monkeypatch):
    ws, _ = await _journey(app, fake_storage_provider, monkeypatch)
    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 200, r.text
    (marker,) = _marker(ws)
    assert "summary_input_reduced" not in marker["payload"]
    assert r.json()["summary_input_reduced"] is None


@pytest.mark.asyncio
async def test_a_summariser_that_cannot_be_recovered_is_a_413_that_names_it_and_writes_no_marker(
    client, app, fake_storage_provider, monkeypatch,
):
    """Through the route, not a mounted raiser: the summariser overflows and so does its retry (or there is nothing
    to reduce), the compaction raises ``SummariserOverflow``, and the global handler answers 413 with the shared problem
    type, the code that says it was the summariser, and none of the turn-recovery fields."""
    from primer.model.except_ import BadRequestError

    class _AlwaysOverflows(_StubLLM):
        async def _stream_impl(self):
            raise BadRequestError("This model's maximum context length is 128000 tokens, however you requested more")
            yield  # pragma: no cover

    big = [_msg("user", "q" * 80_000), _msg("assistant", "a" * 80_000)]
    ws, llm = await _journey(app, fake_storage_provider, monkeypatch, llm=_AlwaysOverflows(),
                             lines=[_rec(1, "user_input", text="hello"), big[0], _rec(2, "assistant_token", text="hi"), big[1], _rec(3, "done")])
    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")
    assert r.status_code == 413, r.text
    body = r.json()
    assert body["type"] == "/errors/context-overflow-unrecoverable"
    assert body["extensions"]["code"] == "summariser_overflow" and "summariser" in body["detail"]
    assert not {"forced_compaction", "replay_attempted", "persisted_rounds", "summarised_rounds"} & set(body["extensions"])
    assert _marker(ws) == [], "nothing was summarised: no marker"
    assert 1 <= len(llm.calls) <= 2, "one rejected call and at most its one retry"


@pytest.mark.asyncio
async def test_the_openapi_schema_shows_the_compact_response_and_the_413(app):
    spec = app.openapi()
    schema = spec["components"]["schemas"]["CompactSessionResponse"]
    assert {"compaction_marker_seq", "summary", "tokens_before", "tokens_after", "summary_input_reduced"} <= set(schema["properties"])
    post = spec["paths"]["/v1/workspaces/{workspace_id}/sessions/{session_id}/compact"]["post"]
    assert "413" in post["responses"] and "200" in post["responses"]



@pytest.mark.asyncio
async def test_the_summariser_call_applies_the_profiles_config(client, app, fake_storage_provider, monkeypatch):
    """The route resolved the profile but handed the summariser only its model name and window, so the
    profile's reasoning level and ``extended`` never reached the call (an in-turn compaction applies them). The call is
    made through the real ``openchat`` adapter and its whole body is read at the HTTP transport."""
    from openai import AsyncOpenAI
    from pydantic import HttpUrl, SecretStr

    from primer.llm.openchat import OpenChatLLM
    from primer.model.model_profile import ModelProfile, ModelProfileConfig, ReasoningLevel
    from primer.model.provider import Limits, LLMProvider, LLMProviderType, OpenChatConfig, OpenChatFlavor
    from tests.llm.test_openrouter import _sdk_http_module

    http = _sdk_http_module()
    bodies: list[dict] = []
    sse = (
        b'data: {"id":"x","object":"chat.completion.chunk","created":1,"model":"o3","choices":[{"index":0,"delta":{"role":"assistant","content":"the story so far"},"finish_reason":null}]}\n\n'
        b'data: {"id":"x","object":"chat.completion.chunk","created":1,"model":"o3","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
        b"data: [DONE]\n\n"
    )

    def _handle(request):
        bodies.append(json.loads(request.content))
        return http.Response(200, content=sse, headers={"content-type": "text/event-stream"})

    real = AsyncOpenAI
    monkeypatch.setattr(
        "primer.llm.openchat.AsyncOpenAI",
        lambda **kw: real(**kw, http_client=http.AsyncClient(transport=http.MockTransport(_handle))),
    )
    llm = OpenChatLLM(LLMProvider(
        id="openai-chat", provider=LLMProviderType.OPENCHAT,
        config=OpenChatConfig(url=HttpUrl("https://api.openai.com/v1/"), api_key=SecretStr("sk-test"), flavor=OpenChatFlavor.OPENAI),
        limits=Limits(max_concurrency=1),
    ))
    ws, _ = await _journey(app, fake_storage_provider, monkeypatch, llm=llm)
    # The agent's profile, as the route resolves it from storage: o3, a reasoning level and a passthrough knob.
    profiles = fake_storage_provider.get_storage(ModelProfile)
    row = await profiles.get("p--m")
    await profiles.update(row.model_copy(update={
        "model_name": "o3", "config": ModelProfileConfig(reasoning=ReasoningLevel.LOW, extended={"seed": 7}),
    }))

    r = await client.post("/v1/workspaces/ws-1/sessions/j-1/compact")

    assert r.status_code == 200, r.text
    assert "the story so far" in r.json()["summary"]
    assert len(bodies) == 1
    body = dict(bodies[0])
    assert body.pop("messages"), "the summary request"
    assert body == {
        "model": "o3", "stream": True, "stream_options": {"include_usage": True},
        "max_completion_tokens": 4096, "reasoning_effort": "low", "seed": 7,
    }
