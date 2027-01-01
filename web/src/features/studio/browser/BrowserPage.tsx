import {
  type ClipboardEvent,
  type KeyboardEvent,
  type MouseEvent,
  type TouchEvent,
  useCallback,
  useEffect,
  useRef,
} from "react";
import { Skeleton } from "@/components/ui";
import type { LiveBrowser } from "./use-live-browser";

// The live page itself: the picture out, the person's hands in. Everything
// below only acts while `active`; a hidden window sends no `shown`, so the
// server stops the pictures by itself.
const MAX_TEXT = 100_000;

export function pagePoint(
  rect: { left: number; top: number; width: number; height: number },
  frame: { width: number; height: number },
  clientX: number,
  clientY: number,
): { x: number; y: number } {
  return {
    x: Math.round(((clientX - rect.left) * frame.width) / rect.width),
    y: Math.round(((clientY - rect.top) * frame.height) / rect.height),
  };
}

export function modifiersOf(e: {
  altKey: boolean;
  ctrlKey: boolean;
  metaKey: boolean;
  shiftKey: boolean;
}): number {
  return (
    (e.altKey ? 1 : 0) +
    (e.ctrlKey ? 2 : 0) +
    (e.metaKey ? 4 : 0) +
    (e.shiftKey ? 8 : 0)
  );
}

type HeldButton = "none" | "left" | "middle" | "right";

// The button held during a move: without it a drag selects nothing.
function heldOf(e: { buttons: number }): HeldButton {
  if (e.buttons & 1) return "left";
  if (e.buttons & 4) return "middle";
  return e.buttons & 2 ? "right" : "none";
}

function buttonOf(e: { button: number }): HeldButton {
  if (e.button === 0) return "left";
  if (e.button === 1) return "middle";
  if (e.button === 2) return "right";
  return "none";
}

// The text a "key" message carries: only on down, Enter as "\r", and a
// character only when no system shortcut is held (both Ctrl and Alt is
// AltGr, which does type).
function keyText(e: KeyboardEvent): string {
  if (e.key === "Enter") return "\r";
  const held = e.ctrlKey || e.metaKey;
  if (e.key.length === 1 && (!held || (e.ctrlKey && e.altKey))) return e.key;
  return "";
}

export function BrowserPage({
  live,
  active,
}: {
  live: LiveBrowser;
  active: boolean;
}) {
  const rootRef = useRef<HTMLDivElement>(null);
  const imgRef = useRef<HTMLImageElement>(null);
  // The last move, sent at most once per animation frame.
  const movePending = useRef<{
    clientX: number;
    clientY: number;
    button: HeldButton;
    modifiers: number;
  } | null>(null);
  const moveFrame = useRef<number | null>(null);
  const touchLast = useRef<{ x: number; y: number } | null>(null);

  const { frame, send } = live;
  const before = useRef<LiveBrowser["frame"]>(null);

  // `shown` asks for the next picture. A hidden window does not ask; it asks
  // again when it comes back.
  const shown = useCallback((): void => {
    if (document.visibilityState === "visible") send({ type: "shown" });
  }, [send]);
  useEffect(() => {
    document.addEventListener("visibilitychange", shown);
    return () => document.removeEventListener("visibilitychange", shown);
  }, [shown]);
  // The same picture twice loads nothing, so it is confirmed here.
  useEffect(() => {
    const last = before.current;
    before.current = frame;
    if (frame != null && last !== frame && last?.data === frame.data) shown();
  }, [frame, shown]);

  // The wheel is a real listener: React's own wheel is passive.
  useEffect(() => {
    const root = rootRef.current;
    if (root == null) return undefined;
    const onWheel = (e: WheelEvent): void => {
      if (!active) return;
      e.preventDefault();
      const rect = imgRef.current?.getBoundingClientRect();
      if (frame != null && rect != null && rect.width > 0 && rect.height > 0) {
        send({
          type: "mouse",
          kind: "wheel",
          ...pagePoint(rect, frame, e.clientX, e.clientY),
          button: "none",
          clicks: 0,
          dx: e.deltaX,
          dy: e.deltaY,
          modifiers: modifiersOf(e),
        });
      }
    };
    root.addEventListener("wheel", onWheel, { passive: false });
    return () => root.removeEventListener("wheel", onWheel);
  }, [active, frame, send]);

  useEffect(
    () => () => {
      if (moveFrame.current != null) cancelAnimationFrame(moveFrame.current);
    },
    [],
  );

  const sendMouse = (
    e: {
      clientX: number;
      clientY: number;
      altKey: boolean;
      ctrlKey: boolean;
      metaKey: boolean;
      shiftKey: boolean;
    },
    kind: "down" | "up",
    button: HeldButton,
    clicks: number,
  ): void => {
    const rect = imgRef.current?.getBoundingClientRect();
    if (frame == null || rect == null) return;
    send({
      type: "mouse",
      kind,
      ...pagePoint(rect, frame, e.clientX, e.clientY),
      button,
      clicks: Math.min(clicks, 3), // the server takes at most a triple click
      dx: 0,
      dy: 0,
      modifiers: modifiersOf(e),
    });
  };

  const onMouseDown = (e: MouseEvent): void => {
    rootRef.current?.focus();
    if (!active) return;
    e.preventDefault();
    const button = buttonOf(e);
    sendMouse(e, "down", button, e.detail);
    // On the window: a drag may end outside of the page.
    window.addEventListener(
      "mouseup",
      (up) => sendMouse(up, "up", button, up.detail),
      { once: true },
    );
  };

  // At most one move per frame; the last position of the frame wins.
  const onMouseMove = (e: MouseEvent): void => {
    if (!active) return;
    movePending.current = {
      clientX: e.clientX,
      clientY: e.clientY,
      button: heldOf(e),
      modifiers: modifiersOf(e),
    };
    if (moveFrame.current != null) return;
    moveFrame.current = requestAnimationFrame(() => {
      moveFrame.current = null;
      const point = movePending.current;
      movePending.current = null;
      if (point == null) return;
      const rect = imgRef.current?.getBoundingClientRect();
      if (frame == null || rect == null) return;
      send({
        type: "mouse",
        kind: "move",
        ...pagePoint(rect, frame, point.clientX, point.clientY),
        button: point.button,
        clicks: 0,
        dx: 0,
        dy: 0,
        modifiers: point.modifiers,
      });
    });
  };

  const onTouchStart = (e: TouchEvent): void => {
    const touch = e.touches[0];
    touchLast.current =
      touch == null ? null : { x: touch.clientX, y: touch.clientY };
  };

  // Drag scrolling: the difference to the last point in page units; up scrolls down.
  const onTouchMove = (e: TouchEvent): void => {
    if (!active) return;
    const touch = e.touches[0];
    const last = touchLast.current;
    if (touch == null || last == null) return;
    const rect = imgRef.current?.getBoundingClientRect();
    if (frame == null || rect == null || rect.width <= 0 || rect.height <= 0)
      return;
    const dx = ((touch.clientX - last.x) * frame.width) / rect.width;
    const dy = ((last.y - touch.clientY) * frame.height) / rect.height;
    touchLast.current = { x: touch.clientX, y: touch.clientY };
    send({
      type: "mouse",
      kind: "wheel",
      ...pagePoint(rect, frame, touch.clientX, touch.clientY),
      button: "none",
      clicks: 0,
      dx: Math.round(dx),
      dy: Math.round(dy),
      modifiers: 0,
    });
  };

  // A cut is copy and then a plain Backspace, without the held Ctrl or Cmd.
  const sendCut = (): void => {
    send({ type: "copy" });
    // No clipboard: the copy will be refused, so keep the text. A refusal of the write itself comes too late.
    if (navigator.clipboard == null) return;
    for (const kind of ["down", "up"] as const) {
      send({
        type: "key",
        kind,
        key: "Backspace",
        code: "Backspace",
        text: "",
        modifiers: 0,
        key_code: 8,
      });
    }
  };

  const sendKey = (e: KeyboardEvent, kind: "down" | "up"): void => {
    send({
      type: "key",
      kind,
      key: e.key,
      code: e.code,
      text: kind === "down" ? keyText(e) : "",
      modifiers: modifiersOf(e),
      key_code: e.keyCode,
    });
  };

  const onKeyDown = (e: KeyboardEvent): void => {
    if (e.key === "Escape" && e.shiftKey) {
      rootRef.current?.blur();
      return;
    }
    if (!active) return;
    if (e.ctrlKey || e.metaKey) {
      const lower = e.key.toLowerCase();
      if (lower === "a") {
        e.preventDefault();
        send({ type: "select_all" });
        return;
      }
      if (lower === "c") {
        e.preventDefault();
        send({ type: "copy" });
        return;
      }
      if (lower === "x") {
        e.preventDefault();
        sendCut();
        return;
      }
      if (lower === "v") return; // the paste event follows
    }
    e.preventDefault();
    sendKey(e, "down");
  };

  const onKeyUp = (e: KeyboardEvent): void => {
    if (!active) return;
    if (e.ctrlKey || e.metaKey) {
      const lower = e.key.toLowerCase();
      if (lower === "a" || lower === "c" || lower === "x" || lower === "v")
        return;
    }
    e.preventDefault();
    sendKey(e, "up");
  };

  const onPaste = (e: ClipboardEvent): void => {
    if (!active) return;
    e.preventDefault();
    const text = e.clipboardData?.getData("text") ?? "";
    if (text !== "") {
      send({ type: "text", text: text.slice(0, MAX_TEXT) });
    }
  };

  return (
    <div
      ref={rootRef}
      role="application"
      // biome-ignore lint/a11y/noNoninteractiveTabindex: the page takes the keyboard
      tabIndex={0}
      aria-label="Browser page. Press Shift and Escape to leave it."
      data-terminal-root="true"
      data-testid="browser-page"
      style={{ touchAction: "none" }}
      onMouseDown={onMouseDown}
      onMouseMove={onMouseMove}
      onContextMenu={(e) => {
        if (!active) return;
        e.preventDefault();
      }}
      onTouchStart={onTouchStart}
      onTouchMove={onTouchMove}
      onKeyDown={onKeyDown}
      onKeyUp={onKeyUp}
      onPaste={onPaste}
    >
      {frame == null ? (
        <Skeleton className="block h-96 w-full" />
      ) : (
        <img
          ref={imgRef}
          alt=""
          draggable={false}
          src={`data:image/jpeg;base64,${frame.data}`}
          className="block h-auto w-full select-none"
          onLoad={shown}
        />
      )}
    </div>
  );
}
