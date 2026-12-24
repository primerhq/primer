import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ApiError, apiGet, apiPut } from "@/api/client";
import { ApprovalsPage } from "./ApprovalsPage";
import { renderPage, type Full, type Schemas } from "../shared/save-test-kit";

vi.mock("@/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/client")>()),
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
}));

// A shipped-style gate: switched off, and only admins may decide it.
const POLICY: Full<Schemas["ToolApprovalPolicy"]> = {
  id: "pol-full",
  toolset_id: "workspaces",
  tool_name: "delete_workspace",
  enabled: false,
  approval: { type: "policy", policy: "package primer.approval" },
  timeout_seconds: 90,
  approvers: { kind: "roles", roles: ["admin"], users: ["user-1"] },
  preview_args: ["id"],
};

let stored: () => Promise<unknown>;

beforeEach(() => {
  vi.clearAllMocks();
  stored = async () => POLICY;
  vi.mocked(apiGet).mockImplementation(async (path: string) => {
    if (path === "/tool_approval_policies/pol-full") return stored();
    if (path.startsWith("/tool_approval_policies")) {
      return { items: [POLICY], total: 1 };
    }
    return { items: [], total: 0 };
  });
  vi.mocked(apiPut).mockResolvedValue(POLICY);
});

async function open() {
  renderPage(<ApprovalsPage />, "approvals", "/platform/approvals");
  await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
  return screen.findByDisplayValue("delete_workspace");
}

const save = () =>
  userEvent.click(screen.getByRole("button", { name: /save changes/i }));
const flip = () =>
  userEvent.click(screen.getByRole("switch", { name: "Enabled" }));

async function sentBody() {
  await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
  const [path, body] = vi.mocked(apiPut).mock.calls[0] ?? [];
  expect(path).toBe("/tool_approval_policies/pol-full");
  return body;
}

describe("saving an approval policy keeps every setting", () => {
  it("sends the row as it was when nothing changed", async () => {
    await open();
    await save();
    expect(await sentBody()).toEqual(POLICY);
  });

  it("keeps who may decide, the timeout and the preview when the gate is switched on", async () => {
    await open();
    await flip();
    await save();
    expect(await sentBody()).toEqual({ ...POLICY, enabled: true });
  });

  it("drops the old kind's settings when the approval type changes", async () => {
    await open();
    await userEvent.click(
      screen.getByRole("combobox", { name: "Approval type" }),
    );
    await userEvent.click(
      await screen.findByRole("option", { name: "Required (always ask)" }),
    );
    await save();
    expect(await sentBody()).toEqual({
      ...POLICY,
      approval: { type: "required" },
    });
  });

  it("keeps the edit on screen when the save is refused", async () => {
    vi.mocked(apiPut).mockRejectedValue(
      new ApiError({ status: 409, title: "Conflict", detail: "Managed row" }),
    );
    await open();
    await flip();
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent("Managed row");
    expect(screen.getByRole("switch", { name: "Enabled" })).toBeChecked();
  });

  it("never mixes an edit into a gate that became another kind", async () => {
    await open();
    await userEvent.type(
      screen.getByDisplayValue("package primer.approval"),
      ".strict",
    );
    stored = async () => ({ ...POLICY, approval: { type: "required" } });
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent(/another kind/i);
    await save();
    expect(apiPut).not.toHaveBeenCalled();
    expect(
      screen.getByDisplayValue("package primer.approval.strict"),
    ).toBeInTheDocument();
  });

  it("says who-may-decide changed underneath instead of overwriting it", async () => {
    await open();
    await flip();
    stored = async () => ({
      ...POLICY,
      approvers: { kind: "users", roles: [], users: ["user-2"] },
    });
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /changed since/i,
    );
    expect(apiPut).not.toHaveBeenCalled();
  });
});
