import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  applyFrame,
  catchUpSession,
  foldTranscriptItems,
  getSessionStore,
  isSessionTurnClosing,
  normalizeRecord,
  seedSessionTail,
  sendOptimisticMessage,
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
