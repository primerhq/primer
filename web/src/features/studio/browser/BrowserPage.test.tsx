import {
  createEvent,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { BrowserPage, modifiersOf, pagePoint } from "./BrowserPage";
import type { BrowserInput, LiveBrowser } from "./use-live-browser";

function makeLive(over: Partial<LiveBrowser> = {}): LiveBrowser {
  return {
    state: { running: true, control: "agent", may_control: true },
    tabs: [],
    frame: null,
    problem: null,
    lost: null,
    send: vi.fn(),
    reconnect: () => undefined,
    clearProblem: () => undefined,
    ...over,
  };
}

const all = (live: LiveBrowser): BrowserInput[] =>
  vi.mocked(live.send).mock.calls.map(([message]) => message);
// What the person did. happy-dom loads a picture as it is drawn, so every
// test with one also has a `shown`.
const sent = (live: LiveBrowser): BrowserInput[] =>
  all(live).filter((message) => message.type !== "shown");

const frameLive = (over: Partial<LiveBrowser> = {}): LiveBrowser =>
  makeLive({
    frame: { data: "abc", width: 800, height: 600 },
    ...over,
  });

// A rect that does not follow the layout: 200 wide on screen, 800 in the page.
const RECT = { left: 0, top: 0, width: 200, height: 300 };

// jsdom measures every element as zero; the page math needs a real rect.
function fakeRect(): Mock<() => DOMRect> {
  return vi
    .spyOn(HTMLImageElement.prototype, "getBoundingClientRect")
    .mockReturnValue(RECT as DOMRect);
}

describe("pagePoint", () => {
  it("counts positions in page units at half size", () => {
    expect(pagePoint(RECT, { width: 800, height: 600 }, 50, 75)).toEqual({
      x: 200,
      y: 150,
    });
  });
});

describe("modifiersOf", () => {
  it("adds Alt 1, Ctrl 2, Meta 4 and Shift 8", () => {
    const base = {
      altKey: false,
      ctrlKey: false,
      metaKey: false,
      shiftKey: false,
    };
    expect(modifiersOf(base)).toBe(0);
    expect(modifiersOf({ ...base, altKey: true })).toBe(1);
    expect(modifiersOf({ ...base, ctrlKey: true })).toBe(2);
    expect(modifiersOf({ ...base, metaKey: true })).toBe(4);
    expect(modifiersOf({ ...base, shiftKey: true })).toBe(8);
    expect(modifiersOf({ ...base, ctrlKey: true, shiftKey: true })).toBe(10);
  });
});

describe("BrowserPage", () => {
  let live: LiveBrowser;

  beforeEach(() => {
    live = frameLive();
  });

  it("marks the root for the shortcut guard and the test id", () => {
    render(<BrowserPage live={live} active />);
    const page = screen.getByTestId("browser-page");
    expect(page).toHaveAttribute("data-terminal-root", "true");
    expect(page).toHaveAttribute(
      "aria-label",
      "Browser page. Press Shift and Escape to leave it.",
    );
  });

  it("asks for the next picture once per picture, also when the same one comes again", () => {
    const { rerender } = render(<BrowserPage live={live} active />);
    expect(all(live)).toEqual([{ type: "shown" }]);
    rerender(
      <BrowserPage live={frameLive({ send: live.send })} active={false} />,
    );
    expect(all(live)).toHaveLength(2);
    const next = { data: "def", width: 800, height: 600 };
    rerender(
      <BrowserPage live={frameLive({ send: live.send, frame: next })} active />,
    );
    // React hears no event while it draws, which is when happy-dom loads a
    // changed picture. A browser loads it after that.
    expect(all(live)).toHaveLength(2);
    const img = screen.getByTestId("browser-page").querySelector("img");
    fireEvent.load(img as HTMLImageElement);
    expect(all(live)).toHaveLength(3);
  });

  it("sends no click without a picture", () => {
    const bare = makeLive();
    render(<BrowserPage live={bare} active />);
    expect(screen.queryByRole("presentation")).toBeNull();
    fireEvent.mouseDown(screen.getByTestId("browser-page"), {
      detail: 1,
      button: 0,
    });
    expect(sent(bare)).toHaveLength(0);
  });

  it.each([
    [1, 1],
    [4, 3],
  ])(
    "click number %i sends down and up as %i at the shown point",
    (detail, clicks) => {
      const img = fakeRect();
      render(<BrowserPage live={live} active />);
      const page = screen.getByTestId("browser-page");
      fireEvent.mouseDown(page, {
        clientX: 50,
        clientY: 75,
        detail,
        button: 0,
      });
      fireEvent.mouseUp(page, { clientX: 50, clientY: 75, detail, button: 0 });
      expect(sent(live)).toEqual([
        expect.objectContaining({
          type: "mouse",
          kind: "down",
          x: 200,
          y: 150,
          button: "left",
          clicks,
        }),
        expect.objectContaining({
          type: "mouse",
          kind: "up",
          x: 200,
          y: 150,
          button: "left",
          clicks,
        }),
      ]);
      img.mockRestore();
    },
  );

  it("a drag sends its moves with the held button and ends outside of the page", async () => {
    const img = fakeRect();
    render(<BrowserPage live={live} active />);
    const page = screen.getByTestId("browser-page");
    fireEvent.mouseDown(page, {
      clientX: 50,
      clientY: 75,
      detail: 1,
      button: 0,
    });
    fireEvent.mouseMove(page, { clientX: 100, clientY: 75, buttons: 1 });
    await waitFor(() => expect(sent(live)).toHaveLength(2));
    fireEvent.mouseUp(document.body, { clientX: 300, clientY: 75, button: 0 });
    expect(sent(live).slice(1)).toEqual([
      expect.objectContaining({ kind: "move", x: 400, button: "left" }),
      expect.objectContaining({ kind: "up", x: 1200, button: "left" }),
    ]);
    img.mockRestore();
  });

  it("keeps the text on Ctrl+X where there is no clipboard", () => {
    Object.defineProperty(navigator, "clipboard", {
      value: undefined,
      configurable: true,
    });
    render(<BrowserPage live={live} active />);
    fireEvent.keyDown(screen.getByTestId("browser-page"), {
      key: "x",
      ctrlKey: true,
    });
    Reflect.deleteProperty(navigator, "clipboard");
    expect(sent(live)).toEqual([{ type: "copy" }]);
  });

  it("the wheel scrolls the page at the shown point", () => {
    const img = fakeRect();
    render(<BrowserPage live={live} active />);
    const page = screen.getByTestId("browser-page");
    const wheel = createEvent.wheel(page, { deltaY: 120 });
    // happy-dom's WheelEvent takes no position from its init.
    Object.defineProperties(wheel, {
      clientX: { value: 50 },
      clientY: { value: 75 },
    });
    fireEvent(page, wheel);
    expect(sent(live)).toEqual([
      expect.objectContaining({ kind: "wheel", x: 200, y: 150, dy: 120 }),
    ]);
    img.mockRestore();
  });

  it("a finger dragged up scrolls down by the page's own measure", () => {
    const img = fakeRect();
    render(<BrowserPage live={live} active />);
    const page = screen.getByTestId("browser-page");
    fireEvent.touchStart(page, { touches: [{ clientX: 50, clientY: 150 }] });
    fireEvent.touchMove(page, { touches: [{ clientX: 50, clientY: 75 }] });
    expect(sent(live)).toEqual([
      expect.objectContaining({
        kind: "wheel",
        x: 200,
        y: 150,
        dx: 0,
        dy: 150,
      }),
    ]);
    img.mockRestore();
  });

  it("Ctrl+X copies and then sends a plain Backspace", () => {
    render(<BrowserPage live={live} active />);
    fireEvent.keyDown(screen.getByTestId("browser-page"), {
      key: "x",
      code: "KeyX",
      ctrlKey: true,
      keyCode: 88,
    });
    expect(sent(live)).toEqual([
      { type: "copy" },
      expect.objectContaining({
        kind: "down",
        key: "Backspace",
        modifiers: 0,
        key_code: 8,
      }),
      expect.objectContaining({
        kind: "up",
        key: "Backspace",
        modifiers: 0,
        key_code: 8,
      }),
    ]);
  });

  it("sends nothing while inactive", () => {
    const img = fakeRect();
    render(<BrowserPage live={live} active={false} />);
    const page = screen.getByTestId("browser-page");
    fireEvent.mouseDown(page, {
      clientX: 50,
      clientY: 75,
      detail: 1,
      button: 0,
    });
    fireEvent.keyDown(page, { key: "a" });
    expect(sent(live)).toHaveLength(0);
    img.mockRestore();
  });

  it("typing a sends a key with the text", () => {
    render(<BrowserPage live={live} active />);
    fireEvent.keyDown(screen.getByTestId("browser-page"), {
      key: "a",
      code: "KeyA",
      keyCode: 65,
    });
    expect(sent(live)).toEqual([
      expect.objectContaining({
        type: "key",
        kind: "down",
        key: "a",
        text: "a",
      }),
    ]);
  });

  it("Ctrl+A sends select_all and no key", () => {
    render(<BrowserPage live={live} active />);
    fireEvent.keyDown(screen.getByTestId("browser-page"), {
      key: "a",
      code: "KeyA",
      ctrlKey: true,
      keyCode: 65,
    });
    fireEvent.keyUp(screen.getByTestId("browser-page"), {
      key: "a",
      code: "KeyA",
      ctrlKey: true,
      keyCode: 65,
    });
    expect(sent(live)).toEqual([{ type: "select_all" }]);
  });

  it("a paste sends the text as one text message", () => {
    render(<BrowserPage live={live} active />);
    fireEvent.paste(screen.getByTestId("browser-page"), {
      clipboardData: { getData: () => "hello page" },
    });
    expect(sent(live)).toEqual([{ type: "text", text: "hello page" }]);
  });

  it("Shift+Escape leaves the page and sends nothing", () => {
    render(<BrowserPage live={live} active />);
    const page = screen.getByTestId("browser-page");
    page.focus();
    expect(document.activeElement).toBe(page);
    fireEvent.keyDown(page, { key: "Escape", shiftKey: true });
    expect(sent(live)).toHaveLength(0);
    expect(document.activeElement).not.toBe(page);
  });
});
