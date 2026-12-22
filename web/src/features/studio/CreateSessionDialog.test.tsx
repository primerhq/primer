import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CreateSessionDialog } from "./CreateSessionDialog";
import { apiGet, apiPost } from "@/api/client";
import { useDialogStore } from "@/lib/ui-stores";
import { usePreferences } from "@/stores/preferences";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
    apiPost: vi.fn(),
  };
});

vi.mock("./use-workspaces", () => ({
  useWorkspaces: () => ({
    data: { items: [{ id: "ws-1", name: "Workspace" }] },
  }),
}));

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);

function renderDialog() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CreateSessionDialog />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function openRunsAs(user: ReturnType<typeof userEvent.setup>) {
  const trigger = await screen.findByRole("combobox", { name: "Runs as" });
  await user.click(trigger);
  await screen.findByRole("listbox");
}

beforeEach(() => {
  mockedGet.mockReset();
  mockedPost.mockReset();
  mockedGet.mockImplementation(async (path: string) => {
    if (path.startsWith("/agents")) {
      return {
        items: [
          {
            id: "primer",
            name: "primer",
            description: "Primary agent description",
          },
          {
            id: "reviewer",
            name: "reviewer",
            description: "Review pull requests carefully",
          },
        ],
      };
    }
    if (path.startsWith("/graphs")) {
      return {
        items: [
          {
            id: "graph-1",
            name: "graph-reviewer",
            description: "Graph description",
          },
        ],
      };
    }
    return { items: [] };
  });
  mockedPost.mockResolvedValue({ id: "session-1" } as never);
  useDialogStore.setState({
    sessionDialogOpen: true,
    workspaceDialogOpen: false,
  });
  usePreferences.setState({ activeWorkspaceId: "ws-1" });
});

describe("CreateSessionDialog binding picker", () => {
  it("shows concise names in options without descriptions before hover", async () => {
    const user = userEvent.setup();
    renderDialog();
    await openRunsAs(user);

    expect(screen.getByRole("option", { name: "primer" })).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "reviewer" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "graph-reviewer" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Review pull requests carefully")).toBeNull();
    expect(screen.queryByText("Graph description")).toBeNull();
  });

  it("reveals the full description only in a hover tooltip", async () => {
    const user = userEvent.setup();
    renderDialog();
    await openRunsAs(user);

    await user.hover(screen.getByRole("option", { name: "reviewer" }));
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Review pull requests carefully");
  });

  it("submits the selected agent binding", async () => {
    const user = userEvent.setup();
    renderDialog();
    await openRunsAs(user);
    await user.click(screen.getByRole("option", { name: "reviewer" }));
    await user.click(screen.getByRole("button", { name: "Create session" }));

    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith("/workspaces/ws-1/sessions", {
        binding: { kind: "agent", agent_id: "reviewer" },
        name: null,
        initial_instructions: null,
        auto_start: false,
        report_back: false,
      }),
    );
  });

  it("submits a null binding for the system default agent", async () => {
    const user = userEvent.setup();
    renderDialog();
    await user.click(screen.getByRole("button", { name: "Create session" }));

    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith("/workspaces/ws-1/sessions", {
        binding: null,
        name: null,
        initial_instructions: null,
        auto_start: false,
        report_back: false,
      }),
    );
  });

  it("auto starts with an initial message when Start paused is unchecked", async () => {
    const user = userEvent.setup();
    renderDialog();
    await user.type(
      screen.getByLabelText("Initial message"),
      "Review the current change",
    );

    expect(
      screen.getByRole("checkbox", { name: "Start paused" }),
    ).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "Create session" }));

    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith("/workspaces/ws-1/sessions", {
        binding: null,
        name: null,
        initial_instructions: "Review the current change",
        auto_start: true,
        report_back: false,
      }),
    );
  });

  it("creates a paused session with an initial message", async () => {
    const user = userEvent.setup();
    renderDialog();
    await user.type(
      screen.getByLabelText("Initial message"),
      "Review the current change",
    );
    await user.click(screen.getByRole("checkbox", { name: "Start paused" }));
    await user.click(screen.getByRole("button", { name: "Create session" }));

    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith("/workspaces/ws-1/sessions", {
        binding: null,
        name: null,
        initial_instructions: "Review the current change",
        auto_start: false,
        report_back: false,
      }),
    );
  });

  it("disables Start paused and shows idle help without an initial message", () => {
    renderDialog();

    expect(
      screen.getByRole("checkbox", { name: "Start paused" }),
    ).toBeDisabled();
    expect(
      screen.getByText(
        "Sessions without an initial message stay idle until you send one.",
      ),
    ).toBeInTheDocument();
  });
});
