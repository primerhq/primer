import type { SessionTreeRow } from "@/api/types";

// A row of the session tree, idle and with nothing below unless said otherwise.
export function treeRow(
  id: string,
  over: Partial<SessionTreeRow> = {},
): SessionTreeRow {
  return {
    session_id: id,
    name: id,
    workspace_id: "ws-alpha",
    workspace_name: "Alpha project",
    parent_session_id: null,
    depth: 0,
    status: "waiting",
    session_state: "waiting",
    needs_person: false,
    deletable: true,
    last_activity_at: "2026-01-02T00:00:00Z",
    below: { total: 0, running: 0, needs_person: 0 },
    ...over,
  };
}
