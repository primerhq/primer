import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { connectFrame } from "@/artifact/frame-port";
import { type OpenedArtifact, Shell } from "@/artifact/Shell";

vi.mock("@/artifact/frame-port", () => ({ connectFrame: vi.fn() }));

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
  needs: [],
  viewer: "bob",
  level: "read",
};

function answer(body: unknown, status = 200) {
  fetched.mockResolvedValue(new Response(JSON.stringify(body), { status }));
}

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
  return {
    viewer: () => handlers?.viewer?.(undefined),
    open: (address: unknown) => handlers?.open?.(address),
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
    expect(document.title).toBe("Sales");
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

  it.each([
    "javascript:alert(1)",
    "data:text/html,x",
    "nowhere",
    5,
    "http://localhost/a/_content/t/other.html",
    "https://another-name.example//a/%5Fcontent/t/other.html",
  ])("opens no %s", async (address) => {
    const page = await shown();
    clickedJustNow(true);
    expect(() => page.open(address)).toThrow("cannot be opened");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});
