import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { EntityListPage } from "./EntityListPage";

interface Row {
  id: string;
  label: string;
}

const rows: Row[] = [
  { id: "a", label: "Alpha" },
  { id: "b", label: "Beta" },
];

function renderList(
  overrides: Partial<React.ComponentProps<typeof EntityListPage<Row>>> = {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const props: React.ComponentProps<typeof EntityListPage<Row>> = {
    title: "Things",
    noun: "things",
    singular: "thing",
    total: rows.length,
    items: rows,
    getId: (row) => row.id,
    loading: false,
    error: null,
    onRetry: vi.fn(),
    renderRow: (row) => <span>{row.label}</span>,
    offset: 0,
    limit: 50,
    onPageChange: vi.fn(),
    emptyHeading: "Nothing here",
    emptyGuidance: "Create one.",
    ...overrides,
  };
  return render(
    <QueryClientProvider client={client}>
      <EntityListPage<Row> {...props} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("EntityListPage", () => {
  it("shows skeletons while loading", () => {
    renderList({ loading: true, items: [], total: null });
    expect(screen.getByTestId("entity-list-loading")).toBeInTheDocument();
  });

  it("shows an error banner with a retry action", async () => {
    const onRetry = vi.fn();
    renderList({ error: new Error("boom"), items: [], total: null, onRetry });
    expect(screen.getByText("Couldn't load things")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /retry/i }));
    expect(onRetry).toHaveBeenCalledOnce();
  });

  it("shows the empty state with a create call to action", async () => {
    const onNew = vi.fn();
    renderList({ items: [], total: 0, onNew, newLabel: "New thing" });
    expect(screen.getByText("Nothing here")).toBeInTheDocument();
    // The header and the empty state both offer the action; click the one in
    // the empty state (rendered last in the DOM).
    const buttons = screen.getAllByRole("button", { name: "New thing" });
    await userEvent.click(buttons.at(-1) as HTMLElement);
    expect(onNew).toHaveBeenCalled();
  });

  it("selects rows, shows the bulk bar, and deletes after confirmation", async () => {
    const onDeleteSelected = vi.fn().mockResolvedValue(undefined);
    renderList({ onDeleteSelected });

    // Select one row: the bulk bar appears with the count.
    await userEvent.click(screen.getByLabelText("Select a"));
    const bar = screen.getByTestId("bulk-bar");
    expect(bar).toBeInTheDocument();
    expect(bar.textContent).toContain("1 selected");

    // Confirm the bulk delete.
    await userEvent.click(
      screen.getByRole("button", { name: /delete selected/i }),
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /^delete$/i }));

    await waitFor(() => expect(onDeleteSelected).toHaveBeenCalledWith(["a"]));
  });

  it("selects all selectable rows with the select-all checkbox", async () => {
    const onDeleteSelected = vi.fn().mockResolvedValue(undefined);
    renderList({ onDeleteSelected });
    await userEvent.click(screen.getByLabelText("Select all rows"));
    expect(screen.getByTestId("bulk-bar").textContent).toContain("2 selected");
  });

  it("renders structured columns without renderRow", async () => {
    renderList({
      renderRow: undefined,
      columns: [
        {
          key: "label",
          header: "Label",
          render: (row) => <span>{row.label}</span>,
        },
        {
          key: "id",
          header: "ID",
          render: (row) => <span>{row.id}</span>,
        },
      ],
    });
    // The column header bar and each cell render; the list keeps its label.
    expect(screen.getByText("Label")).toBeInTheDocument();
    expect(screen.getByText("ID")).toBeInTheDocument();
    expect(screen.getByText("Alpha")).toBeInTheDocument();
    expect(screen.getByText("Beta")).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "things" })).toBeInTheDocument();
  });

  it("clears the search box with the clear button", async () => {
    const onSearch = vi.fn();
    renderList({ onSearch });
    const search = screen.getByLabelText("Search things");
    await userEvent.type(search, "abc");
    await userEvent.click(screen.getByRole("button", { name: "Clear search" }));
    expect(search).toHaveValue("");
  });
});
