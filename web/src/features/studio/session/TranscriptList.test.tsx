// The transcript's row identity: every open gate is its own row (keyed on
// the gate's identity, not its tool_call_id), the virtualizer keys each row
// on that same identity, and answering one card never hands the next card
// the state of the row that was answered.
import { describe, expect, it, vi, beforeEach } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { TranscriptList, gateIdentity, rowKey } from "./TranscriptList";
import type { GateInfo } from "./GateCard";
import { apiGet, apiPost } from "@/api/client";
import { getSessionStore, SessionContext } from "./session-store";
import type { TranscriptItem } from "./session-store";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiPost: vi.fn(), apiGet: vi.fn() };
});

const mockedPost = vi.mocked(apiPost);
const mockedGet = vi.mocked(apiGet);

// A fresh (wid, sid) per test so the module-level store registry never leaks.
let n = 0;
function freshIds(): { wid: string; sid: string } {
  n += 1;
  return { wid: `ws-${n}`, sid: `sess-${n}` };
}

function toolItem(id: string, seq: number): TranscriptItem {
  return {
    kind: "tool",
    item: {
      id,
      name: "delete_workspace",
      args: { id: `ws-${seq}` },
      result: null,
      isError: false,
      status: "running",
      startedAt: "2026-12-24T10:00:00Z",
      completedAt: null,
      seq,
    },
  };
}

function approvalGate(over: Partial<GateInfo> = {}): GateInfo {
  return {
    kind: "approval",
    tool_call_id: "tc-shared",
    gate_id: "g-1",
    event_key: "tool_approval:sess:tc-shared",
    tool_name: "delete_workspace",
    arguments: { id: "ws-1" },
    ...over,
  } as GateInfo;
}

function seedStore(wid: string, sid: string) {
  getSessionStore(wid, sid).store.setState({
    completedItems: [toolItem("tc-shared", 1)],
    optimisticMessages: [],
  });
}

// The harness lives at module level: React treats a component defined inside
// a test as a new type on every render, which would remount the whole subtree
// and defeat the very row identity this file tests.
function ListHarness({
  wid,
  sid,
  gates,
}: {
  wid: string;
  sid: string;
  gates: GateInfo[];
}) {
  return (
    <SessionContext.Provider value={{ wid, sid }}>
      <TranscriptList
        gates={gates}
        canDecide
        hasOlder={false}
        onLoadEarlier={() => undefined}
        onGateResolved={() => undefined}
      />
    </SessionContext.Provider>
  );
}

function renderList(wid: string, sid: string, gates: GateInfo[]) {
  seedStore(wid, sid);
  // A gate card's browser button reads the address and the browser state.
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ListHarness wid={wid} sid={sid} gates={gates} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("gate identity and row keys", () => {
  it("identifies a gate by its own id, else its wake key, else its call id", () => {
    expect(gateIdentity(approvalGate({ gate_id: "g-1" }))).toBe("g-1");
    expect(
      gateIdentity(approvalGate({ gate_id: null, event_key: "ek-1" })),
    ).toBe("ek-1");
    expect(gateIdentity(approvalGate({ gate_id: null, event_key: null }))).toBe(
      "tcid:tc-shared",
    );
  });

  it("keys rows on the row's own identity, stable across list changes", () => {
    expect(rowKey({ kind: "load-earlier" }, 0)).toBe("row:load-earlier");
    expect(rowKey({ kind: "streaming" }, 1)).toBe("row:streaming");
    expect(rowKey({ kind: "optimistic", clientId: "c-1" }, 2)).toBe(
      "optimistic:c-1",
    );
    expect(rowKey({ kind: "item", item: toolItem("tc-x", 3) }, 3)).toBe(
      "item:tool:3",
    );
  });
});

describe("TranscriptList gate rows", () => {
  beforeEach(() => {
    mockedPost.mockReset();
    mockedGet.mockReset();
    // No browser running: the cards carry no browser button.
    mockedGet.mockResolvedValue({ running: false, may_control: false });
  });

  it("shows BOTH cards when two gates repeat one tool_call_id", () => {
    const { wid, sid } = freshIds();
    renderList(wid, sid, [
      approvalGate({ gate_id: "g-1" }),
      approvalGate({ gate_id: "g-2", tool_name: "delete_workspace" }),
    ]);
    // One card per gate, even though both carry the same tool_call_id.
    expect(screen.getAllByTestId("gate-card")).toHaveLength(2);
  });

  it("answers go to the gate each card belongs to", async () => {
    mockedPost.mockResolvedValue({});
    const { wid, sid } = freshIds();
    renderList(wid, sid, [
      approvalGate({ gate_id: "g-1", arguments: { id: "ws-1" } }),
      approvalGate({ gate_id: "g-2", arguments: { id: "ws-2" } }),
    ]);
    const cards = screen.getAllByTestId("gate-card") as [
      HTMLElement,
      HTMLElement,
    ];
    // The second card is the second gate: its answer names g-2.
    const secondApprove = within(cards[1]).getByTestId("approve-button");
    await userEvent.click(secondApprove);
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        `/sessions/${sid}/tool_approval/respond`,
        expect.objectContaining({ gate_id: "g-2" }),
      ),
    );
  });
});

describe("TranscriptList row identity (the state-bleed fix)", () => {
  beforeEach(() => {
    mockedPost.mockReset();
  });

  it("after the first card is answered, the next card shows its buttons, not 'Approved'", async () => {
    mockedPost.mockResolvedValue({});
    const { wid, sid } = freshIds();
    seedStore(wid, sid);
    const first = approvalGate({ gate_id: "g-1" });
    const second = approvalGate({ gate_id: "g-2" });

    const { rerender } = render(
      <ListHarness wid={wid} sid={sid} gates={[first, second]} />,
    );
    const cards = screen.getAllByTestId("gate-card") as [
      HTMLElement,
      HTMLElement,
    ];
    expect(cards).toHaveLength(2);

    // Answer the FIRST card.
    await userEvent.click(within(cards[0]).getByTestId("approve-button"));
    await waitFor(() =>
      expect(screen.getByTestId("gate-resolved")).toBeInTheDocument(),
    );

    // The list refreshes without the answered gate. The remaining card must
    // still show its own buttons: the row that answered must not hand its
    // "Approved" state to the row that took its place.
    rerender(<ListHarness wid={wid} sid={sid} gates={[second]} />);
    await waitFor(() =>
      expect(screen.queryAllByTestId("gate-card")).toHaveLength(1),
    );
    const remaining = screen.getByTestId("gate-card");
    expect(remaining).toBeInTheDocument();
    expect(within(remaining).queryByTestId("approve-button")).not.toBeNull();
    expect(screen.queryByTestId("gate-resolved")).toBeNull();
    expect(screen.queryByText("Approved")).toBeNull();
  });
});

describe("TranscriptList auto-follow", () => {
  it("stops when the reader scrolls up, not when the content grows", () => {
    const { wid, sid } = freshIds();
    renderList(wid, sid, []);
    const list = screen.getByTestId("transcript-scroll");
    const scroll = (scrollHeight: number, scrollTop: number) => {
      for (const [key, value] of Object.entries({
        clientHeight: 400,
        scrollHeight,
        scrollTop,
      }))
        Object.defineProperty(list, key, {
          value,
          configurable: true,
          writable: true,
        });
      fireEvent.scroll(list);
      return screen.queryByRole("button", { name: "Jump to latest" });
    };
    expect(scroll(1000, 600)).toBeNull();
    expect(scroll(1170, 600)).toBeNull();
    expect(scroll(1170, 500)).not.toBeNull();
    expect(scroll(1170, 770)).toBeNull();
  });
});
