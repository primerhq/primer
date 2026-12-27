import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { WikiViewer } from "./WikiViewer";
import { apiGet } from "@/api/client";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return {
    ...actual,
    apiGet: vi.fn(),
  };
});

const mockedGet = vi.mocked(apiGet);

function Where() {
  return <p data-testid="where">{useLocation().pathname}</p>;
}

function renderViewer() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <WikiViewer wid="ws-1" path="guides/start.md" />
        <Where />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mockedGet.mockReset();
});

describe("WikiViewer", () => {
  it("shows a skeleton while the document loads", () => {
    // A promise that never settles keeps the viewer in its loading state.
    mockedGet.mockImplementation(() => new Promise(() => undefined));
    renderViewer();
    expect(screen.getByTestId("wiki-loading")).toBeInTheDocument();
    expect(screen.queryByTestId("wiki-body")).toBeNull();
  });

  it("renders formatted Markdown: headings, lists and code, never raw markup", async () => {
    mockedGet.mockResolvedValue({
      document: { title: "Start here", path: "guides/start.md" },
      content: [
        "# Start here",
        "",
        "## Getting started",
        "",
        "- First item",
        "- Second item",
        "",
        "```js",
        "const answer = 42;",
        "```",
      ].join("\n"),
    });
    renderViewer();
    await waitFor(() =>
      expect(screen.getByTestId("wiki-body")).toBeInTheDocument(),
    );
    const body = screen.getByTestId("wiki-body");
    // The title renders as the page heading.
    expect(
      within(body).getByRole("heading", { name: "Start here" }),
    ).toBeDefined();
    // The h2 renders as formatted text inside the body, and the raw "#"
    // markup never leaks (scoped to the body: the TOC lists the same text).
    expect(within(body).getByText("Getting started")).toBeInTheDocument();
    expect(within(body).queryByText(/#/)).toBeNull();
    // List items render as list content.
    expect(within(body).getByText("First item")).toBeInTheDocument();
    // The code fence renders its body.
    expect(body.textContent).toContain("const answer = 42;");
  });

  it("extracts h2/h3 headings into the table of contents", async () => {
    mockedGet.mockResolvedValue({
      document: { title: "Doc", path: "doc.md" },
      content: "## Alpha\n\nbody\n\n### Beta detail\n\nmore\n",
    });
    renderViewer();
    await waitFor(() =>
      expect(screen.getByTestId("wiki-toc")).toBeInTheDocument(),
    );
    expect(screen.getByRole("button", { name: "Alpha" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Beta detail" }),
    ).toBeInTheDocument();
  });

  it("scrolls to the heading, not to a list item with the same text", async () => {
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    mockedGet.mockResolvedValue({
      document: { title: "Doc", path: "doc.md" },
      content: "- Alpha\n\n## Alpha",
    });
    renderViewer();
    await userEvent.click(await screen.findByRole("button", { name: "Alpha" }));
    expect(scroll).toHaveBeenCalledOnce();
    const target = scroll.mock.contexts[0] as Element;
    expect(target.closest("li")).toBeNull();
  });

  it("goes to the target page when a link to it is clicked", async () => {
    mockedGet.mockResolvedValue({
      document: { title: "Start", path: "guides/start.md" },
      content: "[next](reference/next#part)",
    });
    renderViewer();
    await userEvent.click(await screen.findByRole("button", { name: "next" }));
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/studio/w/ws-1/wiki/reference/next",
    );
  });

  it("shows an error banner with a working Retry", async () => {
    mockedGet.mockRejectedValueOnce(
      Object.assign(new Error("not found"), { status: 404 }),
    );
    renderViewer();
    await waitFor(() => expect(screen.getByRole("alert")).toBeInTheDocument());
    expect(
      screen.getByText("Could not read the wiki page"),
    ).toBeInTheDocument();
    // Retry re-runs the read; this time it succeeds.
    mockedGet.mockResolvedValue({
      document: { title: "Recovered", path: "guides/start.md" },
      content: "body text",
    });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(screen.getByTestId("wiki-body")).toBeInTheDocument(),
    );
    expect(mockedGet).toHaveBeenCalledTimes(2);
  });
});
