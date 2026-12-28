import type { SessionTreeRow } from "@/api/types";

/** What a session started in another workspace: one session, or many as one. */
export interface TreeLink {
  id: string;
  workspaceId: string;
  workspaceName: string;
  rows: SessionTreeRow[];
}

// More links than this from one session to one workspace become one.
const LINKS_BEFORE_FOLD = 3;

// The sessions of one workspace. One that was started from elsewhere is a top
// row that says from where, whatever else of its family is in the answer.
export function ofWorkspace(
  items: readonly SessionTreeRow[],
  workspaceId: string,
): SessionTreeRow[] {
  const byId = new Map(items.map((row) => [row.session_id, row]));
  return items
    .filter((row) => row.workspace_id === workspaceId)
    .map((row) => {
      const parent = byId.get(row.parent_session_id ?? "");
      return parent == null || parent.workspace_id === workspaceId
        ? row
        : {
            ...row,
            parent_name: parent.name ?? parent.session_id,
            parent_workspace_id: parent.workspace_id,
            parent_workspace_name: parent.workspace_name,
          };
    });
}

// The links down from the sessions of one workspace, by the session that
// started them. What is below a link belongs to the other workspace's list.
export function linksFrom(
  items: readonly SessionTreeRow[],
  workspaceId: string,
): Record<string, TreeLink[]> {
  const byId = new Map(items.map((row) => [row.session_id, row]));
  const groups = new Map<string, SessionTreeRow[]>();
  for (const row of items) {
    const parent = byId.get(row.parent_session_id ?? "");
    if (parent?.workspace_id !== workspaceId) continue;
    if (row.workspace_id === workspaceId) continue;
    const key = `${parent.session_id} ${row.workspace_id}`;
    groups.set(key, [...(groups.get(key) ?? []), row]);
  }
  const links: Record<string, TreeLink[]> = {};
  for (const [key, rows] of groups) {
    const [first] = rows;
    const from = first?.parent_session_id;
    if (first == null || from == null) continue;
    const link = (id: string, of: SessionTreeRow[]): TreeLink => ({
      id,
      workspaceId: first.workspace_id,
      workspaceName: first.workspace_name,
      rows: of,
    });
    links[from] = [
      ...(links[from] ?? []),
      ...(rows.length > LINKS_BEFORE_FOLD
        ? [link(`link:${key}`, rows)]
        : rows.map((row) => link(`link:${row.session_id}`, [row]))),
    ];
  }
  return links;
}

// "Reading room · 5 working". A fold also says how many sessions it links to;
// working and needs-you count everything below them too.
export function linkText(link: TreeLink): string {
  let working = 0;
  let waiting = 0;
  for (const row of link.rows) {
    working += row.below.running + (row.session_state === "running" ? 1 : 0);
    waiting += row.below.needs_person + (row.needs_person ? 1 : 0);
  }
  const counts = [
    link.rows.length > 1 ? `${link.rows.length} sessions` : "",
    working > 0 ? `${working} working` : "",
    waiting > 0 ? `${waiting} ${waiting === 1 ? "needs" : "need"} you` : "",
  ]
    .filter(Boolean)
    .join(", ");
  if (link.rows.length > 1) return counts;
  return counts ? `${link.workspaceName} · ${counts}` : link.workspaceName;
}
