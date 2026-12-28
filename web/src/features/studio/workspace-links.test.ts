import { describe, expect, it } from "vitest";
import type { SessionTreeRow } from "@/api/types";
import { treeRow } from "@/test/session-tree";
import { linkText, linksFrom, ofWorkspace } from "./workspace-links";

// The family: "a" of ws-alpha started "b" in ws-beta, and "b" started "c" in
// ws-beta and "d" in ws-alpha.
const items = [
  treeRow("a"),
  treeRow("b", {
    parent_session_id: "a",
    workspace_id: "ws-beta",
    workspace_name: "Beta project",
  }),
  treeRow("c", { parent_session_id: "b", workspace_id: "ws-beta" }),
  treeRow("d", { parent_session_id: "b" }),
];

describe("ofWorkspace", () => {
  it("keeps the workspace's sessions and names each starter outside it", () => {
    const rows = ofWorkspace(items, "ws-alpha");
    expect(rows.map((row) => row.session_id)).toEqual(["a", "d"]);
    const a = rows[0];
    const d = rows[1];
    expect(a?.parent_workspace_id).toBeUndefined();
    expect(d?.parent_name).toBe("b");
    expect(d?.parent_workspace_id).toBe("ws-beta");
    expect(d?.parent_workspace_name).toBe("Beta project");
  });

  it("leaves the family's own rows of the other workspace untouched", () => {
    const rows = ofWorkspace(items, "ws-beta");
    expect(rows.map((row) => row.session_id)).toEqual(["b", "c"]);
    const [b, c] = rows;
    expect(b?.parent_name).toBe("a");
    expect(b?.parent_workspace_id).toBe("ws-alpha");
    // "c" keeps exactly the row it came in as.
    expect(c).toEqual(items[2]);
  });
});

describe("linksFrom", () => {
  it("links one session down to the other workspace, never what is below it", () => {
    expect(linksFrom(items, "ws-alpha")).toEqual({
      a: [
        {
          id: "link:b",
          workspaceId: "ws-beta",
          workspaceName: "Beta project",
          rows: [
            expect.objectContaining({ session_id: "b" }) as SessionTreeRow,
          ],
        },
      ],
    });
  });

  it("leaves the other workspace's own sessions unlinked", () => {
    expect(linksFrom(items, "ws-beta")).toEqual({
      b: [
        {
          id: "link:d",
          workspaceId: "ws-alpha",
          workspaceName: "Alpha project",
          rows: [items[3]],
        },
      ],
    });
  });

  it("stays one link per session up to three, and folds four into one", () => {
    const one = treeRow("s1", {
      parent_session_id: "a",
      workspace_id: "ws-beta",
    });
    const two = treeRow("s2", {
      parent_session_id: "a",
      workspace_id: "ws-beta",
    });
    const three = treeRow("s3", {
      parent_session_id: "a",
      workspace_id: "ws-beta",
    });
    expect(linksFrom([treeRow("a"), one, two, three], "ws-alpha")).toEqual({
      a: [
        {
          id: "link:s1",
          workspaceId: "ws-beta",
          workspaceName: "Alpha project",
          rows: [one],
        },
        {
          id: "link:s2",
          workspaceId: "ws-beta",
          workspaceName: "Alpha project",
          rows: [two],
        },
        {
          id: "link:s3",
          workspaceId: "ws-beta",
          workspaceName: "Alpha project",
          rows: [three],
        },
      ],
    });

    const four = treeRow("s4", {
      parent_session_id: "a",
      workspace_id: "ws-beta",
    });
    const folded = linksFrom([treeRow("a"), one, two, three, four], "ws-alpha");
    expect(folded.a).toHaveLength(1);
    const [fold] = folded.a ?? [];
    expect(fold?.rows.map((row) => row.session_id)).toEqual([
      "s1",
      "s2",
      "s3",
      "s4",
    ]);
  });
});

describe("linkText", () => {
  it("counts working and needs you of the linked sessions and all below them", () => {
    const running = treeRow("b", {
      workspace_id: "ws-beta",
      workspace_name: "Beta project",
      session_state: "running",
      below: { total: 6, running: 5, needs_person: 1 },
    });
    expect(
      linkText({
        id: "link:b",
        workspaceId: "ws-beta",
        workspaceName: "Beta project",
        rows: [running],
      }),
    ).toBe("Beta project · 6 working, 1 needs you");
  });

  it("counts the fold's own sessions, never what is below one", () => {
    const first = treeRow("b", {
      workspace_id: "ws-beta",
      workspace_name: "Beta project",
      below: { total: 6, running: 0, needs_person: 0 },
    });
    const rest = ["c", "d", "e"].map((id) =>
      treeRow(id, { workspace_id: "ws-beta" }),
    );
    expect(
      linkText({
        id: "link:fold",
        workspaceId: "ws-beta",
        workspaceName: "Beta project",
        rows: [first, ...rest],
      }),
    ).toBe("4 sessions");
  });

  it("names the workspace alone when nothing runs and no one waits", () => {
    const idle = treeRow("b", {
      workspace_id: "ws-beta",
      workspace_name: "Beta project",
    });
    expect(
      linkText({
        id: "link:b",
        workspaceId: "ws-beta",
        workspaceName: "Beta project",
        rows: [idle],
      }),
    ).toBe("Beta project");

    const idle2 = treeRow("c", { workspace_id: "ws-beta" });
    const idle3 = treeRow("d", { workspace_id: "ws-beta" });
    const idle4 = treeRow("e", { workspace_id: "ws-beta" });
    expect(
      linkText({
        id: "link:fold",
        workspaceId: "ws-beta",
        workspaceName: "Beta project",
        rows: [idle, idle2, idle3, idle4],
      }),
    ).toBe("4 sessions");
  });
});
