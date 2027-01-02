import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import type { ConsoleConfig } from "@/api/client";
import { CONNECT } from "@/live/protocol";
import { AnswerBoxContext, LiveAnswerContext } from "./answer-parts/contexts";
import { DRAWN, hashOf, MAX_SOURCE, NOTES, SealedPage } from "./LiveBlock";
import { MarkdownRenderer } from "./MarkdownRenderer";

// The frame is the test: the port the console hands over lands here.
const handed: { data: unknown; port: MessagePort }[] = [];
const real = Object.getOwnPropertyDescriptor(
  HTMLIFrameElement.prototype,
  "contentWindow",
);

beforeAll(() => {
  const happy = window as unknown as {
    happyDOM?: { settings: { disableIframePageLoading: boolean } };
  };
  if (happy.happyDOM) happy.happyDOM.settings.disableIframePageLoading = true;
  Object.defineProperty(HTMLIFrameElement.prototype, "contentWindow", {
    configurable: true,
    get: () => ({
      postMessage: (data: unknown, _: string, ports: MessagePort[]) => {
        handed.push({ data, port: ports[0] as MessagePort });
      },
    }),
  });
});

afterAll(() => {
  if (real) {
    Object.defineProperty(HTMLIFrameElement.prototype, "contentWindow", real);
  }
});

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  document.documentElement.setAttribute("data-theme", "dark");
});

afterEach(() => {
  for (const { port } of handed.splice(0)) port.close();
});

const FRAMED: ConsoleConfig = {
  docs_url: "",
  version: "",
  live_frame: "/live-answer/frame?v=1",
};

function answer(
  source: string,
  { box = "s1" as string | null, live = false, config = FRAMED } = {},
) {
  // Seeded, so that the frame's address is there at the first render.
  const client = new QueryClient();
  client.setQueryData(["console-config"], config);
  return render(
    <QueryClientProvider client={client}>
      <AnswerBoxContext.Provider value={box}>
        <LiveAnswerContext.Provider value={live}>
          <MarkdownRenderer source={source} />
        </LiveAnswerContext.Provider>
      </AnswerBoxContext.Provider>
    </QueryClientProvider>,
  );
}

const fence = (code: string) => `\`\`\`jsx live\n${code}\n\`\`\``;
const list = (storage: Storage, key: string): string[] =>
  JSON.parse(storage.getItem(key) ?? "[]");
const notes = (): string[] => list(localStorage, NOTES);
const noted = (code: string): boolean => notes().includes(hashOf(code));
const drawn = (code: string): boolean =>
  list(sessionStorage, DRAWN).includes(hashOf(code));
const hang = (...hashes: string[]): void =>
  localStorage.setItem(NOTES, JSON.stringify(hashes));

/** The frame, loaded, and what the console has said to it. */
async function loaded() {
  const frame = await screen.findByTitle("Live block");
  fireEvent.load(frame);
  await waitFor(() => expect(handed).not.toHaveLength(0));
  const { data, port } = handed.at(-1) as (typeof handed)[number];
  expect(data).toBe(CONNECT);
  const said: unknown[] = [];
  port.onmessage = (event) => said.push(event.data);
  return { frame, port, said };
}

describe("a live block in an answer", () => {
  it("runs a closed fence in a sealed frame, and notes it while it is there", async () => {
    answer(fence("<b>1</b>"));
    const { frame, port, said } = await loaded();
    expect(frame).toHaveAttribute("sandbox", "allow-scripts allow-forms");
    expect(frame).toHaveAttribute("src", "/live-answer/frame?v=1");
    await waitFor(() =>
      expect(said).toEqual([
        { type: "source", source: "<b>1</b>", theme: "dark" },
      ]),
    );
    expect(noted("<b>1</b>")).toBe(true);
    // A page that leaves before the block drew keeps the note.
    window.dispatchEvent(new Event("pagehide"));
    expect(noted("<b>1</b>")).toBe(true);
    port.postMessage({ type: "ready" });
    port.postMessage({ type: "size", height: 300 });
    await waitFor(() => expect(frame).toHaveStyle({ height: "300px" }));
    // Drawn: the note is this tab's, and a page that leaves in order drops it.
    expect(noted("<b>1</b>")).toBe(false);
    expect(drawn("<b>1</b>")).toBe(true);
    window.dispatchEvent(new Event("pagehide"));
    expect(drawn("<b>1</b>")).toBe(false);

    document.documentElement.setAttribute("data-theme", "light");
    await waitFor(() =>
      expect(said).toContainEqual({ type: "theme", theme: "light" }),
    );
  });

  it("shows the error and the code of a block that fails", async () => {
    answer(fence("<b>2</b>"));
    const { port } = await loaded();
    port.postMessage({ type: "error", message: "<img src=x> went wrong" });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "<img src=x> went wrong",
    );
    expect(screen.queryByTitle("Live block")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Copy code" }),
    ).toBeInTheDocument();
    // The note goes with the frame, a moment after the error is drawn.
    await waitFor(() => expect(noted("<b>2</b>")).toBe(false));
  });

  it("switches to the code and back, the frame kept", async () => {
    answer(fence("<b>3</b>"));
    await loaded();
    await userEvent.click(screen.getByRole("button", { name: "Code" }));
    expect(
      screen.getByRole("button", { name: "Copy code" }),
    ).toBeInTheDocument();
    expect(screen.getByTitle("Live block")).toHaveClass("hidden");
    await userEvent.click(screen.getByRole("button", { name: "Result" }));
    expect(screen.queryByRole("button", { name: "Copy code" })).toBeNull();
    expect(screen.getByTitle("Live block")).not.toHaveClass("hidden");
  });

  it("runs a failed block again at a press", async () => {
    answer(fence("<b>8</b>"));
    const { port } = await loaded();
    port.postMessage({ type: "error", message: "a later press went wrong" });
    await userEvent.click(
      await screen.findByRole("button", { name: "Run again" }),
    );
    expect(screen.queryByRole("alert")).toBeNull();
    await loaded();
    expect(handed).toHaveLength(2);
  });

  it.each([
    [NOTES, localStorage],
    [DRAWN, sessionStorage],
  ])("does not start by itself with a note under %s", async (key, store) => {
    store.setItem(key, JSON.stringify([hashOf("<b>4</b>")]));
    answer(fence("<b>4</b>"));
    expect(
      await screen.findByText("This did not finish the last time"),
    ).toBeInTheDocument();
    expect(screen.queryByTitle("Live block")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Copy code" }),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(await screen.findByTitle("Live block")).toBeInTheDocument();
  });

  it("takes its note away when it goes, drawn or not", async () => {
    const early = answer(fence("<b>5</b>"));
    await loaded();
    expect(noted("<b>5</b>")).toBe(true);
    early.unmount();
    expect(noted("<b>5</b>")).toBe(false);

    const late = answer(fence("<b>5</b>"));
    const { port } = await loaded();
    port.postMessage({ type: "ready" });
    await waitFor(() => expect(drawn("<b>5</b>")).toBe(true));
    late.unmount();
    expect(drawn("<b>5</b>")).toBe(false);
  });

  it("keeps the note of a block that is there twice until both are gone", async () => {
    hang(hashOf("<b>10</b>"));
    const one = answer(fence("<b>10</b>"));
    const two = answer(fence("<b>10</b>"));
    for (const run of screen.getAllByRole("button", { name: "Run" })) {
      await userEvent.click(run);
      fireEvent.load(screen.getAllByTitle("Live block").at(-1) as HTMLElement);
    }
    await waitFor(() => expect(handed).toHaveLength(2));
    one.unmount();
    expect(noted("<b>10</b>")).toBe(true);
    two.unmount();
    expect(noted("<b>10</b>")).toBe(false);
  });

  it("does not hold a block that runs on this page, drawn or not", async () => {
    answer(fence("<b>9</b>"));
    const { port } = await loaded();
    answer(fence("<b>9</b>"));
    port.postMessage({ type: "ready" });
    await waitFor(() => expect(drawn("<b>9</b>")).toBe(true));
    answer(fence("<b>9</b>"));
    expect(screen.getAllByTitle("Live block")).toHaveLength(3);
  });

  it("keeps the newest thousand notes", async () => {
    hang(...Array.from({ length: 1000 }, (_, i) => `old-${i}`));
    answer(fence("<b>6</b>"));
    await loaded();
    expect(notes()).toHaveLength(1000);
    expect(notes()).not.toContain("old-0");
    expect(noted("<b>6</b>")).toBe(true);
  });

  it("runs a block when storage refuses the note", async () => {
    const full = vi.spyOn(localStorage, "setItem").mockImplementation(() => {
      throw new Error("full");
    });
    answer(fence("<b>7</b>"));
    const { said } = await loaded();
    await waitFor(() => expect(said).toHaveLength(1));
    full.mockRestore();
  });

  it.each([
    ["outside an answer", fence("<b/>"), { box: null }],
    ["while the answer is being written", fence("<b/>"), { live: true }],
    ["when it was cut before its fence closed", "```jsx live\n<b/>", {}],
    ["when it is not marked live", "```jsx\n<b/>\n```", {}],
    ["when it is very long", fence("x".repeat(MAX_SOURCE + 1)), {}],
  ])("shows the code %s", (_, source, where) => {
    answer(source, where);
    expect(
      screen.getByRole("button", { name: "Copy code" }),
    ).toBeInTheDocument();
    expect(screen.queryByTitle("Live block")).toBeNull();
    expect(screen.queryByText("Live block")).toBeNull();
  });

  it("shows the code where the server has no frame", () => {
    answer(fence("<b/>"), { config: { docs_url: "", version: "" } });
    expect(
      screen.getByRole("button", { name: "Copy code" }),
    ).toBeInTheDocument();
    expect(screen.queryByTitle("Live block")).toBeNull();
  });
});

describe("a whole file in the sealed frame", () => {
  it("hands an html file to the frame as a page, as tall as its place", async () => {
    const client = new QueryClient();
    client.setQueryData(["console-config"], FRAMED);
    render(
      <QueryClientProvider client={client}>
        <SealedPage source="<p>hi</p>" html />
      </QueryClientProvider>,
    );
    const frame = await screen.findByTitle("Preview");
    fireEvent.load(frame);
    await waitFor(() => expect(handed).not.toHaveLength(0));
    const { data, port } = handed.at(-1) as (typeof handed)[number];
    expect(data).toBe(CONNECT);
    const said: unknown[] = [];
    port.onmessage = (event) => said.push(event.data);
    await waitFor(() =>
      expect(said).toEqual([
        { type: "source", source: "<p>hi</p>", theme: "dark", html: true },
      ]),
    );
    expect(frame).toHaveStyle({ height: "100%" });
  });
});
