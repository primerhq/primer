import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiError, apiGet, apiPost } from "@/api/client";
import { messageBoxId, useDrafts } from "../../drafts";
import {
  MarkdownRenderer,
  renderInline,
  splitBlocks,
} from "../MarkdownRenderer";
import { AnswerBoxContext, LiveAnswerContext } from "./contexts";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPost: vi.fn() };
});

const answer = (source: string, live = false) => (
  <AnswerBoxContext.Provider value="s1">
    <LiveAnswerContext.Provider value={live}>
      <MarkdownRenderer source={source} />
    </LiveAnswerContext.Provider>
  </AnswerBoxContext.Provider>
);

beforeEach(() => {
  useDrafts.setState({ owner: null, files: {}, messages: {} });
});

describe("the parts of an answer", () => {
  it.each([
    [
      "Stat",
      '<Stat label="Passed" value={412} tone="good" />',
      "PassedGood: 412",
    ],
    ["Stat with its value inside", "<Stat>412</Stat>", "412"],
    ["Progress", '<Progress label="Done" value={3} max={4} />', "Done75%"],
    ["Callout", '<Callout title="Mind">\n**this**\n</Callout>', "Mindthis"],
    ["Details", '<Details title="Why">because</Details>', "Whybecause"],
    ["Badge", "It is <Badge tone='bad'>red</Badge> now", "It is Bad: red now"],
    [
      "Steps",
      '<Steps>\n<Step title="Cut">a</Step>\n<Step>b</Step>\n</Steps>',
      "1Cuta2b",
    ],
    ["a part between lines of text", 'a\n<Stat value="1" />\nb', "a1b"],
    [
      "the text between steps, where it stands",
      "<Steps>\nFirst stop it.\n<Step>Copy</Step>\nThen start.\n<Step>Run</Step>\nDone.\n</Steps>",
      "First stop it.1CopyThen start.2RunDone.",
    ],
    [
      "a table's numbers as written",
      '<Table data={[{"year": 2026, "rate": 0.0004, "v": 1.50}]} />',
      "yearratev20260.00041.50",
    ],
    ["a table without rows", "<Table data={[]} />", "No data"],
    [
      "a pie with a negative value as a table",
      '<Chart type="pie" data={[{"k": "x", "n": -1}, {"k": "y", "n": 3}]} />',
      "knx-1y3",
    ],
    [
      "a Pie",
      '<Chart type="pie" data={[{"k": "x", "n": 1}, {"k": "y", "n": 3}]} />',
      "Show tablex125%y375%",
    ],
    [
      "every digit of a chart's whole number",
      '<Chart type="pie" data={[{"k": "x", "n": 1234567}]} />',
      "Show tablex1,234,567100%",
    ],
  ])("draws %s", (_name, source, shown) => {
    const { container } = render(answer(source));
    expect(container.textContent).toBe(shown);
  });

  it("draws markdown and parts inside parts, whatever their indentation", () => {
    render(
      answer(
        '<Columns>\n    <Card title="A">\n        - one\n        - two\n    </Card>\n    <Stat value="3" />\n</Columns>',
      ),
    );
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    expect(screen.getByText("3")).toBeInTheDocument();
  });

  it.each([
    ["an unknown tag", '<Widget a="1" />'],
    ["a tag that is never closed", '<Card title="x"> and more'],
    ["a closing tag alone", "</Card>"],
    ["a tag in the middle", 'it ends in <Card title="x'],
    ["a chart without data", '<Chart type="bar" data={rows} />'],
    ["a part name in a sentence", "Press\n<Tab> to finish"],
    [
      "a table of too many cells",
      `<Table columns={${JSON.stringify(Array.from({ length: 101 }, (_, i) => `c${i}`))}} data={${JSON.stringify(Array(200).fill([1]))}} />`,
    ],
    ["a part with nothing to say", "a <Badge></Badge> b"],
  ])("shows %s as it was written", (_name, source) => {
    const { container } = render(answer(source));
    expect(container.textContent).toBe(source);
  });

  it.each([
    ["a fence", '```jsx\n<Stat value="1" />\n```'],
    ["a code span", '`<Stat value="1" />`'],
  ])("leaves a tag in %s code", (_name, source) => {
    const { container } = render(answer(source));
    expect(container.querySelector("code")?.textContent).toBe(
      '<Stat value="1" />',
    );
  });

  it("draws none outside of an answer", () => {
    const source = '<Stat value="1" />\n<Reply>Yes</Reply>';
    const { container } = render(<MarkdownRenderer source={source} />);
    expect(container.textContent).toBe(source);
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("draws no button inside a link", () => {
    render(answer("[<Reply>Show the log</Reply>](https://example.org/x)"));
    expect(
      screen.getByRole("link", { name: "Show the log" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("colours a part by its tone", () => {
    render(
      answer(
        '<Stat value="1" tone="good" />\n<Stat value="2" tone="bad" />\n<Stat value="3" />',
      ),
    );
    expect(screen.getByText("1")).toHaveClass("text-success");
    expect(screen.getByText("2")).toHaveClass("text-danger");
    expect(screen.getByText("3")).toHaveClass("text-text");
  });

  // Pairing each tag by itself takes seconds here; one pass takes milliseconds.
  it.each([
    ["lines", () => splitBlocks(`${"<Card>\n".repeat(4000)}</Card>`, "answer")],
    ["one line", () => renderInline(`${"<Badge>".repeat(4000)}</Badge>`)],
  ])("reads 4,000 openers with one closer in %s at once", (_name, read) => {
    const from = performance.now();
    read();
    expect(performance.now() - from).toBeLessThan(2000);
  });

  it("stops nesting at a fixed depth", () => {
    const { container } = render(
      answer(`${"<Card>".repeat(200)}x${"</Card>".repeat(200)}`),
    );
    expect(container.querySelectorAll("section")).toHaveLength(10);
  });
});

describe("an answer that is still being written", () => {
  it("draws an open part and lets it grow in place", () => {
    const { container, rerender } = render(
      answer('<Card title="Plan">\nfirst\n\nsec', true),
    );
    const first = screen.getByText("first");
    expect(container.textContent).toBe("Planfirstsec");
    rerender(answer('<Card title="Plan">\nfirst\n\nsecond\n</Card>', true));
    expect(container.textContent).toBe("Planfirstsecond");
    expect(screen.getByText("first")).toBe(first);
  });

  it("holds back only the paragraph of a tag with an open quote", () => {
    const { container } = render(
      answer('<Card title="Plan>\nmore\n\nafter', true),
    );
    expect(container.textContent).toBe("after");
  });

  it("holds a place for a part whose tag is not complete", () => {
    const { container } = render(
      answer('Runs:\n<Chart data={[{"day": "Mon"', true),
    );
    expect(container.textContent).toBe("Runs:");
    expect(container.querySelector(".animate-pulse")).not.toBeNull();
  });
});

describe("Reply", () => {
  const box = () => useDrafts.getState().messages.s1?.text;

  it("puts its text in the message box, once, after what is there", async () => {
    render(answer("<Reply>Yes, go on</Reply> <Reply>No</Reply>"));
    const yes = screen.getByRole("button", { name: "Yes, go on" });
    await userEvent.click(yes);
    expect(box()).toBe("Yes, go on");
    await userEvent.click(yes);
    expect(box()).toBe("Yes, go on");
    await userEvent.click(screen.getByRole("button", { name: "No" }));
    expect(box()).toBe("Yes, go on\nNo");
  });

  it("compares the last line, and focuses the message box", async () => {
    useDrafts.getState().editMessage("s1", (draft) => ({
      ...draft,
      text: "do not merge it",
    }));
    render(
      <>
        {answer("<Reply>merge it</Reply>")}
        <textarea id={messageBoxId("s1")} />
      </>,
    );
    await userEvent.click(screen.getByRole("button", { name: "merge it" }));
    expect(box()).toBe("do not merge it\nmerge it");
    expect(screen.getByRole("textbox")).toHaveFocus();
  });
});

it("Tabs show one at a time", async () => {
  render(
    answer(
      '<Tabs>\nPick yours.\n<Tab title="Mac">brew</Tab>\nor\n<Tab title="Linux">apt</Tab>\n</Tabs>',
    ),
  );
  expect(screen.getByText("Pick yours.")).toBeInTheDocument();
  expect(screen.getByText("or")).toBeInTheDocument();
  expect(screen.getByText("brew")).toBeInTheDocument();
  expect(screen.queryByText("apt")).toBeNull();
  await userEvent.click(screen.getByRole("tab", { name: "Linux" }));
  expect(screen.getByText("apt")).toBeInTheDocument();
});

it("Table sorts by a column, back, and not at all; empty cells stay last", async () => {
  render(
    answer(
      '<Table data={[{"n": 10, "t": "b"}, {"n": null, "t": "**c**"}, {"n": 9, "t": "a"}]} />',
    ),
  );
  const letters = (): string =>
    within(screen.getByRole("table"))
      .getAllByRole("row")
      .slice(1)
      .map((row) => row.lastElementChild?.textContent)
      .join("");
  const header = screen.getByRole("button", { name: "n" });
  const seen = [letters()];
  for (let press = 0; press < 3; press += 1) {
    await userEvent.click(header);
    seen.push(letters());
  }
  expect(seen).toEqual(["bca", "abc", "bac", "bca"]);
});

it("Chart has a name, and a table of the same values", async () => {
  render(
    answer(
      '<Chart label="Runs" x="day" data={[{"day": "Mon", "runs": 1200}]} />',
    ),
  );
  expect(screen.getByRole("img", { name: "Runs" })).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Show table" }));
  expect(screen.getByRole("table", { name: "Runs" })).toBeInTheDocument();
  expect(screen.getByRole("cell", { name: "1200" })).toBeInTheDocument();
});

const THREE = '{"k": "a", "n": 1}, {"k": "b", "n": 3}';

it("Chart marks follow the values", () => {
  const { container } = render(
    answer(
      `<Chart data={[${THREE}]} />\n<Chart type="line" data={[${THREE}]} />\n<Chart type="pie" data={[${THREE}]} />`,
    ),
  );
  const bars = [...container.querySelectorAll<HTMLElement>("span.rounded-t")];
  expect(bars.map((bar) => Math.round(parseFloat(bar.style.height)))).toEqual([
    33, 100,
  ]);
  expect(container.querySelector("path")?.getAttribute("d")).toBe(
    `M25 ${(2 / 3) * 100}L75 0`,
  );
  const arcs = [...container.querySelectorAll("circle")];
  expect(arcs.map((arc) => arc.getAttribute("stroke-dasharray"))).toEqual([
    "24.2 100",
    "74.2 100",
  ]);
  expect(arcs.map((arc) => arc.getAttribute("stroke-dashoffset"))).toEqual([
    "0",
    "-25",
  ]);
});

it("a line chart dots a point that stands between gaps", () => {
  const { container } = render(
    answer(
      '<Chart type="line" data={[{"k": "a", "n": 5}, {"k": "b", "n": null}, {"k": "c", "n": 7}]} />',
    ),
  );
  expect(container.querySelectorAll("span.ring-2")).toHaveLength(2);
});

describe("Connect", () => {
  const signIn = (source: string) => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    return render(
      <QueryClientProvider client={client}>
        {answer(source)}
      </QueryClientProvider>,
    );
  };

  it("shows the toolset's name and a Connect button once its state is known", async () => {
    vi.mocked(apiGet).mockResolvedValue({ state: "needs_sign_in" });
    signIn('<Connect toolset="kb" />');
    expect(
      await screen.findByRole("button", { name: "Connect" }),
    ).toBeInTheDocument();
    expect(screen.getByText("kb")).toBeInTheDocument();
  });

  it("opens the provider's page and keeps its link when Connect is pressed", async () => {
    vi.mocked(apiGet).mockResolvedValue({ state: "needs_sign_in" });
    vi.mocked(apiPost).mockResolvedValue({
      authorize_url: "https://auth.example/authorize?x=1",
    });
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    try {
      signIn('<Connect toolset="kb" />');
      await userEvent.click(
        await screen.findByRole("button", { name: "Connect" }),
      );
      // The link stands once the start answer arrived, so the press and the
      // tab it opened happened by then.
      const link = await screen.findByRole("link", { name: "Open it again" });
      expect(apiPost).toHaveBeenCalledWith("/toolsets/kb/oauth/start");
      expect(open).toHaveBeenCalledWith(
        "https://auth.example/authorize?x=1",
        "_blank",
        "noopener",
      );
      expect(link).toHaveAttribute(
        "href",
        "https://auth.example/authorize?x=1",
      );
    } finally {
      open.mockRestore();
    }
  });

  it("shows Connected and no button when the sign-in is already done", async () => {
    vi.mocked(apiGet).mockResolvedValue({ state: "connected" });
    signIn('<Connect toolset="kb" />');
    expect(await screen.findByText("Connected")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Connect" })).toBeNull();
  });

  it("shows a refused status as its refusal in an alert", async () => {
    vi.mocked(apiGet).mockRejectedValue(
      new ApiError({
        status: 404,
        title: "Not found",
        detail: "Toolset 'kb' does not exist",
      }),
    );
    signIn('<Connect toolset="kb" />');
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Toolset 'kb' does not exist");
  });

  it("leaves a tag without a toolset as the text it was written as", () => {
    const { container } = render(answer("<Connect />"));
    expect(container.textContent).toBe("<Connect />");
  });
});
