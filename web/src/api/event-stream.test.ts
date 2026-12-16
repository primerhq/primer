import { QueryClient } from "@tanstack/react-query";
import { invalidateQueriesForEvent } from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";

function freshClient(): QueryClient {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

function invalidated(qc: QueryClient, key: readonly unknown[]): boolean {
  return qc.getQueryState(key)?.isInvalidated === true;
}

describe("invalidateQueriesForEvent", () => {
  test("session.* invalidates sessions, the session and its waits", () => {
    const qc = freshClient();
    qc.setQueryData(queryKeys.allSessions, []);
    qc.setQueryData(queryKeys.sessions("w1"), []);
    qc.setQueryData(queryKeys.session("s1"), {});
    qc.setQueryData(queryKeys.sessionWaits("s1"), []);
    invalidateQueriesForEvent(qc, {
      id: 1,
      event_type: "session.ended",
      workspace_id: "w1",
      session_id: "s1",
    });
    expect(invalidated(qc, queryKeys.allSessions)).toBe(true);
    expect(invalidated(qc, queryKeys.sessions("w1"))).toBe(true);
    expect(invalidated(qc, queryKeys.session("s1"))).toBe(true);
    expect(invalidated(qc, queryKeys.sessionWaits("s1"))).toBe(true);
  });

  test("approval.* invalidates pending yields, gates, approvals and sessions", () => {
    const qc = freshClient();
    qc.setQueryData(queryKeys.pendingYields, []);
    qc.setQueryData(queryKeys.sessionGates("w1", "s1"), []);
    qc.setQueryData(queryKeys.approvals, []);
    qc.setQueryData(queryKeys.allSessions, []);
    invalidateQueriesForEvent(qc, {
      id: 2,
      event_type: "approval.requested",
      workspace_id: "w1",
      session_id: "s1",
    });
    expect(invalidated(qc, queryKeys.pendingYields)).toBe(true);
    expect(invalidated(qc, queryKeys.sessionGates("w1", "s1"))).toBe(true);
    expect(invalidated(qc, queryKeys.approvals)).toBe(true);
    expect(invalidated(qc, queryKeys.allSessions)).toBe(true);
  });

  test("workspace.file_changed invalidates only the files tree", () => {
    const qc = freshClient();
    qc.setQueryData(queryKeys.filesTree("w1", "/"), []);
    qc.setQueryData(queryKeys.workspaces, []);
    invalidateQueriesForEvent(qc, {
      id: 3,
      event_type: "workspace.file_changed",
      workspace_id: "w1",
    });
    expect(invalidated(qc, queryKeys.filesTree("w1", "/"))).toBe(true);
    expect(invalidated(qc, queryKeys.workspaces)).toBe(false);
  });

  test("workspace.* invalidates workspaces and that workspace's access", () => {
    const qc = freshClient();
    qc.setQueryData(queryKeys.workspaces, []);
    qc.setQueryData(queryKeys.workspaceAccess("w1"), {});
    invalidateQueriesForEvent(qc, {
      id: 4,
      event_type: "workspace.updated",
      workspace_id: "w1",
    });
    expect(invalidated(qc, queryKeys.workspaces)).toBe(true);
    expect(invalidated(qc, queryKeys.workspaceAccess("w1"))).toBe(true);
  });

  test("agent.* and toolset.* and provider.* map to their lists", () => {
    const qc = freshClient();
    qc.setQueryData(queryKeys.agents, []);
    qc.setQueryData(queryKeys.toolsets, []);
    qc.setQueryData(queryKeys.tools, []);
    qc.setQueryData(queryKeys.providers, []);
    qc.setQueryData(queryKeys.profiles, []);
    invalidateQueriesForEvent(qc, { id: 5, event_type: "agent.created" });
    invalidateQueriesForEvent(qc, { id: 6, event_type: "toolset.updated" });
    invalidateQueriesForEvent(qc, {
      id: 7,
      event_type: "llm_provider.created",
    });
    invalidateQueriesForEvent(qc, {
      id: 8,
      event_type: "model_profile.updated",
    });
    expect(invalidated(qc, queryKeys.agents)).toBe(true);
    expect(invalidated(qc, queryKeys.toolsets)).toBe(true);
    expect(invalidated(qc, queryKeys.tools)).toBe(true);
    expect(invalidated(qc, queryKeys.providers)).toBe(true);
    expect(invalidated(qc, queryKeys.profiles)).toBe(true);
  });

  test("graph.node_entered also refreshes the session", () => {
    const qc = freshClient();
    qc.setQueryData(queryKeys.graphs, []);
    qc.setQueryData(queryKeys.session("s1"), {});
    invalidateQueriesForEvent(qc, {
      id: 9,
      event_type: "graph.node_entered",
      session_id: "s1",
    });
    expect(invalidated(qc, queryKeys.graphs)).toBe(true);
    expect(invalidated(qc, queryKeys.session("s1"))).toBe(true);
  });

  test("canvas.* invalidates the canvas of its session", () => {
    const qc = freshClient();
    qc.setQueryData(["canvas", "s1"], {});
    invalidateQueriesForEvent(qc, {
      id: 10,
      event_type: "canvas.event",
      session_id: "s1",
    });
    expect(invalidated(qc, ["canvas", "s1"])).toBe(true);
  });

  test("unmapped event types invalidate nothing", () => {
    const qc = freshClient();
    qc.setQueryData(queryKeys.agents, []);
    invalidateQueriesForEvent(qc, { id: 11, event_type: "llm.called" });
    expect(invalidated(qc, queryKeys.agents)).toBe(false);
  });
});
