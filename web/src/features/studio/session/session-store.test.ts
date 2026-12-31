import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  applyFrame,
  catchUpSession,
  failureWords,
  foldTranscriptItems,
  getSessionStore,
  isSessionTurnClosing,
  loadEarlierRecords,
  normalizeRecord,
  seedSessionTail,
  sendOptimisticMessage,
  syncSessionRow,
  type CanonicalRecord,
} from "./session-store";

// The store's REST reads are mocked; the tap frames are fed directly.
vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
  };
});

import { apiGet, apiPost, ApiError } from "@/api/client";
import { readLog } from "@/test/log";

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);

// A fresh (wid, sid) per test so the module-level registry never leaks state.
let n = 0;
function freshIds(): { wid: string; sid: string } {
  n += 1;
  return { wid: `ws-${n}`, sid: `sess-${n}` };
}

beforeEach(() => {
  mockedGet.mockReset();
  mockedPost.mockReset();
});

describe("normalizeRecord", () => {
  it("maps a REST history record (kind / created_at) to the canonical shape", () => {
    const rec = normalizeRecord({
      seq: 3,
      kind: "assistant_token",
      created_at: "2026-01-01T00:00:00Z",
      payload: { text: "hi" },
      node_id: null,
    });
    expect(rec).not.toBeNull();
    expect(rec?.kind).toBe("assistant_token");
    expect(rec?.seq).toBe(3);
    expect(rec?.createdAt).toBe("2026-01-01T00:00:00Z");
    expect(rec?.payload.text).toBe("hi");
    expect(rec?.legacy).toBe(false);
  });

  it("maps an SSE tap durable frame (class / ts) to the SAME canonical shape", () => {
    const rec = normalizeRecord({
      seq: 3,
      class: "assistant_token",
      ts: "2026-01-01T00:00:00Z",
      payload: { text: "hi" },
      session_id: "sess-1",
    });
    expect(rec).not.toBeNull();
    expect(rec?.kind).toBe("assistant_token");
    expect(rec?.createdAt).toBe("2026-01-01T00:00:00Z");
    expect(rec?.sessionId).toBe("sess-1");
  });

  it("returns null for input with no usable kind", () => {
    expect(normalizeRecord({ seq: 1 })).toBeNull();
  });
});

describe("isSessionTurnClosing", () => {
  const base = (over: Partial<CanonicalRecord>): CanonicalRecord => ({
    seq: 1,
    kind: "done",
    createdAt: "",
    payload: {},
    nodeId: null,
    turnNo: null,
    sessionId: null,
    legacy: false,
    role: null,
    ...over,
  });

  it("closes on a plain done", () => {
    expect(isSessionTurnClosing(base({ kind: "done" }))).toBe(true);
  });
  it("does NOT close on a done that ended in a tool call (a round, not the turn)", () => {
    expect(
      isSessionTurnClosing(
        base({ kind: "done", payload: { stop_reason: "tool_use" } }),
      ),
    ).toBe(false);
  });
  it("closes on cancelled and on a fatal error", () => {
    expect(isSessionTurnClosing(base({ kind: "cancelled" }))).toBe(true);
    expect(isSessionTurnClosing(base({ kind: "error", payload: {} }))).toBe(
      true,
    );
  });
  it("does NOT close on a non-fatal error", () => {
    expect(
      isSessionTurnClosing(base({ kind: "error", payload: { fatal: false } })),
    ).toBe(false);
  });
  it("ignores a graph-node terminal and a delegated terminal", () => {
    expect(isSessionTurnClosing(base({ kind: "done", nodeId: "node-1" }))).toBe(
      false,
    );
    expect(
      isSessionTurnClosing(
        base({ kind: "done", payload: { delegated: true } }),
      ),
    ).toBe(false);
  });
});

describe("foldTranscriptItems", () => {
  const rec = (
    seq: number,
    kind: string,
    payload: Record<string, unknown>,
  ): CanonicalRecord => ({
    seq,
    kind,
    createdAt: `2026-01-01T00:00:0${seq}Z`,
    payload,
    nodeId: null,
    turnNo: null,
    sessionId: null,
    legacy: false,
    role: null,
  });

  it("pairs a tool call with its result IN PLACE (never orphaned at the end)", () => {
    const items = foldTranscriptItems([
      rec(1, "user_input", { text: "do it" }),
      rec(2, "tool_call", {
        id: "tc-1",
        name: "run_shell",
        arguments: { command: "ls" },
      }),
      rec(3, "assistant_token", { text: "checking" }),
      rec(4, "tool_result", {
        call_id: "tc-1",
        output: "file.txt",
        error: null,
      }),
      rec(5, "assistant_token", { text: "done" }),
    ]);
    // The tool item stays at its conversation position (index 1), between the
    // user message and the later prose - not pushed to the end.
    const toolIdx = items.findIndex((i) => i.kind === "tool");
    expect(toolIdx).toBe(1);
    const tool = items[toolIdx];
    expect(tool?.kind).toBe("tool");
    if (tool?.kind === "tool") {
      expect(tool.item.status).toBe("done");
      expect(tool.item.result).toBe("file.txt");
      expect(tool.item.isError).toBe(false);
    }
    // Prose merged in order around it.
    expect(items[items.length - 1]?.kind).toBe("assistant");
  });

  it("merges consecutive assistant_token records into one block", () => {
    const items = foldTranscriptItems([
      rec(1, "assistant_token", { text: "Hel" }),
      rec(2, "assistant_token", { text: "lo" }),
    ]);
    expect(items).toHaveLength(1);
    expect(items[0]?.kind).toBe("assistant");
    if (items[0]?.kind === "assistant") expect(items[0].text).toBe("Hello");
  });

  it("keeps an answer that follows a finished one as its own block", () => {
    const items = foldTranscriptItems([
      rec(1, "assistant_token", { text: "First." }),
      rec(2, "done", { stop_reason: "stop" }),
      rec(3, "assistant_token", { text: "Second." }),
      rec(4, "done", { stop_reason: "stop" }),
    ]);
    expect(items).toMatchObject([
      { kind: "assistant", text: "First.", turnNo: 0 },
      { kind: "assistant", text: "Second.", turnNo: 1 },
    ]);
  });

  it("renders a fatal error as a lifecycle divider with plain-language words", () => {
    const items = foldTranscriptItems([
      rec(1, "error", { code: "rate_limit", message: "slow down" }),
    ]);
    expect(items).toHaveLength(1);
    expect(items[0]?.kind).toBe("lifecycle");
    if (items[0]?.kind === "lifecycle") {
      expect(items[0].divider).toBe("error");
      expect(items[0].title).toContain("rate limiting");
    }
  });

  it("one failure is one row", () => {
    const items = foldTranscriptItems([
      rec(1, "error", { code: "network_error", message: "a" }),
      rec(2, "error", { code: null, message: "b" }),
    ]);
    expect(items).toHaveLength(1);
    expect(items[0]?.kind).toBe("lifecycle");
    if (items[0]?.kind === "lifecycle") {
      expect(items[0].divider).toBe("error");
      expect(items[0].detail).toBe("a");
    }
    const spaced = foldTranscriptItems([
      rec(1, "error", { code: "network_error", message: "a" }),
      rec(2, "user_input", { text: "hi" }),
      rec(3, "error", { code: "network_error", message: "b" }),
    ]);
    expect(
      spaced.filter((i) => i.kind === "lifecycle" && i.divider === "error"),
    ).toHaveLength(2);
  });
});

describe("streaming deltas are isolated from completedItems", () => {
  it("token deltas update liveParts WITHOUT changing the completedItems reference", () => {
    vi.useFakeTimers();
    try {
      const { wid, sid } = freshIds();
      const handle = getSessionStore(wid, sid);
      const before = handle.store.getState().completedItems;

      applyFrame(handle, {
        class: "part_start",
        session_id: sid,
        part_id: "p1",
        kind: "text",
      });
      applyFrame(handle, {
        class: "text_delta",
        session_id: sid,
        part_id: "p1",
        delta: "Hello",
      });
      vi.advanceTimersByTime(50); // the single coalesced flush

      const after = handle.store.getState();
      expect(after.liveParts).toHaveLength(1);
      expect(after.liveParts[0]?.text).toBe("Hello");
      // completedItems is the SAME reference: it only recomputes on durable records.
      expect(after.completedItems).toBe(before);
      expect(after.durableVersion).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("the SS_catchUp regression (zero stuck streaming parts)", () => {
  it("finalizes and clears ALL lingering live parts when catch-up delivers a turn-closing done", async () => {
    vi.useFakeTimers();
    try {
      const { wid, sid } = freshIds();
      const handle = getSessionStore(wid, sid);

      // A part was streaming when the connection dropped.
      applyFrame(handle, {
        class: "part_start",
        session_id: sid,
        part_id: "p1",
        kind: "text",
      });
      applyFrame(handle, {
        class: "text_delta",
        session_id: sid,
        part_id: "p1",
        delta: "partial",
      });
      vi.advanceTimersByTime(50);
      expect(handle.store.getState().liveParts).toHaveLength(1);

      // The turn finished during the disconnect; catch-up delivers its records.
      mockedGet.mockResolvedValue({
        items: [
          {
            seq: 1,
            kind: "done",
            created_at: "2026-01-01T00:00:00Z",
            payload: { stop_reason: "end_turn" },
          },
        ],
        total: 1,
      });
      await catchUpSession(handle);

      const state = handle.store.getState();
      // 0 stuck streaming parts: the lingering live part is gone.
      expect(state.liveParts).toHaveLength(0);
      // The durable done record is now part of the transcript.
      expect(state.totalRecords).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("a catch-up asked while one is in flight", () => {
  it("runs after it, from where it was asked", async () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    mockedGet.mockResolvedValue({ items: [], total: 0 });
    await Promise.all([
      catchUpSession(handle, 7),
      catchUpSession(handle, 9),
      catchUpSession(handle, 3),
    ]);
    expect(mockedGet.mock.calls.map(([path]) => path)).toEqual(
      [7, 3].map(
        (seq) => `/sessions/${sid}/messages?after_seq=${seq}&limit=1000`,
      ),
    );
  });
});

describe("real messages.jsonl mirror rows", () => {
  it("normalizeRecord drops assistant and tool mirror rows, keeps user rows", () => {
    // Assistant/tool mirror rows are ALWAYS represented chronologically by
    // seq-numbered records: keeping them would double the transcript.
    expect(
      normalizeRecord({
        role: "assistant",
        parts: [{ type: "text", text: "I will check." }],
      }),
    ).toBeNull();
    expect(
      normalizeRecord({
        role: "tool",
        parts: [{ type: "text", text: "pods listed" }],
      }),
    ).toBeNull();
    const user = normalizeRecord({
      role: "user",
      parts: [{ type: "text", text: "do it" }],
    });
    expect(user).not.toBeNull();
    expect(user?.legacy).toBe(true);
    expect(user?.role).toBe("user");
  });

  it("ignores duplicate mirror rows, keeps seq order, and appends un-persisted user rows at the tail", async () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    // A REAL mixed messages.jsonl page: user/assistant/tool mirror rows
    // interleaved with the seq-numbered durable records, plus an un-persisted
    // queued instruction at the end.
    mockedGet.mockResolvedValue({
      items: [
        {
          role: "user",
          parts: [{ type: "text", text: "Check the deploy status." }],
        },
        {
          seq: 1,
          kind: "user_input",
          created_at: "2026-01-01T00:00:00Z",
          payload: { text: "Check the deploy status." },
        },
        {
          role: "assistant",
          parts: [{ type: "text", text: "I will check." }],
        },
        {
          role: "tool",
          parts: [{ type: "text", text: "pods listed" }],
        },
        {
          seq: 2,
          kind: "tool_call",
          created_at: "2026-01-01T00:00:01Z",
          payload: {
            id: "tc-1",
            name: "run_shell",
            arguments: { command: "kubectl get pods" },
          },
        },
        {
          seq: 3,
          kind: "tool_result",
          created_at: "2026-01-01T00:00:02Z",
          payload: { call_id: "tc-1", output: "ok", error: null },
        },
        {
          seq: 4,
          kind: "assistant_token",
          created_at: "2026-01-01T00:00:03Z",
          payload: { text: "Three pods are running." },
        },
        {
          role: "user",
          parts: [{ type: "text", text: "Also check the worker node." }],
        },
      ],
      total: 8,
    });
    await seedSessionTail(handle);

    const items = handle.store.getState().completedItems;
    // 0 duplicates at the top: the assistant/tool mirrors are dropped and
    // the user mirror deduped against the seq-1 user_input record.
    expect(items.filter((i) => i.kind === "user")).toHaveLength(1);
    expect(items.filter((i) => i.kind === "legacy")).toHaveLength(1);
    // Chronological order is strict: seq 1 -> seq 2/3 -> seq 4 ...
    expect(items[0]?.kind).toBe("user");
    expect(items[1]?.kind).toBe("tool");
    expect(items[2]?.kind).toBe("assistant");
    // ... and the un-persisted queued instruction renders at the END, never
    // at the top.
    const last = items[items.length - 1];
    expect(last?.kind).toBe("legacy");
    if (last?.kind === "legacy") {
      expect(last.text).toBe("Also check the worker node.");
    }
  });
});

describe("older pages", () => {
  it("skips nothing when lines arrive between two pages", async () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    const line = (_: unknown, i: number) => ({
      seq: i + 1,
      kind: "user_input",
      created_at: "2026-01-01T00:00:00Z",
      payload: { text: `line ${i + 1}` },
    });
    const log = Array.from({ length: 600 }, line);
    mockedGet.mockImplementation(async (path: string) => readLog(log, path));
    await seedSessionTail(handle);

    log.push(...Array.from({ length: 650 }, line).slice(600));
    while (handle.store.getState().hasOlder) await loadEarlierRecords(handle);

    // 1 to 600 by paging; what arrived meanwhile comes by the stream.
    expect(handle.recordsBySeq.map((rec) => rec.seq)).toEqual(
      Array.from({ length: 600 }, (_, i) => i + 1),
    );
  });
});

describe("optimistic user messages", () => {
  it("appears immediately and reconciles when the durable user_input lands", async () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    mockedPost.mockResolvedValue({ dropped_attachments: null });

    const promise = sendOptimisticMessage(wid, sid, { text: "hello world" });
    // The row is inserted BEFORE the POST resolves: rendered in <16ms.
    expect(handle.store.getState().optimisticMessages).toHaveLength(1);
    expect(handle.store.getState().optimisticMessages[0]?.status).toBe(
      "sending",
    );
    await promise;

    // The durable user_input arrives and reconciles the row away.
    applyFrame(handle, {
      seq: 5,
      class: "user_input",
      session_id: sid,
      ts: "2026-01-01T00:00:00Z",
      payload: { text: "hello world" },
    });
    expect(handle.store.getState().optimisticMessages).toHaveLength(0);
  });

  it("surfaces Retry / Dismiss (status failed) when the POST rejects", async () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    mockedPost.mockRejectedValue(
      new ApiError({ status: 500, title: "boom", detail: "server said no" }),
    );

    await expect(
      sendOptimisticMessage(wid, sid, { text: "doomed" }),
    ).rejects.toBeDefined();
    const rows = handle.store.getState().optimisticMessages;
    expect(rows).toHaveLength(1);
    expect(rows[0]?.status).toBe("failed");
    expect(rows[0]?.errorMessage).toBeTruthy();
  });
});

// ---- the live-turn indicator state (R1A Task 1) ----------------------------

describe("syncSessionRow", () => {
  it("an active row confirms the turn and stands the optimistic flag down", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    // Start from an optimistic send so the flag is up before the row lands.
    handle.store.setState({
      turnActiveOptimistic: true,
      agentPhase: "thinking",
      turnStartedAt: "2026-01-01T00:00:00Z",
    });

    syncSessionRow(handle, {
      status: "running",
      turn_status: "running",
      turn_no: 3,
    });

    const s = handle.store.getState();
    expect(s.turnStatus).toBe("running");
    expect(s.sessionStatus).toBe("running");
    expect(s.turnNo).toBe(3);
    // Server confirmed: the optimistic flag is down, phase kept (row had none).
    expect(s.turnActiveOptimistic).toBe(false);
    expect(s.agentPhase).toBe("thinking");
    expect(s.turnStartedAt).toBe("2026-01-01T00:00:00Z");
  });

  it("an active row adopts the row's phase and start time", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    syncSessionRow(handle, {
      status: "running",
      turn_status: "running",
      agent_phase: "executing",
      turn_started_at: "2026-01-01T00:00:05Z",
      turn_no: 4,
    });
    const s = handle.store.getState();
    expect(s.agentPhase).toBe("executing");
    expect(s.turnStartedAt).toBe("2026-01-01T00:00:05Z");
    expect(s.turnNo).toBe(4);
  });

  it("an idle row that runs tool calls as jobs stays live", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    syncSessionRow(handle, {
      status: "running",
      turn_status: "idle",
      agent_phase: "executing",
    });
    expect(handle.store.getState().agentPhase).toBe("executing");

    // One of them waits for a person: nothing runs, the indicator goes.
    syncSessionRow(handle, {
      status: "running",
      turn_status: "idle",
      agent_phase: "waiting",
    });
    expect(handle.store.getState().agentPhase).toBeNull();
  });

  // A paused session keeps the phase on the row, for the resume.
  it.each(["ended", "paused"])(
    "a %s row is idle whatever phase it was left with",
    (status) => {
      const { wid, sid } = freshIds();
      const handle = getSessionStore(wid, sid);
      syncSessionRow(handle, {
        status,
        turn_status: "idle",
        agent_phase: "executing",
      });
      expect(handle.store.getState().agentPhase).toBeNull();
    },
  );

  it("an unknown agent_phase is ignored and the previous phase kept", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    handle.store.setState({ agentPhase: "responding" });
    syncSessionRow(handle, {
      status: "running",
      turn_status: "running",
      agent_phase: "nonsense",
    });
    expect(handle.store.getState().agentPhase).toBe("responding");
  });

  it("an idle row clears the whole live state and finalizes lingering parts", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    handle.store.setState({
      agentPhase: "thinking",
      turnStartedAt: "2026-01-01T00:00:00Z",
      turnActiveOptimistic: true,
      turnStatus: "running",
      liveParts: [
        {
          partId: "p1",
          kind: "text",
          text: "half a sentence",
          startedAt: "2026-01-01T00:00:00Z",
          state: "streaming",
        },
      ],
    });

    syncSessionRow(handle, { status: "running", turn_status: "idle" });

    const s = handle.store.getState();
    expect(s.agentPhase).toBeNull();
    expect(s.turnStartedAt).toBeNull();
    expect(s.turnActiveOptimistic).toBe(false);
    expect(s.turnStatus).toBe("idle");
    // The stuck streaming part is finalized away.
    expect(s.liveParts).toHaveLength(0);
  });

  it("an ended row clears the live state even if turn_status still reads running", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    handle.store.setState({ agentPhase: "responding", turnStatus: "running" });
    syncSessionRow(handle, { status: "ended", turn_status: "running" });
    const s = handle.store.getState();
    expect(s.agentPhase).toBeNull();
    expect(s.turnActiveOptimistic).toBe(false);
    expect(s.sessionStatus).toBe("ended");
  });

  it("a retrying row does too", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    syncSessionRow(handle, {
      status: "running",
      turn_status: "running",
      agent_phase: "retrying",
      retry_at: "2030-01-01T00:00:00Z",
      retry_reason: "rate_limit",
    });
    const retrying = handle.store.getState();
    expect(retrying.agentPhase).toBe("retrying");
    expect(retrying.retryAt).toBe("2030-01-01T00:00:00Z");
    expect(retrying.retryReason).toBe("rate_limit");

    syncSessionRow(handle, {
      status: "running",
      turn_status: "running",
      agent_phase: "thinking",
    });
    const next = handle.store.getState();
    expect(next.agentPhase).toBe("thinking");
    expect(next.retryAt).toBeNull();
    expect(next.retryReason).toBeNull();
  });

  it("an answered session that waits for its workspace is live without a turn", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    syncSessionRow(handle, {
      status: "running",
      turn_status: "idle",
      agent_phase: "retrying",
      retry_at: "2030-01-01T00:00:00Z",
      retry_reason: "machine_offline",
    });
    expect(handle.store.getState().agentPhase).toBe("retrying");
    expect(handle.store.getState().retryAt).toBe("2030-01-01T00:00:00Z");

    // The transcript may be read after the row.
    applyFrame(handle, {
      seq: 1,
      class: "user_input",
      ts: "2026-01-01T00:00:00Z",
      payload: { text: "go on" },
      session_id: sid,
    });
    expect(handle.store.getState().agentPhase).toBe("retrying");

    syncSessionRow(handle, {
      status: "paused",
      turn_status: "idle",
      agent_phase: "retrying",
    });
    expect(handle.store.getState().agentPhase).toBeNull();
  });

  it("a redundant row does not notify subscribers (no redundant renders)", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    syncSessionRow(handle, {
      status: "running",
      turn_status: "running",
      turn_no: 1,
    });
    let notifications = 0;
    const unsub = handle.store.subscribe(() => {
      notifications += 1;
    });
    // The exact same row again: nothing changed, nothing notified.
    syncSessionRow(handle, {
      status: "running",
      turn_status: "running",
      turn_no: 1,
    });
    expect(notifications).toBe(0);
    unsub();
  });
});

describe("class: phase delta frames", () => {
  it("updates agentPhase, promotes a null/idle turnStatus, and stamps start time", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    applyFrame(handle, { class: "phase", session_id: sid, phase: "executing" });
    const s = handle.store.getState();
    expect(s.agentPhase).toBe("executing");
    expect(s.turnStatus).toBe("running");
    expect(s.turnStartedAt).not.toBeNull();
  });

  it("keeps an already-running turnStatus as-is", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    handle.store.setState({ turnStatus: "claimable" });
    applyFrame(handle, {
      class: "phase",
      session_id: sid,
      phase: "responding",
    });
    expect(handle.store.getState().turnStatus).toBe("claimable");
    expect(handle.store.getState().agentPhase).toBe("responding");
  });

  it("ignores an unknown phase value", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    handle.store.setState({ agentPhase: "thinking" });
    applyFrame(handle, { class: "phase", session_id: sid, phase: "bogus" });
    expect(handle.store.getState().agentPhase).toBe("thinking");
  });

  it("fences a stale turn_no: a phase for an older turn is dropped", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    handle.store.setState({ turnNo: 5, agentPhase: null });
    applyFrame(handle, {
      class: "phase",
      session_id: sid,
      phase: "thinking",
      turn_no: 3,
    });
    // turn_no 3 < 5: stale, ignored.
    expect(handle.store.getState().agentPhase).toBeNull();
  });

  it("a retrying phase carries the time of the next try and the reason, and the next phase clears both", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    applyFrame(handle, {
      class: "phase",
      session_id: sid,
      phase: "retrying",
      turn_no: 1,
      retry_at: "2030-01-01T00:00:00Z",
      retry_reason: "rate_limit",
    });
    const retrying = handle.store.getState();
    expect(retrying.agentPhase).toBe("retrying");
    expect(retrying.retryAt).toBe("2030-01-01T00:00:00Z");
    expect(retrying.retryReason).toBe("rate_limit");

    applyFrame(handle, { class: "phase", session_id: sid, phase: "thinking" });
    const next = handle.store.getState();
    expect(next.agentPhase).toBe("thinking");
    expect(next.retryAt).toBeNull();
    expect(next.retryReason).toBeNull();
  });

  it("accepts a phase whose turn_no matches the current turn", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    handle.store.setState({ turnNo: 5 });
    applyFrame(handle, {
      class: "phase",
      session_id: sid,
      phase: "waiting",
      turn_no: 5,
    });
    expect(handle.store.getState().agentPhase).toBe("waiting");
    expect(handle.store.getState().turnNo).toBe(5);
  });
});

describe("sendOptimisticMessage marks the turn active immediately", () => {
  it("raises turnActiveOptimistic and a thinking phase before the POST resolves", async () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    mockedPost.mockResolvedValue({ dropped_attachments: null });

    const promise = sendOptimisticMessage(wid, sid, { text: "hello" });
    const s = handle.store.getState();
    expect(s.turnActiveOptimistic).toBe(true);
    expect(s.agentPhase).toBe("thinking");
    expect(s.turnStartedAt).not.toBeNull();
    await promise;
  });

  it("a failed send with nothing else in flight stands the indicator down", async () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    mockedPost.mockRejectedValue(new ApiError({ status: 500, title: "boom" }));
    await expect(
      sendOptimisticMessage(wid, sid, { text: "doomed" }),
    ).rejects.toBeDefined();
    const s = handle.store.getState();
    expect(s.turnActiveOptimistic).toBe(false);
    expect(s.agentPhase).toBeNull();
  });

  it("a failed send keeps the indicator up while the server still runs a turn", async () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    handle.store.setState({ turnStatus: "running" });
    mockedPost.mockRejectedValue(new ApiError({ status: 500, title: "boom" }));
    await expect(
      sendOptimisticMessage(wid, sid, { text: "steer mid-turn" }),
    ).rejects.toBeDefined();
    const s = handle.store.getState();
    // The server is still running the turn: the indicator must survive.
    expect(s.turnActiveOptimistic).toBe(true);
    expect(s.agentPhase).toBe("thinking");
  });
});

describe("a durable terminal record clears the indicator", () => {
  it("a turn-closing done sets turnStatus idle and clears the live state", () => {
    const { wid, sid } = freshIds();
    const handle = getSessionStore(wid, sid);
    handle.store.setState({
      agentPhase: "responding",
      turnStartedAt: "2026-01-01T00:00:00Z",
      turnActiveOptimistic: false,
      turnStatus: "running",
    });
    applyFrame(handle, {
      seq: 9,
      class: "done",
      session_id: sid,
      ts: "2026-01-01T00:01:00Z",
      payload: {},
    });
    const s = handle.store.getState();
    expect(s.turnStatus).toBe("idle");
    expect(s.agentPhase).toBeNull();
    expect(s.turnStartedAt).toBeNull();
    expect(s.turnActiveOptimistic).toBe(false);
  });
});

describe("failureWords", () => {
  it("words a turn that ended because its workspace could not be reached", () => {
    expect(failureWords("machine_offline")?.what).toContain("machine");
    expect(failureWords("workspace_unreachable")?.what).toContain("workspace");
  });
});

describe("a delta frame that two streams carry", () => {
  it("adds its text once", () => {
    vi.useFakeTimers();
    try {
      const { wid, sid } = freshIds();
      const handle = getSessionStore(wid, sid);
      const frame = (frame_id: string, delta: string) => ({
        class: "text_delta",
        session_id: sid,
        part_id: "p1",
        kind: "text",
        delta,
        frame_id,
      });
      for (const one of [
        frame("f1", "Hel"),
        frame("f1", "Hel"),
        frame("f2", "lo"),
      ]) {
        applyFrame(handle, one);
      }
      vi.advanceTimersByTime(60);
      expect(handle.store.getState().liveParts[0]?.text).toBe("Hello");
    } finally {
      vi.useRealTimers();
    }
  });
});
