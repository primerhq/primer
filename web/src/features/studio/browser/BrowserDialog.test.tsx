import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserDialog } from "./BrowserDialog";
import { ApiError, apiGet, apiPost } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { drawn } from "@/test/drawn";
import type { LiveBrowser } from "./use-live-browser";

vi.mock("@/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/api/client")>();
  return { ...actual, apiGet: vi.fn(), apiPost: vi.fn() };
});

const mockedGet = vi.mocked(apiGet);
const mockedPost = vi.mocked(apiPost);

const sessionRow = {
  id: "sess-1",
  workspace_id: "ws-1",
  name: "Browser session",
  status: "paused",
  turn_no: 1,
  pause_requested: false,
  binding: { kind: "agent", agent_id: "agent-1" },
};

function makeLive(over: Partial<LiveBrowser> = {}): LiveBrowser {
  return {
    state: { running: true, control: "agent", may_control: true },
    tabs: [],
    frame: null,
    problem: null,
    lost: null,
    send: vi.fn(),
    reconnect: vi.fn(),
    clearProblem: vi.fn(),
    ...over,
  };
}

const liveRef: { current: LiveBrowser } = { current: makeLive() };

vi.mock("./use-live-browser", () => ({
  useLiveBrowser: () => liveRef.current,
}));

function AddressProbe() {
  const { search } = useLocation();
  return <span data-testid="address">{search}</span>;
}

function show(path = "/studio?browser=sess-1") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <AddressProbe />
        <BrowserDialog />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}

// The session row and the open questions the dialog reads.
function serve(over: object, ...reads: object[][]) {
  let read = 0;
  mockedGet.mockImplementation(async (asked: string) => {
    if (asked === "/sessions/sess-1") return { ...sessionRow, ...over };
    const items = reads[Math.min(read++, reads.length - 1)] ?? [];
    return { items };
  });
}

const asks = {
  session_id: "sess-1",
  kind: "ask_user",
  tool_call_id: "tc-ask",
  gate_id: "g-ask",
  event_key: "ask_user:sess-1:tc-ask",
  prompt: "Which environment?",
  resume_metadata: {},
};

const person = { running: true, control: "person" as const, may_control: true };

beforeEach(() => {
  liveRef.current = makeLive();
  mockedGet.mockReset();
  mockedPost.mockReset();
  mockedGet.mockImplementation(async (asked: string) => {
    if (asked === "/sessions/sess-1") return sessionRow;
    if (asked.startsWith("/workspaces/ws-1/sessions/sess-1/yields/pending")) {
      return { items: [] };
    }
    return {};
  });
  mockedPost.mockResolvedValue({});
});

describe("BrowserDialog state lines", () => {
  it.each([
    [
      { control: "agent" as const, may_control: true },
      "The agent is working.",
      "Take control",
    ],
    [
      { control: "person" as const, may_control: true },
      "You have the browser. The agent is paused.",
      "Hand back",
    ],
    [
      { control: "approval" as const, may_control: true },
      "The agent waits for your approval. Decide that first.",
      null,
    ],
    [
      { control: "ended" as const, may_control: true },
      "The agent has finished.",
      null,
    ],
    [
      { control: "agent" as const, may_control: false },
      "You can watch. Only an admin can take control here.",
      null,
    ],
    [
      { control: "person" as const, may_control: false },
      "The agent is paused.",
      null,
    ],
    [
      { control: "person" as const, may_control: true, running: false },
      "The agent is paused.",
      "Hand back",
    ],
    [
      { control: "agent" as const, may_control: true, running: false },
      "The agent is working.",
      null,
    ],
  ])("control %s says '%s' with the button %s", async (state, line, button) => {
    liveRef.current = makeLive({
      state: { running: true, ...state },
    });
    show();
    expect(await screen.findByText(line)).toBeInTheDocument();
    if (button == null) {
      // Neither control exists: Take control and Hand back.
      expect(screen.queryByRole("button", { name: "Take control" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Hand back" })).toBeNull();
    } else {
      expect(
        await screen.findByRole("button", { name: button }),
      ).toBeInTheDocument();
    }
  });
});

describe("BrowserDialog controls", () => {
  it("an idle session is not said to be working", async () => {
    serve({ status: "waiting", turn_status: "idle" });
    show();
    expect(
      await screen.findByText("The agent is not working now."),
    ).toBeInTheDocument();
  });

  it.each([
    ["no pause asked for", { status: "waiting", pause_requested: false }, 1],
    ["a pause asked for", { status: "waiting", pause_requested: true }, 0],
    ["a paused session", { status: "paused", pause_requested: false }, 0],
  ])("over an approval with %s", async (_name, over, buttons) => {
    liveRef.current = makeLive({
      state: { running: true, control: "approval", may_control: true },
    });
    serve(over);
    const client = show();
    await drawn(client, queryKeys.session("sess-1"));
    expect(
      screen.queryAllByRole("button", { name: "Take control" }),
    ).toHaveLength(buttons);
  });

  it("Take control asks the server for it", async () => {
    show();
    await userEvent.click(
      await screen.findByRole("button", { name: "Take control" }),
    );
    expect(mockedPost).toHaveBeenCalledWith(
      "/sessions/sess-1/browser/take_control",
      {},
    );
  });

  it.each([true, false])(
    "Clear sign-ins is sent once confirmed, browser open: %s",
    async (running) => {
      liveRef.current = makeLive({ state: { ...person, running } });
      show();
      await userEvent.click(
        await screen.findByRole("button", { name: "Clear sign-ins" }),
      );
      expect(liveRef.current.send).not.toHaveBeenCalled();
      const confirm = await screen.findByRole("dialog", {
        name: "Clear sign-ins",
      });
      await userEvent.click(
        within(confirm).getByRole("button", { name: "Clear sign-ins" }),
      );
      expect(liveRef.current.send).toHaveBeenCalledWith({
        type: "clear_sign_ins",
      });
    },
  );

  it("a lost connection leaves nothing of the page to use", async () => {
    liveRef.current = makeLive({ state: person, lost: "Connection lost." });
    show();
    expect(await screen.findByLabelText("Address")).toHaveAttribute("readonly");
    expect(screen.queryByRole("button", { name: "Clear sign-ins" })).toBeNull();
  });

  it("Reconnect asks for a new connection", async () => {
    liveRef.current = makeLive({ lost: "Connection lost." });
    show();
    await userEvent.click(
      await screen.findByRole("button", { name: "Reconnect" }),
    );
    expect(liveRef.current.reconnect).toHaveBeenCalled();
  });

  it.each([
    ["the person drives", "person" as const, 1],
    ["only watching", "agent" as const, 0],
  ])("Escape in the page while %s", async (_name, control, dialogs) => {
    liveRef.current = makeLive({
      state: { running: true, control, may_control: true },
    });
    show();
    (await screen.findByTestId("browser-page")).focus();
    await userEvent.keyboard("{Escape}");
    await waitFor(() =>
      expect(screen.queryAllByRole("dialog")).toHaveLength(dialogs),
    );
  });
});

describe("BrowserDialog hand back", () => {
  it("a question that opened since the last read gets the words", async () => {
    liveRef.current = makeLive({ state: person });
    serve({}, [], [asks]);
    const client = show();
    await drawn(client, queryKeys.sessionGates("ws-1", "sess-1"));
    await userEvent.click(screen.getByRole("button", { name: "Hand back" }));
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/sessions/sess-1/ask_user/respond",
        expect.objectContaining({ tool_call_id: "tc-ask" }),
      ),
    );
  });

  it("a question with a waiting pause posts resume first, then the answer", async () => {
    liveRef.current = makeLive({
      state: { running: true, control: "person", may_control: true },
    });
    mockedGet.mockImplementation(async (asked: string) => {
      if (asked === "/sessions/sess-1")
        return { ...sessionRow, pause_requested: true };
      if (asked.startsWith("/workspaces/ws-1/sessions/sess-1/yields/pending")) {
        return {
          items: [
            {
              session_id: "sess-1",
              kind: "ask_user",
              tool_call_id: "tc-ask",
              gate_id: "g-ask",
              event_key: "ask_user:sess-1:tc-ask",
              prompt: "Which environment?",
              resume_metadata: {},
            },
          ],
        };
      }
      return {};
    });
    show();
    await screen.findByText("The agent asks: Which environment?");
    await userEvent.click(screen.getByRole("button", { name: "Hand back" }));
    await waitFor(() =>
      expect(mockedPost.mock.calls).toEqual([
        ["/workspaces/ws-1/sessions/sess-1/resume", {}],
        [
          "/sessions/sess-1/ask_user/respond",
          {
            tool_call_id: "tc-ask",
            response:
              "I am done with the browser. Look at the page again before you go on.",
            gate_id: "g-ask",
          },
        ],
      ]),
    );
  });

  it("without a question it posts the steer message", async () => {
    liveRef.current = makeLive({
      state: { running: true, control: "person", may_control: true },
    });
    show();
    await userEvent.click(
      await screen.findByRole("button", { name: "Hand back" }),
    );
    await waitFor(() =>
      expect(mockedPost).toHaveBeenCalledWith(
        "/workspaces/ws-1/sessions/sess-1/steer",
        {
          instruction:
            "I am done with the browser. Look at the page again before you go on.",
        },
      ),
    );
  });

  it("an error keeps the pop-up open and shows the words", async () => {
    liveRef.current = makeLive({
      state: { running: true, control: "person", may_control: true },
    });
    mockedPost.mockRejectedValue(
      new ApiError({
        status: 409,
        title: "conflict",
        detail: "The agent has finished.",
      }),
    );
    show();
    await userEvent.click(
      await screen.findByRole("button", { name: "Hand back" }),
    );
    expect(
      await screen.findByText("The agent has finished."),
    ).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("a question with choices lifts the pause, closes and is answered on its card", async () => {
    liveRef.current = makeLive({
      state: { running: true, control: "person", may_control: true },
    });
    mockedGet.mockImplementation(async (asked: string) => {
      if (asked === "/sessions/sess-1")
        return { ...sessionRow, status: "running", pause_requested: true };
      if (asked.startsWith("/workspaces/ws-1/sessions/sess-1/yields/pending")) {
        return {
          items: [
            {
              session_id: "sess-1",
              kind: "ask_user",
              tool_call_id: "tc-ask",
              gate_id: "g-ask",
              event_key: "ask_user:sess-1:tc-ask",
              prompt: "Pick one",
              resume_metadata: { choices: [{ label: "yes" }] },
            },
          ],
        };
      }
      return {};
    });
    show();
    await screen.findByText("The agent asks: Pick one");
    expect(screen.queryByLabelText("What to tell the agent")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Hand back" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(mockedPost.mock.calls).toEqual([
      ["/workspaces/ws-1/sessions/sess-1/resume", {}],
    ]);
  });
});

describe("BrowserDialog address", () => {
  it("example.com goes out as https://example.com", async () => {
    liveRef.current = makeLive({
      state: { running: true, control: "person", may_control: true },
    });
    show();
    const input = await screen.findByLabelText("Address");
    await userEvent.clear(input);
    await userEvent.type(input, "example.com");
    fireEvent.submit(input.closest("form") as HTMLFormElement);
    expect(liveRef.current.send).toHaveBeenCalledWith({
      type: "go",
      url: "https://example.com",
    });
  });

  it("an address with a scheme goes out as it is", async () => {
    liveRef.current = makeLive({
      state: { running: true, control: "person", may_control: true },
    });
    show();
    const input = await screen.findByLabelText("Address");
    await userEvent.clear(input);
    await userEvent.type(input, "http://example.com/x");
    fireEvent.submit(input.closest("form") as HTMLFormElement);
    expect(liveRef.current.send).toHaveBeenCalledWith({
      type: "go",
      url: "http://example.com/x",
    });
  });

  it("closing removes the address parameter", async () => {
    liveRef.current = makeLive({
      state: { running: true, control: "agent", may_control: true },
    });
    show();
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(screen.getByTestId("address")).toHaveTextContent("?browser=sess-1");
    await userEvent.click(screen.getByLabelText("Close"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByTestId("address")).not.toHaveTextContent("browser=");
  });
});
