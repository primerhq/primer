import { describe, expect, it, vi } from "vitest";
import { act, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { queryKeys } from "@/api/query-client";
import { TooltipProvider } from "@/components/ui";
import { ContextLine } from "./ContextLine";
import type { SessionRow } from "./SessionHeader";
import { applyFrame, getSessionStore, SessionContext } from "./session-store";

const row = (used: number, over: Record<string, unknown> = {}) =>
  ({
    id: "sess-1",
    binding: { kind: "agent", agent_id: "agent-1" },
    usage: { last_input_tokens: used },
    context_length: 262_000,
    soft_compaction_at: 203_000,
    compaction_at: 229_000,
    ...over,
  }) as unknown as SessionRow;

const client = new QueryClient();

const line = (session: SessionRow) => (
  <QueryClientProvider client={client}>
    <SessionContext.Provider value={{ wid: "ws-1", sid: "sess-1" }}>
      <TooltipProvider>
        <ContextLine session={session} />
      </TooltipProvider>
    </SessionContext.Provider>
  </QueryClientProvider>
);

describe("ContextLine", () => {
  it("is a meter that changes colour past the first mark", () => {
    const { rerender } = render(line(row(162_000)));
    const meter = screen.getByRole("meter", { name: "Context used" });
    expect(meter).toHaveAttribute(
      "aria-valuetext",
      "62%, 162K of 262K tokens. Tidy up from 203K, summary from 229K.",
    );
    expect(meter.querySelector('[data-over="true"]')).toBeNull();

    rerender(line(row(210_000)));
    expect(meter.querySelector('[data-over="true"]')).toHaveClass(
      "bg-attention",
    );
  });

  it("reads the row again after the session's own calls inside a turn", () => {
    const reread = vi.spyOn(client, "invalidateQueries");
    render(line(row(210_000)));
    expect(reread).not.toHaveBeenCalled();

    const done = (seq: number, payload: Record<string, unknown>) =>
      act(() =>
        applyFrame(getSessionStore("ws-1", "sess-1"), {
          session_id: "sess-1",
          seq,
          kind: "done",
          payload,
        }),
      );
    done(7, { stop_reason: "tool_use" });
    done(8, { stop_reason: "tool_use", delegated: true });
    done(9, { stop_reason: "stop" });
    expect(reread).toHaveBeenCalledExactlyOnceWith({
      queryKey: queryKeys.session("sess-1"),
    });
  });

  it("draws nothing for a graph session", () => {
    const graph = row(162_000, {
      binding: { kind: "graph", graph_id: "graph-1" },
    });
    const { container } = render(line(graph));
    expect(container).toBeEmptyDOMElement();
  });
});
