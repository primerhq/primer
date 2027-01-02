// What the console and the sealed frame of a live block say to each other, over
// one MessageChannel.

/** The window message that hands the frame its port. */
export const CONNECT = "primer.live.connect";

export type Theme = "dark" | "light";

export type ToFrame =
  | {
      type: "source";
      source: string;
      theme: Theme;
      /** The source is a web page, not a component. */
      html?: boolean;
    }
  | { type: "theme"; theme: Theme };

export type FromFrame =
  | { type: "ready" }
  | { type: "size"; height: number }
  | { type: "error"; message: string };

export const MIN_HEIGHT = 40;
export const MAX_HEIGHT = 1200;
export const MAX_ERROR = 500;

/**
 * A message of the frame, or null. The frame runs code nobody checked, so
 * nothing else is taken, a height is clamped and a text is cut.
 */
export function readMessage(data: unknown): FromFrame | null {
  if (typeof data !== "object" || data === null) return null;
  const { type, height, message } = data as Record<string, unknown>;
  if (type === "ready") return { type };
  if (type === "size" && Number.isFinite(height)) {
    const clamped = Math.min(
      MAX_HEIGHT,
      Math.max(MIN_HEIGHT, Math.ceil(height as number)),
    );
    return { type, height: clamped };
  }
  if (type === "error" && typeof message === "string") {
    return { type, message: message.slice(0, MAX_ERROR) };
  }
  return null;
}
