import { expect, it } from "vitest";
import { readMessage } from "./protocol";

it.each<[unknown, unknown]>([
  [{ type: "ready", html: "<b>" }, { type: "ready" }],
  [
    { type: "size", height: 3 },
    { type: "size", height: 40 },
  ],
  [
    { type: "size", height: 300.2 },
    { type: "size", height: 301 },
  ],
  [
    { type: "size", height: 1e9 },
    { type: "size", height: 1200 },
  ],
  [{ type: "size", height: "300" }, null],
  [{ type: "size", height: Number.NaN }, null],
  [
    { type: "error", message: "x".repeat(600) },
    { type: "error", message: "x".repeat(500) },
  ],
  [{ type: "error", message: { toString: () => "x" } }, null],
  [{ type: "open", url: "https://example.test" }, null],
  ["ready", null],
  [null, null],
])("reads %j from the frame", (data, message) => {
  expect(readMessage(data)).toEqual(message);
});
