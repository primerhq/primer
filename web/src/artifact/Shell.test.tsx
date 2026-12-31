import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Need } from "@/artifact/calls";
import { connectFrame, type PageError } from "@/artifact/frame-port";
import { type OpenedArtifact, Shell } from "@/artifact/Shell";

vi.mock("@/artifact/frame-port", async (original) => ({
  ...(await original<typeof import("@/artifact/frame-port")>()),
  connectFrame: vi.fn(),
}));

const connect = vi.mocked(connectFrame);
const openWindow = vi.fn();
const fetched = vi.fn();
const pageWindow = {} as Window;

const PAGE: OpenedArtifact = {
  id: "page-1",
  title: "Sales",
  author: "ann",
  version: 3,
  content_url: "/a/_content/t/index.html",
  viewer: "bob",
  level: "read",
};

function answer(body: unknown, status = 200) {
  fetched.mockResolvedValue(new Response(JSON.stringify(body), { status }));
}

/** Answer by path, and the opened page for every other one. */
function serve(routes: Record<string, () => Response>) {
  fetched.mockImplementation(async (address: string | URL) => {
    const { pathname } = new URL(address, window.location.origin);
    return routes[pathname]?.() ?? new Response(JSON.stringify(PAGE));
  });
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

const AGENT: Need = { kind: "agent", id: "report" };
const READ: Need = { kind: "api", method: "GET", path: "/v1/agents" };
const EVERYTHING: Need = { kind: "everything" };
const needed = (missing: Need[]) => () =>
  json({ extensions: { code: "permission-needed", missing } }, 403);
const passed = (live: number | null) => () =>
  json({ token: "primer_pass_1", expires_in: 600, live });

function say(data: unknown, source: Window) {
  act(() => {
    window.dispatchEvent(
      new MessageEvent("message", {
        data,
        source: source as unknown as MessageEventSource,
      }),
    );
  });
}

/** Show the page and let it ask for its port. Answers what the shell does for it. */
async function shown() {
  render(<Shell path="/a/sales" />);
  const frame = await screen.findByTitle("Sales");
  Object.defineProperty(frame, "contentWindow", { value: pageWindow });
  say("primer-hello", pageWindow);
  const handlers = connect.mock.calls[0]?.[1];
  const part = vi.fn();
  const call = { signal: new AbortController().signal, part };
  return {
    viewer: () => handlers?.viewer?.(undefined, call),
    open: (address: unknown) => handlers?.open?.(address, call),
    /** Read the agents, and what became of it: the status, or the code of the refusal. */
    fetch: async () => {
      const request = { path: "/v1/agents", method: "GET", headers: [] };
      try {
        await handlers?.fetch?.(request, call);
        return part.mock.calls[0]?.[0].status;
      } catch (error) {
        return (error as PageError).code;
      }
    },
    /** Call a tool, and what became of it: the answer, or the code of the refusal. */
    tool: async (signal = call.signal) => {
      const request = { tool: "send", arguments: { to: "x" } };
      try {
        return await handlers?.tool?.(request, { ...call, signal });
      } catch (error) {
        return (error as PageError).code;
      }
    },
  };
}

function clickedJustNow(isActive: boolean) {
  vi.stubGlobal("navigator", { ...navigator, userActivation: { isActive } });
}

beforeEach(() => {
  connect.mockReset();
  connect.mockImplementation(() => vi.fn());
  openWindow.mockReset();
  fetched.mockReset();
  answer(PAGE);
  vi.stubGlobal("fetch", fetched);
  vi.stubGlobal("open", openWindow);
});

afterEach(() => {
  for (const rule of document.head.querySelectorAll("meta")) rule.remove();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("Shell", () => {
  it("shows who made the page, and the page in a sealed frame", async () => {
    render(<Shell path="/a/sales" />);

    expect(
      await screen.findByRole("heading", { name: "Sales" }),
    ).toBeInTheDocument();
    expect(fetched.mock.calls[0]?.[0]).toBe("/a/_open/sales");
    expect(screen.getByText("by ann")).toBeInTheDocument();
    expect(screen.queryByText("Draft")).not.toBeInTheDocument();
    await waitFor(() => expect(document.title).toBe("Sales"));
    const frame = screen.getByTitle("Sales");
    expect(frame).toHaveAttribute("src", PAGE.content_url);
    expect(frame.getAttribute("sandbox")).not.toMatch(
      /allow-(same-origin|popups|top-navigation)/,
    );
  });

  it("keeps the frame to this page", async () => {
    render(<Shell path="/a/sales" />);
    await screen.findByTitle("Sales");

    const rule = document.head.querySelector("meta[http-equiv]");
    expect(rule).toHaveAttribute("http-equiv", "Content-Security-Policy");
    expect(rule).toHaveAttribute(
      "content",
      `frame-src ${window.location.host}/a/_content/t/`,
    );
  });

  it("marks a draft", async () => {
    answer({ ...PAGE, version: null });
    render(<Shell path="/a/_draft/page-1" />);

    expect(await screen.findByText("Draft")).toBeInTheDocument();
    expect(fetched.mock.calls[0]?.[0]).toBe("/a/_open/_draft/page-1");
  });

  it("says why there is no page", async () => {
    answer({ detail: "This page is not published yet." }, 404);
    render(<Shell path="/a/sales" />);

    expect(
      await screen.findByText("This page is not published yet."),
    ).toBeInTheDocument();
    expect(screen.queryByTitle("Sales")).not.toBeInTheDocument();
  });

  it("says when the server cannot be reached", async () => {
    fetched.mockRejectedValue(new TypeError("Failed to fetch"));
    render(<Shell path="/a/sales" />);

    expect(
      await screen.findByText("primer cannot be reached."),
    ).toBeInTheDocument();
  });

  it("sends somebody who is not signed in to sign in, and back", async () => {
    const leave = vi
      .spyOn(window.location, "replace")
      .mockImplementation(() => {});
    answer({ detail: "Your session has ended; sign in again." }, 401);
    render(<Shell path="/a/sales" />);

    await waitFor(() =>
      expect(leave).toHaveBeenCalledWith("/console/?return_to=%2Fa%2Fsales"),
    );
  });

  it("tells the page who is looking", async () => {
    const page = await shown();
    expect(page.viewer()).toEqual({ name: "bob" });
  });

  it("gives each document a port of its own, and nobody else one", async () => {
    await shown();
    const closeFirst = connect.mock.results[0]?.value;
    expect(closeFirst).not.toHaveBeenCalled();

    say("primer-hello", {} as Window);
    say("something else", pageWindow);
    expect(connect).toHaveBeenCalledTimes(1);

    say("primer-hello", pageWindow);
    expect(connect).toHaveBeenCalledTimes(2);
    expect(closeFirst).toHaveBeenCalledTimes(1);
  });

  it("asks before another site opens, once per site", async () => {
    const page = await shown();
    const user = userEvent.setup();
    clickedJustNow(true);

    act(() => void page.open("https://example.com/?q=1"));
    const open = screen.getByRole("button", { name: "Open" });
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "https://example.com/?q=1",
    );
    expect(open).toBeDisabled();
    expect(openWindow).not.toHaveBeenCalled();
    await waitFor(() => expect(open).toBeEnabled());
    await user.click(open);
    expect(openWindow).toHaveBeenLastCalledWith(
      "https://example.com/?q=1",
      "_blank",
      "noopener,noreferrer",
    );

    act(() => void page.open("https://example.com/two"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(openWindow).toHaveBeenCalledTimes(2);

    act(() => void page.open("https://other.example/"));
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "https://other.example/",
    );
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(openWindow).toHaveBeenCalledTimes(2);
  });

  it("never changes what it asks about", async () => {
    const page = await shown();
    const user = userEvent.setup();
    clickedJustNow(true);
    act(() => void page.open("https://good.example/"));

    expect(() => page.open("https://evil.example/?what=you-typed")).toThrow(
      "one at a time",
    );

    expect(screen.getByRole("dialog")).toHaveTextContent(
      "https://good.example/",
    );
    const open = screen.getByRole("button", { name: "Open" });
    await waitFor(() => expect(open).toBeEnabled());
    await user.click(open);
    expect(openWindow.mock.calls.map(([address]) => address)).toEqual([
      "https://good.example/",
    ]);
  });

  it("does nothing without a click, also for a site that was agreed to", async () => {
    const page = await shown();
    const user = userEvent.setup();
    clickedJustNow(true);
    act(() => void page.open("https://example.com/"));
    const open = screen.getByRole("button", { name: "Open" });
    await waitFor(() => expect(open).toBeEnabled());
    await user.click(open);

    clickedJustNow(false);
    expect(() => page.open("https://example.com/two")).toThrow("on a click");
    expect(() => page.open("https://other.example/")).toThrow("on a click");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(openWindow).toHaveBeenCalledTimes(1);
  });

  it("takes a yes to one email for that email only", async () => {
    const leave = vi
      .spyOn(window.location, "href", "set")
      .mockImplementation(() => {});
    const page = await shown();
    const user = userEvent.setup();
    clickedJustNow(true);
    const yesTo = async (address: string, title: string) => {
      act(() => void page.open(address));
      expect(screen.getByRole("dialog", { name: title })).toHaveTextContent(
        address,
      );
      const open = screen.getByRole("button", { name: "Open" });
      await waitFor(() => expect(open).toBeEnabled());
      await user.click(open);
    };

    await yesTo("mailto:example.com", "Write an email?");
    await yesTo("mailto:?to=ann@example.com", "Write an email?");
    await yesTo("mailto:?to=eve@example.com", "Write an email?");
    await yesTo("https://example.com/", "Open example.com?");
    expect(leave).toHaveBeenCalledTimes(3);
    expect(openWindow).toHaveBeenCalledTimes(1);
  });

  it.each([
    "javascript:alert(1)",
    "data:text/html,x",
    "nowhere",
    5,
    "http://localhost/a/_content/t/other.html",
    "https://another-name.example//a/%5Fcontent/t/other.html",
    "http://localhost/console/?return_to=%2Fa%2F_content%2Ft%2Fother.html",
    "http://localhost/console/?return_to=%2Fa%2F.%2F%255Fcontent%2Ft%2Fother.html",
  ])("opens no %s", async (address) => {
    const page = await shown();
    clickedJustNow(true);
    expect(() => page.open(address)).toThrow("cannot be opened");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});

describe("a page that calls primer", () => {
  const permission = { name: "Let this page use primer as you?" };

  it("asks the viewer in plain words, and goes on after a yes", async () => {
    let allowed = false;
    serve({
      "/a/_pass/page-1": () =>
        allowed ? passed(3)() : needed([READ, AGENT, EVERYTHING])(),
      "/a/_permission/page-1": () => {
        allowed = true;
        return new Response(null, { status: 204 });
      },
    });
    const page = await shown();
    const status = page.fetch();

    const question = await screen.findByRole("dialog", permission);
    expect(question).toHaveTextContent("Sales");
    expect(screen.getByText("Made by")).toHaveTextContent(/^Made by ann$/);
    const items = within(question).getAllByRole("listitem");
    expect(items.map((item) => item.textContent)).toEqual([
      "Do anything you can do in primer",
      "Run the agent report",
      "Read /v1/agents",
    ]);
    expect(question).toHaveTextContent("This is everything you can do");
    expect(question).toHaveTextContent("You can take this back");
    const allow = screen.getByRole("button", { name: "Allow" });
    expect(allow).toBeDisabled();
    await waitFor(() => expect(allow).toBeEnabled());
    await userEvent.click(allow);

    expect(await status).toBe(200);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("asks one thing at a time", async () => {
    serve({ "/a/_pass/page-1": needed([AGENT]) });
    const page = await shown();
    clickedJustNow(true);
    act(() => void page.open("https://good.example/"));
    const status = page.fetch();
    await waitFor(() => expect(fetched).toHaveBeenCalledTimes(2));
    await act(async () => {});
    expect(screen.getAllByRole("dialog")).toHaveLength(1);

    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    const question = await screen.findByRole("dialog", permission);
    expect(within(question).getByText("Allow")).toBeDisabled();
    expect(() => page.open("https://other.example/")).toThrow("one at a time");
    await userEvent.click(screen.getByRole("button", { name: "Not now" }));
    expect(await status).toBe("not-allowed");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it.each(["Not now", "Close", "Escape"])(
    "takes %s for a no",
    async (answered) => {
      serve({ "/a/_pass/page-1": needed([AGENT]) });
      const page = await shown();
      const status = page.fetch();
      await screen.findByRole("dialog", permission);

      if (answered === "Escape") await userEvent.keyboard("{Escape}");
      else
        await userEvent.click(screen.getByRole("button", { name: answered }));

      expect(await status).toBe("not-allowed");
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    },
  );

  it.each([
    ["Approve", "sent"],
    ["Close", "rejected"],
  ])("asks about a call, and takes %s for its answer", async (name, became) => {
    const asked = { tool: "send", arguments: { to: "x" }, reason: null };
    serve({
      "/a/_pass/page-1": passed(3),
      "/v1/page/tool": () => json({ ...asked, challenge: "c-1" }, 202),
      "/a/_approve/page-1": () => json("sent"),
    });
    const page = await shown();
    const answered = page.tool();

    const popup = await screen.findByRole("dialog", {
      name: "Allow this call?",
    });
    expect(popup).toHaveTextContent("Sales");
    expect(screen.getByLabelText("Arguments")).toHaveTextContent('"to": "x"');
    await waitFor(() => expect(screen.getByText("Approve")).toBeEnabled());
    await userEvent.click(screen.getByRole("button", { name }));

    expect(await answered).toBe(became);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("puts no question in the place of one the page took back", async () => {
    const answers = ["first", "second"];
    serve({
      "/a/_pass/page-1": passed(3),
      "/v1/page/tool": () =>
        json(
          { tool: answers.shift(), arguments: {}, reason: null, challenge: "" },
          202,
        ),
      "/a/_approve/page-1": () => json("sent"),
    });
    const page = await shown();
    const leaving = new AbortController();
    void page.tool(leaving.signal);
    const name = { name: "Allow this call?" };
    expect(await screen.findByRole("dialog", name)).toHaveTextContent("first");
    const second = page.tool();
    await act(async () => {});

    act(() => leaving.abort());
    expect(screen.queryByRole("dialog", name)).not.toBeInTheDocument();
    expect(
      screen.getByRole("dialog", { name: "You are not asked this any more" }),
    ).toBeVisible();
    await userEvent.click(screen.getByText("Close"));

    expect(await screen.findByRole("dialog", name)).toHaveTextContent("second");
    await waitFor(() => expect(screen.getByText("Approve")).toBeEnabled());
    await userEvent.click(screen.getByText("Approve"));
    expect(await second).toBe("sent");
  });

  it("lets the viewer stop a page that asks again after a no", async () => {
    const back = vi.fn(() => new Response(null, { status: 204 }));
    serve({
      "/a/_pass/page-1": passed(3),
      "/a/_permission/page-1": back,
      "/v1/page/tool": () =>
        json({ tool: "send", arguments: {}, reason: null, challenge: "" }, 202),
      "/a/_approve/page-1": () => new Response(null, { status: 204 }),
    });
    const page = await shown();
    const calls = [page.tool(), page.tool(), page.tool()];
    const press = async (button: string) => {
      const found = await screen.findByRole("button", { name: button });
      await waitFor(() => expect(found).toBeEnabled());
      await userEvent.click(found);
    };

    await press("Reject");
    await press("Reject all and stop this page");

    expect(await Promise.all(calls)).toEqual(Array(3).fill("rejected"));
    await waitFor(() => expect(back).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(await page.tool()).toBe("not-allowed");
  });

  it("lets the viewer stop a page that takes each question back", async () => {
    const back = vi.fn(() => json({}, 500));
    serve({
      "/a/_pass/page-1": passed(3),
      "/a/_permission/page-1": back,
      "/v1/page/tool": () =>
        json({ tool: "send", arguments: {}, reason: null, challenge: "" }, 202),
    });
    const page = await shown();
    const leaving = new AbortController();
    void page.tool(leaving.signal);
    await screen.findByRole("dialog", { name: "Allow this call?" });
    expect(screen.queryByText("Stop this page")).not.toBeInTheDocument();
    act(() => leaving.abort());

    await userEvent.click(await screen.findByText("Stop this page"));

    expect(back).toHaveBeenCalledTimes(1);
    expect(
      await screen.findByRole("dialog", {
        name: "The page is stopped for now",
      }),
    ).toHaveTextContent("primer could not take back what you allow it");
    expect(await page.tool()).toBe("not-allowed");
  });

  it("asks a visitor to sign in, and brings them back", async () => {
    const leave = vi
      .spyOn(window.location, "replace")
      .mockImplementation(() => {});
    serve({ "/a/_pass/page-1": () => json({}, 401) });
    const page = await shown();
    const status = page.fetch();

    await screen.findByRole("dialog", { name: "Sign in to go on?" });
    expect(leave).not.toHaveBeenCalled();
    const signIn = screen.getByRole("button", { name: "Sign in" });
    await waitFor(() => expect(signIn).toBeEnabled());
    await userEvent.click(signIn);

    expect(leave).toHaveBeenCalledWith("/console/?return_to=%2Fa%2Fsales");
    expect(await status).toBe("signed-out");
  });

  it("shows what is allowed in the bar, and takes it back", async () => {
    let items = [AGENT];
    const back = vi.fn(() => {
      items = [];
      return new Response(null, { status: 204 });
    });
    await shown();
    fetched.mockImplementation(async (_address, init?: RequestInit) =>
      init?.method === "DELETE" ? back() : json(items),
    );

    await userEvent.click(
      screen.getByRole("button", { name: "What this page may do" }),
    );
    expect(await screen.findByRole("listitem")).toHaveTextContent(
      "Run the agent report",
    );
    await userEvent.click(screen.getByRole("button", { name: "Take back" }));

    expect(
      await screen.findByText(
        "You do not allow this page to do anything in primer.",
      ),
    ).toBeVisible();
    expect(back).toHaveBeenCalledTimes(1);
  });

  it("has nothing to take back for a visitor without a session", async () => {
    answer({ ...PAGE, viewer: null });
    await shown();
    expect(
      screen.queryByRole("button", { name: "What this page may do" }),
    ).not.toBeInTheDocument();
  });

  it.each([
    [3, 4, true],
    [3, 3, false],
    [null, 4, false],
  ])(
    "with %s on the screen and %s live offers the newest: %s",
    async (version, live, offered) => {
      serve({
        "/a/_open/sales": () => json({ ...PAGE, version }),
        "/a/_pass/page-1": passed(live),
      });
      const page = await shown();
      await act(async () => {
        expect(await page.fetch()).toBe(200);
      });
      expect(
        screen.queryAllByRole("button", { name: "Load the newest" }),
      ).toHaveLength(offered ? 1 : 0);
    },
  );
});
