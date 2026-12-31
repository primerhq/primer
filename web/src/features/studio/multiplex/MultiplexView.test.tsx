import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ApiError, apiGet, apiPost } from "@/api/client";
import { TooltipProvider } from "@/components/ui";
import { HISTORY, readLog } from "@/test/log";
import { treeRow } from "@/test/session-tree";
import { FakeEventSource } from "@/test/stream";
import { SessionView } from "../session/SessionView";
import { MultiplexView } from "./MultiplexView";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPost: vi.fn() };
});

const TOP = "sess-aaaaaaaaa111";
const PAGE = "sess-bbbbbbbbb222";
const MAILS = "sess-ccccccccc333";
// Two long sessions, one for each view that pages back through a log.
const OLD_CHAT = "sess-ddddddddd444";
const OLD_TREE = "sess-eeeeeeeee555";
// Sessions with nothing below, one per test that must start with an empty store.
const LATE = "sess-fffffffff666";
const BAD = "sess-ggggggggg777";
// Two with parts in their answers, one below the other.
const PARTS = "sess-hhhhhhhhh888";
const PARTS_BELOW = "sess-iiiiiiiii999";

const session = (id: string, workspace_id: string, name: string) => ({
  id,
  workspace_id,
  name,
  status: "waiting",
  session_state: "parked",
  turn_status: "idle",
  turn_no: 1,
  binding: { kind: "agent", agent_id: "agent-1" },
  context_length: 128000,
});

const record = (seq: number, kind: string, minute: number, text: string) => ({
  seq,
  kind,
  created_at: new Date(Date.UTC(2026, 0, 1, 10, minute)).toISOString(),
  payload: { text },
});

// Longer than two pages, with nothing to draw in the middle one.
const LONG = [
  record(1, "user_input", 0, "The very first words"),
  ...Array.from({ length: 500 }, () => HISTORY),
  record(2, "assistant_token", 9, "The latest words"),
];

const LOGS: Record<string, unknown[]> = {
  [OLD_CHAT]: LONG,
  [OLD_TREE]: LONG,
  [BAD]: LONG,
  [PARTS]: [record(1, "assistant_token", 2, "<Reply>Go on</Reply>")],
  [PARTS_BELOW]: [
    record(
      1,
      "assistant_token",
      3,
      '<Badge tone="info">built</Badge> <Reply>Ship it</Reply>',
    ),
  ],
  [LATE]: [
    record(1, "user_input", 1, "Wait for me"),
    record(2, "assistant_token", 2, "Still reading."),
  ],
  [TOP]: [
    record(1, "user_input", 1, "Get the launch ready"),
    HISTORY,
    record(2, "assistant_token", 2, "I started two sessions."),
  ],
  [PAGE]: [
    record(1, "user_input", 3, "Build the page"),
    record(2, "assistant_token", 5, "The page is built."),
  ],
  [MAILS]: [record(1, "assistant_token", 4, "Draft one is ready.")],
};

const solo = (id: string, name: string) => ({
  [`/sessions/${id}`]: session(id, "ws-a", name),
  [`/sessions/${id}/descendants`]: {
    total: 0,
    running: 0,
    needs_person: 0,
    hidden: 0,
    items: [],
  },
});

const ANSWERS: Record<string, unknown> = {
  "/auth/status": {
    has_user: true,
    authenticated: true,
    role: "admin",
    username: "op",
    must_change_password: false,
    setup_complete: true,
    setup_missing: [],
  },
  [`/sessions/${TOP}`]: session(TOP, "ws-a", "Plan the launch"),
  [`/sessions/${PAGE}`]: session(PAGE, "ws-a", "Landing page"),
  [`/sessions/${MAILS}`]: session(MAILS, "ws-b", "Mails"),
  [`/sessions/${TOP}/descendants`]: {
    total: 2,
    running: 0,
    needs_person: 1,
    hidden: 0,
    items: [
      treeRow(PAGE, {
        name: "Landing page",
        workspace_id: "ws-a",
        parent_session_id: TOP,
        depth: 1,
        session_state: "parked",
      }),
      treeRow(MAILS, {
        name: "Mails",
        workspace_id: "ws-b",
        parent_session_id: TOP,
        depth: 1,
        session_state: "parked",
        needs_person: true,
      }),
    ],
  },
  ...solo(OLD_CHAT, "An old chat"),
  ...solo(OLD_TREE, "An old tree"),
  ...solo(LATE, "A late join"),
  ...solo(BAD, "A bad read"),
  [`/sessions/${PARTS}`]: session(PARTS, "ws-a", "An answer with parts"),
  [`/sessions/${PARTS}/descendants`]: {
    total: 1,
    running: 0,
    needs_person: 0,
    hidden: 0,
    items: [
      treeRow(PARTS_BELOW, {
        name: "Parts below",
        workspace_id: "ws-a",
        parent_session_id: PARTS,
        depth: 1,
        session_state: "parked",
      }),
    ],
  },
  [`/workspaces/ws-b/sessions/${MAILS}/yields/pending`]: {
    items: [
      {
        session_id: MAILS,
        kind: "ask_user",
        tool_call_id: "tc-1",
        gate_id: "g-1",
        event_key: "k-1",
        prompt: "Send to the whole list?",
        resume_metadata: {},
      },
    ],
  },
};

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);

function open(view = <MultiplexView wid="ws-a" sid={TOP} />) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <MemoryRouter>{view}</MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

// The row a text is in.
const rowWith = async (text: string): Promise<HTMLElement> => {
  const row = (await screen.findByText(text)).closest("article");
  if (row === null) throw new Error(`no row around ${text}`);
  return row;
};

beforeEach(() => {
  vi.stubGlobal("EventSource", FakeEventSource);
  FakeEventSource.opened = [];
  mockedPost.mockReset();
  mockedPost.mockResolvedValue({ items: [] });
  mockedGet.mockReset();
  mockedGet.mockImplementation(async (path: string) => {
    const log = /^\/sessions\/([^/]+)\/messages/.exec(path)?.[1];
    if (log) return readLog(LOGS[log] ?? [], path);
    return ANSWERS[path] ?? {};
  });
});

afterEach(() => vi.unstubAllGlobals());

test.each([
  ["I started two sessions.", "Plan the launch", "aaa111", TOP],
  ["The page is built.", "Landing page", "bbb222", PAGE],
  ["Draft one is ready.", "Mails", "ccc333", MAILS],
  ["Send to the whole list?", "Mails", "ccc333", MAILS],
])("%s says it is from %s", async (text, name, short, sid) => {
  open();
  const row = await rowWith(text);
  expect(within(row).getByRole("link", { name })).toBeInTheDocument();
  expect(
    within(row).getByRole("button", { name: `Copy session ID ${sid}` }),
  ).toHaveTextContent(short);
});

test("each session has its own shade, and a brief says whom it went to", async () => {
  open();
  const shade = async (text: string) =>
    (await rowWith(text)).style.getPropertyValue("--lane-tint");
  const shades = [
    await shade("I started two sessions."),
    await shade("The page is built."),
    await shade("Draft one is ready."),
  ];
  expect(new Set(shades).size).toBe(3);
  expect(await rowWith("Build the page")).toHaveAccessibleName(
    "To Landing page",
  );
});

test("one stream serves the tree, and a typed message goes to the top session", async () => {
  open();
  await rowWith("The page is built.");
  expect(FakeEventSource.opened.map((es) => es.url)).toEqual([
    `/v1/sessions/${TOP}/tap`,
  ]);
  // Every line is read, though not every line draws a message.
  expect(screen.queryByRole("button", { name: /Load earlier/ })).toBeNull();
  const box = screen.getByRole("textbox", { name: "Message" });
  await waitFor(() =>
    expect(box).toHaveAttribute("placeholder", "Message Plan the launch"),
  );
  await userEvent.type(box, "Hurry up{Enter}");
  await waitFor(() =>
    expect(mockedPost).toHaveBeenCalledWith(
      `/workspaces/ws-a/sessions/${TOP}/steer`,
      { instruction: "Hurry up" },
    ),
  );
});

test("a press on a session in the bar dims the others until it is pressed again", async () => {
  open();
  const page = await rowWith("The page is built.");
  const mails = await rowWith("Draft one is ready.");
  const pick = within(
    screen.getByRole("group", { name: "Sessions in this chat" }),
  ).getByRole("button", { name: /^Landing page/ });
  await userEvent.click(pick);
  expect(pick).toHaveAttribute("aria-pressed", "true");
  expect(pick.querySelector("svg.lucide-check")).not.toBeNull();
  expect(mails).toHaveClass("opacity-35");
  expect(page).not.toHaveClass("opacity-35");
  await userEvent.click(pick);
  expect(mails).not.toHaveClass("opacity-35");
});

test("parts are drawn, and only the top session's reply is a button", async () => {
  open(<MultiplexView wid="ws-a" sid={PARTS} />);
  expect(
    await screen.findByRole("button", { name: "Go on" }),
  ).toBeInTheDocument();
  const row = await rowWith("Ship it");
  expect(within(row).getByText("built")).toBeInTheDocument();
  expect(within(row).queryByRole("button", { name: "Ship it" })).toBeNull();
});

test.each([
  ["a session's own chat", <SessionView key="chat" wid="ws-a" sid={PARTS} />],
  ["the multiplexed chat", <MultiplexView key="tree" wid="ws-a" sid={PARTS} />],
])("in %s a person who may only read gets a reply as text", async (_, view) => {
  answering((path) => {
    if (path === "/auth/status")
      return Promise.resolve({
        ...(ANSWERS["/auth/status"] as object),
        role: "user",
      });
    return path === "/workspaces/ws-a/access"
      ? Promise.resolve({ your_level: "read" })
      : undefined;
  });
  open(view);
  expect(await screen.findByText("Go on")).toBeInTheDocument();
  await waitFor(() =>
    expect(mockedGet).toHaveBeenCalledWith(
      "/workspaces/ws-a/access",
      expect.anything(),
    ),
  );
  expect(screen.queryByRole("button", { name: "Go on" })).toBeNull();
});

test("a session that is gone says so", async () => {
  mockedGet.mockImplementation(async (path: string) => {
    if (path === `/sessions/${TOP}`)
      throw new ApiError({ status: 404, title: "Not found" });
    return ANSWERS[path] ?? {};
  });
  open();
  expect(
    await screen.findByText("This session no longer exists"),
  ).toBeInTheDocument();
});

test.each([
  [
    "a session's own chat",
    OLD_CHAT,
    <SessionView key="chat" wid="ws-a" sid={OLD_CHAT} />,
  ],
  [
    "the multiplexed chat",
    OLD_TREE,
    <MultiplexView key="tree" wid="ws-a" sid={OLD_TREE} />,
  ],
])("%s loads earlier messages to the first one", async (_, sid, view) => {
  open(view);
  await screen.findByText("The latest words");
  expect(screen.queryByText("The very first words")).toBeNull();
  await userEvent.click(
    screen.getByRole("button", { name: "Load earlier messages" }),
  );
  expect(await screen.findByText("The very first words")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Load earlier/ })).toBeNull();
  // One press read on past the page that drew nothing, by lines.
  const offsets = mockedGet.mock.calls
    .map(([path]) => path)
    .filter((path) => path.startsWith(`/sessions/${sid}/messages?tail=1`))
    .map((path) => new URL(path, "http://log").searchParams.get("offset"));
  expect(offsets).toEqual([null, "200", "400"]);
});

// What the stream says, on the one stream the view holds.
const send = (frame: Record<string, unknown>) =>
  FakeEventSource.opened[0]?.onmessage?.({
    data: JSON.stringify(frame),
  } as MessageEvent);

// The default answers, with some paths answered differently.
function answering(other: (path: string) => Promise<unknown> | undefined) {
  const usual = mockedGet.getMockImplementation();
  mockedGet.mockImplementation(
    async (path: string) => other(path) ?? usual?.(path),
  );
}

test("an answer goes to the child that asked and keeps what is typed elsewhere", async () => {
  let asked = true;
  const question = {
    session_id: PAGE,
    kind: "ask_user",
    tool_call_id: "tc-2",
    gate_id: "g-2",
    event_key: "k-2",
    prompt: "Which colour?",
    resume_metadata: {},
  };
  answering((path) => {
    if (path === `/workspaces/ws-a/sessions/${PAGE}/yields/pending`) {
      return Promise.resolve({ items: asked ? [question] : [] });
    }
    if (path === `/sessions/${TOP}/descendants`) {
      return Promise.resolve({
        total: 2,
        running: 0,
        needs_person: 2,
        hidden: 0,
        items: [PAGE, MAILS].map((id) =>
          treeRow(id, {
            name: id === PAGE ? "Landing page" : "Mails",
            workspace_id: id === PAGE ? "ws-a" : "ws-b",
            parent_session_id: TOP,
            depth: 1,
            session_state: "parked",
            needs_person: true,
          }),
        ),
      });
    }
    return undefined;
  });
  mockedPost.mockImplementation(async () => {
    asked = false;
    return {};
  });
  open();
  const box = (row: HTMLElement) =>
    within(row).getByRole("textbox", { name: "Your answer" });
  const page = await rowWith("Which colour?");
  await userEvent.type(
    box(await rowWith("Send to the whole list?")),
    "Only to staff",
  );
  await userEvent.type(box(page), "Blue");
  await userEvent.click(
    within(page).getByRole("button", { name: "Send answer" }),
  );
  expect(mockedPost).toHaveBeenCalledWith(
    `/sessions/${PAGE}/ask_user/respond`,
    { tool_call_id: "tc-2", response: "Blue", gate_id: "g-2" },
  );
  await waitFor(() => expect(screen.queryByText("Which colour?")).toBeNull());
  expect(box(await rowWith("Send to the whole list?"))).toHaveValue(
    "Only to staff",
  );
});

test.each([
  ["running", "Stop"],
  ["waiting", "Send"],
])(
  "a parked top session whose row says %s offers %s",
  async (status, label) => {
    answering((path) =>
      path === `/sessions/${TOP}`
        ? Promise.resolve({
            ...session(TOP, "ws-a", "Plan the launch"),
            status,
          })
        : undefined,
    );
    open();
    await rowWith("I started two sessions.");
    expect(screen.getByRole("button", { name: label })).toBeInTheDocument();
  },
);

test("catches up from the end of the first read, and again on a rejoin", async () => {
  const first = `/sessions/${LATE}/messages?tail=1&limit=200`;
  const usual = mockedGet.getMockImplementation();
  let answerFirst: () => void = () => undefined;
  const held = new Promise<void>((resolve) => {
    answerFirst = resolve;
  });
  mockedGet.mockImplementation(async (path: string) => {
    if (path === first) await held;
    return usual?.(path);
  });
  const catchUps = () =>
    mockedGet.mock.calls
      .map(([path]) => path)
      .filter((path) => path.includes("/messages?after_seq="));
  const joined = { class: "joined", session_id: LATE, workspace_id: "ws-a" };
  open(<MultiplexView wid="ws-a" sid={LATE} />);
  await waitFor(() => expect(mockedGet).toHaveBeenCalledWith(first));
  send(joined);
  // The stream runs ahead of the read that is still out.
  send({
    class: "assistant_token",
    session_id: LATE,
    seq: 9,
    ts: "2026-01-01T10:09:00Z",
    payload: { text: "Streamed words" },
  });
  answerFirst();
  await waitFor(() =>
    expect(catchUps()).toEqual([
      `/sessions/${LATE}/messages?after_seq=2&limit=1000`,
    ]),
  );
  send(joined);
  await waitFor(() =>
    expect(catchUps().slice(1)).toEqual([
      `/sessions/${LATE}/messages?after_seq=9&limit=1000`,
    ]),
  );
});

test("a read that fails is said by name and can be tried again", async () => {
  // The end of the address of the page that fails.
  let down: string | null = "limit=200";
  answering((path) =>
    down !== null &&
    path.startsWith(`/sessions/${BAD}/messages?tail=1`) &&
    path.endsWith(down)
      ? Promise.reject(new ApiError({ status: 503, title: "Unavailable" }))
      : undefined,
  );
  const retry = () =>
    userEvent.click(screen.getByRole("button", { name: "Retry A bad read" }));
  open(<MultiplexView wid="ws-a" sid={BAD} />);
  expect(
    await screen.findByText("Could not load the messages of A bad read."),
  ).toBeInTheDocument();
  down = "&offset=200";
  await retry();
  await screen.findByText("The latest words");
  expect(screen.queryByText(/Could not load/)).toBeNull();
  await userEvent.click(
    screen.getByRole("button", { name: "Load earlier messages" }),
  );
  expect(
    await screen.findByText("Could not load earlier messages of A bad read."),
  ).toBeInTheDocument();
  down = null;
  await retry();
  await waitFor(() => expect(screen.queryByText(/Could not load/)).toBeNull());
});
