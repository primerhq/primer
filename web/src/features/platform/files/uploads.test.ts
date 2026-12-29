import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, apiUpload } from "@/api/client";
import {
  cancelUploads,
  claimUploads,
  sendAgain,
  startUploads,
  stopUploads,
  useUploads,
} from "./uploads";

vi.mock("@/api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/api/client")>()),
  apiUpload: vi.fn(),
}));

interface Call {
  url: string;
  opts: { signal?: AbortSignal; onProgress?: (sent: number) => void };
  resolve: (value?: unknown) => void;
  reject: (err: unknown) => void;
}

/** Every call the module under test makes, answered by hand. */
let calls: Call[] = [];

vi.mocked(apiUpload).mockImplementation((url, _file, opts = {}) => {
  return new Promise<unknown>((resolve, reject) => {
    calls.push({ url, opts, resolve, reject });
    opts.signal?.addEventListener("abort", () =>
      reject(new DOMException("x", "AbortError")),
    );
  }) as ReturnType<typeof apiUpload>;
});

beforeEach(() => {
  calls = [];
});

afterEach(async () => {
  // Nothing of one test may reach into the next.
  cancelUploads(useUploads.getState().uploads.map((u) => u.id));
  await new Promise((tick) => setTimeout(tick, 0));
});

function uploads() {
  return useUploads.getState().uploads;
}

/** The only upload there is. */
function only() {
  const [upload, ...more] = uploads();
  if (!upload || more.length > 0) throw new Error("not exactly one upload");
  return upload;
}

const named = (...names: string[]) =>
  names.map((name) => new File(["x"], name));

describe("who the uploads belong to", () => {
  it("sends nothing more once nobody is signed in, until the person asks", async () => {
    claimUploads("ada");
    startUploads("ws-1", "", named("a", "b", "c", "d"), new Set());
    await vi.waitFor(() => expect(calls).toHaveLength(3));

    stopUploads();

    await new Promise((tick) => setTimeout(tick, 0));
    expect(calls).toHaveLength(3);
    expect(calls.map((call) => call.opts.signal?.aborted)).toEqual([
      true,
      true,
      true,
    ]);
    expect(uploads().map((u) => [u.status, u.problem])).toEqual(
      Array(4).fill(["failed", "You were signed out."]),
    );

    // The same person signs in again: the uploads are still there to retry.
    claimUploads("ada");
    expect(uploads()).toHaveLength(4);
    sendAgain([uploads()[3]?.id ?? 0]);
    await vi.waitFor(() => expect(calls).toHaveLength(4));
    expect(calls[3]?.url).toContain("path=d");
  });

  it("gives the next person none of them", async () => {
    claimUploads("ada");
    startUploads("ws-1", "", named("a", "b", "c", "d"), new Set());
    await vi.waitFor(() => expect(calls).toHaveLength(3));

    claimUploads("grace");

    await new Promise((tick) => setTimeout(tick, 0));
    expect(uploads()).toEqual([]);
    expect(calls).toHaveLength(3);
  });
});

it("has the browser ask before leaving only while files are on their way", async () => {
  const asks = () => {
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    return event.defaultPrevented;
  };
  expect(asks()).toBe(false);
  startUploads("ws-1", "", named("a"), new Set());
  expect(asks()).toBe(true);
  await vi.waitFor(() => expect(calls).toHaveLength(1));
  calls[0]?.resolve();
  await vi.waitFor(() => expect(uploads()).toEqual([]));
  expect(asks()).toBe(false);
});

describe("startUploads", () => {
  it("sends three at once and the fourth when one is done; the finished one leaves the list", async () => {
    const files = ["a.txt", "b.txt", "c.txt", "d.txt"].map(
      (name) => new File(["x"], name),
    );
    startUploads("ws-1", "", files, new Set());

    await vi.waitFor(() => expect(calls).toHaveLength(3));
    expect(uploads().map((u) => u.status)).toEqual([
      "sending",
      "sending",
      "sending",
      "waiting",
    ]);

    calls[0]?.resolve();

    await vi.waitFor(() => expect(calls).toHaveLength(4));
    // The finished upload is gone; the fourth is on its way.
    expect(uploads().map((u) => u.file.name)).toEqual([
      "b.txt",
      "c.txt",
      "d.txt",
    ]);
    expect(uploads().map((u) => u.status)).toEqual([
      "sending",
      "sending",
      "sending",
    ]);

    calls[1]?.resolve();
    calls[2]?.resolve();
    calls[3]?.resolve();
  });

  it("puts the folder in the path, encoded", async () => {
    startUploads("ws-1", "a b", [new File(["x"], "ü.txt")], new Set());

    await vi.waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]?.url).toContain("path=a%20b%2F%C3%BC.txt");
    expect(calls[0]?.url).toContain("overwrite=false");
  });

  it("holds a name known to exist until sendAgain says to replace it", async () => {
    startUploads("ws-1", "", [new File(["x"], "a.txt")], new Set(["a.txt"]));

    await new Promise((tick) => setTimeout(tick, 0));
    expect(calls).toHaveLength(0);
    expect(only()).toMatchObject({
      status: "taken",
      overwrite: false,
    });

    sendAgain([only().id], true);

    await vi.waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]?.url).toContain("overwrite=true");
  });

  it("makes a 409 taken, and any other error failed with the server's words", async () => {
    startUploads(
      "ws-1",
      "",
      [new File(["x"], "a.txt"), new File(["x"], "b.txt")],
      new Set(),
    );

    await vi.waitFor(() => expect(calls).toHaveLength(2));
    calls[0]?.reject(
      new ApiError({
        status: 409,
        title: "Conflict",
        detail: "'a.txt' exists already",
      }),
    );
    calls[1]?.reject(
      new ApiError({
        status: 500,
        title: "Server error",
        detail: "The disk is full",
      }),
    );

    await vi.waitFor(() =>
      expect(uploads().map((u) => u.status)).toEqual(["taken", "failed"]),
    );
    const [first, second] = uploads();
    expect(first?.problem).toContain("'a.txt' exists already");
    expect(second?.problem).toContain("The disk is full");
  });

  it("makes a 409 while replacing failed, not taken", async () => {
    startUploads("ws-1", "", [new File(["x"], "a.txt")], new Set(["a.txt"]));
    sendAgain([only().id], true);

    await vi.waitFor(() => expect(calls).toHaveLength(1));
    calls[0]?.reject(
      new ApiError({
        status: 409,
        title: "Conflict",
        detail: "'a.txt' exists already",
      }),
    );

    await vi.waitFor(() => expect(uploads()[0]?.status).toBe("failed"));
  });

  it("cancelling a sending upload aborts it, removes it, and lets a waiting one start", async () => {
    const files = ["a.txt", "b.txt", "c.txt", "d.txt"].map(
      (name) => new File(["x"], name),
    );
    startUploads("ws-1", "", files, new Set());

    await vi.waitFor(() => expect(calls).toHaveLength(3));
    const first = uploads().slice(0, 1);

    cancelUploads(first.map((u) => u.id));

    await vi.waitFor(() => expect(calls).toHaveLength(4));
    expect(calls[0]?.opts.signal?.aborted).toBe(true);
    expect(uploads().map((u) => u.file.name)).toEqual([
      "b.txt",
      "c.txt",
      "d.txt",
    ]);
  });

  it("shows the progress apiUpload reports", async () => {
    startUploads("ws-1", "", [new File(["x"], "a.txt")], new Set());

    await vi.waitFor(() => expect(calls).toHaveLength(1));
    calls[0]?.opts.onProgress?.(0.5);

    expect(only().progress).toBe(0.5);
  });
});
