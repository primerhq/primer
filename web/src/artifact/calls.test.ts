import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type Ask, type Need, PageCalls } from "@/artifact/calls";

const AGENT: Need = { kind: "agent", id: "a" };
const PAGE = { id: "page-1", version: 3 };

/** What the server of these tests answers next, and what it was sent. */
let passes: Response[] = [];
let answers: Response[] = [];
let permissions: Response[] = [];
let sent: { route: string; init: RequestInit }[] = [];

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const refusal = (status: number, code: string, missing: Need[] = []) =>
  json({ detail: "why", extensions: { code, missing } }, status);
const pass = (token = "primer_pass_1") =>
  json({ token, expires_in: 600, live: 3 });

const routes = () => sent.map((request) => request.route);
const headersOf = (index: number) => new Headers(sent[index]?.init.headers);
const bodyOf = (index: number) => JSON.parse(String(sent[index]?.init.body));

function make(yes = true) {
  const ask = vi.fn<Ask>(async () => yes);
  const onLive = vi.fn();
  return { calls: new PageCalls(PAGE, ask, onLive), ask, onLive };
}

/** One call of the page; answers what went back to it. */
async function run(calls: PageCalls, request: Record<string, unknown> = {}) {
  const parts: unknown[] = [];
  await calls.fetch(
    { path: "/v1/agents", method: "GET", headers: [], ...request },
    {
      signal: new AbortController().signal,
      part: (piece) => parts.push(piece),
    },
  );
  const [head, ...pieces] = parts as [{ status: number }, ...Uint8Array[]];
  const decoder = new TextDecoder();
  return {
    head,
    text: pieces.map((piece) => decoder.decode(piece)).join(""),
  };
}

function clickedJustNow(isActive: boolean) {
  vi.stubGlobal("navigator", { ...navigator, userActivation: { isActive } });
}

beforeEach(() => {
  passes = [];
  answers = [];
  permissions = [];
  sent = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (address: string | URL, init: RequestInit = {}) => {
      const { pathname } = new URL(address, window.location.origin);
      sent.push({ route: `${init.method ?? "GET"} ${pathname}`, init });
      if (pathname.startsWith("/a/_pass/")) return passes.shift() ?? pass();
      if (pathname.startsWith("/a/_permission/"))
        return permissions.shift() ?? new Response(null, { status: 204 });
      return answers.shift() ?? json("fine");
    }),
  );
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("PageCalls", () => {
  it("gets a pass, sends the call with it and gives back the answer", async () => {
    const { calls, ask, onLive } = make();
    answers = [json({ items: [] }, 201)];

    const { head, text } = await run(calls, {
      headers: [
        ["Authorization", "Bearer of the page"],
        ["X-Own", "kept"],
      ],
    });

    expect(routes()).toEqual(["POST /a/_pass/page-1", "GET /v1/agents"]);
    expect(bodyOf(0)).toEqual({ version: 3 });
    expect(headersOf(1).get("Authorization")).toBe("Bearer primer_pass_1");
    expect(headersOf(1).get("X-Own")).toBe("kept");
    expect(sent[1]?.init).toMatchObject({
      credentials: "omit",
      redirect: "error",
    });
    expect(head.status).toBe(201);
    expect(JSON.parse(text)).toEqual({ items: [] });
    expect(onLive).toHaveBeenCalledWith(3);
    expect(JSON.stringify(head) + text).not.toContain("primer_pass_");
    expect(ask).not.toHaveBeenCalled();
  });

  it.each([
    "/v1/page/tool",
    "/v1/%70age/tool",
    "/v1/%70age/x%ff",
    "/a/_permission/page-1",
  ])("does not make a call to %s for the page", async (path) => {
    const { calls } = make();
    await expect(run(calls, { path, method: "POST" })).rejects.toMatchObject({
      code: "not-allowed",
    });
    expect(sent).toEqual([]);
  });

  it("uses one pass for calls at once and for later ones", async () => {
    const { calls } = make();
    await Promise.all([run(calls), run(calls)]);
    await run(calls);
    expect(routes().filter((route) => route.includes("_pass"))).toHaveLength(1);
  });

  it("gets a new pass a minute before the old one ends", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const { calls } = make();
    await run(calls);
    vi.setSystemTime(Date.now() + 9 * 60_000 + 1000);
    passes = [pass("primer_pass_2")];
    await run(calls);
    expect(headersOf(3).get("Authorization")).toBe("Bearer primer_pass_2");
  });

  it("asks once for calls that wait, and says yes to what was asked", async () => {
    const { calls, ask } = make();
    passes = [refusal(403, "permission-needed", [AGENT])];

    await Promise.all([run(calls), run(calls)]);

    expect(ask.mock.calls).toEqual([
      [{ kind: "permission", missing: [AGENT] }],
    ]);
    expect(routes().slice(0, 3)).toEqual([
      "POST /a/_pass/page-1",
      "POST /a/_permission/page-1",
      "POST /a/_pass/page-1",
    ]);
    expect(bodyOf(1)).toEqual({ version: 3, needs: [AGENT] });
  });

  it("asks again when something else is missing by the time of the yes", async () => {
    const { calls, ask } = make();
    const other: Need = { kind: "agent", id: "b" };
    passes = [
      refusal(403, "permission-needed", [other]),
      refusal(403, "permission-needed", [AGENT, other]),
    ];
    permissions = [json({ detail: "changed" }, 409)];

    expect((await run(calls)).head.status).toBe(200);
    expect(ask.mock.calls.map(([asked]) => asked)).toEqual([
      { kind: "permission", missing: [other] },
      { kind: "permission", missing: [AGENT, other] },
    ]);
    expect(bodyOf(1)).toEqual({ version: 3, needs: [other] });
    expect(bodyOf(3)).toEqual({ version: 3, needs: [AGENT, other] });
  });

  it("does not ask again after a no, until the page asks on a click of its own", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const { calls, ask } = make(false);
    passes = [
      refusal(403, "permission-needed", [AGENT]),
      refusal(403, "permission-needed", [AGENT]),
    ];
    await expect(run(calls)).rejects.toMatchObject({ code: "not-allowed" });
    await expect(run(calls)).rejects.toMatchObject({ code: "not-allowed" });
    clickedJustNow(false);
    await expect(calls.allow()).rejects.toMatchObject({ code: "not-allowed" });
    expect(routes()).toEqual(["POST /a/_pass/page-1"]);
    expect(ask).toHaveBeenCalledTimes(1);

    clickedJustNow(true); // the click on "Not now" itself
    await expect(calls.allow()).rejects.toMatchObject({ code: "not-allowed" });
    expect(ask).toHaveBeenCalledTimes(1);

    vi.setSystemTime(Date.now() + 6001);
    ask.mockResolvedValue(true);
    await calls.allow();
    expect(ask).toHaveBeenCalledTimes(2);
    expect((await run(calls)).head.status).toBe(200);
  });

  it("does not ask for a page that did not say what it needs", async () => {
    const { calls, ask } = make();
    passes = [refusal(403, "permission-needed")];
    await expect(run(calls)).rejects.toMatchObject({ code: "missing-item" });
    expect(ask).not.toHaveBeenCalled();
  });

  it("asks a visitor without a session to sign in", async () => {
    const { calls, ask } = make();
    passes = [json({ detail: "sign in" }, 401)];
    await expect(run(calls)).rejects.toMatchObject({ code: "signed-out" });
    await expect(run(calls)).rejects.toMatchObject({ code: "signed-out" });
    expect(ask.mock.calls).toEqual([[{ kind: "sign-in" }]]);
  });

  it("sends a call again when only its pass was not good", async () => {
    const { calls } = make();
    const body = new TextEncoder().encode("{}").buffer;
    passes = [pass(), pass("primer_pass_2")];
    answers = [refusal(401, "pass-not-good"), json("made")];

    expect((await run(calls, { method: "POST", body })).text).toBe('"made"');
    expect(headersOf(3).get("Authorization")).toBe("Bearer primer_pass_2");
    expect(sent[3]?.init.body).toBe(body);

    answers = [refusal(401, "pass-not-good"), refusal(401, "pass-not-good")];
    await expect(run(calls)).rejects.toMatchObject({ code: "gone" });
  });

  it("names what the page did not ask for", async () => {
    const { calls } = make();
    answers = [
      refusal(403, "missing-item", [AGENT]),
      refusal(403, "not-allowed"),
    ];
    await expect(run(calls)).rejects.toMatchObject({
      code: "missing-item",
      missing: [AGENT],
    });
    await expect(run(calls)).rejects.toMatchObject({ code: "not-allowed" });
  });

  it("gives the page every other refusal as the answer it is", async () => {
    const { calls } = make();
    answers = [refusal(403, "access_denied"), json({ detail: "no" }, 401)];
    const denied = await run(calls);
    expect(denied.head.status).toBe(403);
    expect(denied.text).toContain("access_denied");
    expect((await run(calls)).head.status).toBe(401);
  });

  it.each([
    "https://evil.test/v1/agents",
    "//evil.test/v1/agents",
    "/a/_pass/page-1",
    "/v1/../a/_pass/page-1",
    "/v1/%2e%2e/a/_pass/page-1",
    "/v1\\..\\a\\_pass\\page-1",
    "/console/",
    "/v1x",
  ])("sends nothing to %s", async (path) => {
    const { calls } = make();
    await expect(run(calls, { path })).rejects.toMatchObject({
      code: "not-allowed",
    });
    expect(sent).toEqual([]);
  });

  it("stops the page when the viewer takes it back", async () => {
    const { calls, ask } = make();
    await run(calls);
    await calls.takeBack();
    expect(routes().at(-1)).toBe("DELETE /a/_permission/page-1");
    await expect(run(calls)).rejects.toMatchObject({ code: "not-allowed" });
    expect(ask).not.toHaveBeenCalled();
  });

  it("does not take a server error for the end of the page", async () => {
    const { calls } = make();
    passes = [json({}, 503)];
    await expect(run(calls)).rejects.toMatchObject({ code: "unreachable" });
    expect((await run(calls)).head.status).toBe(200);

    passes = [json({}, 404)];
    const other = make().calls;
    await expect(run(other)).rejects.toMatchObject({ code: "gone" });
  });

  it("says when primer cannot be reached, and stops the page also when taking back failed", async () => {
    const { calls } = make();
    await run(calls);
    const fetched = vi.mocked(fetch);
    fetched.mockRejectedValueOnce(new TypeError("offline"));
    await expect(run(calls)).rejects.toMatchObject({ code: "unreachable" });
    fetched.mockResolvedValueOnce(json({}, 500));
    await expect(calls.takeBack()).rejects.toThrow(
      "This could not be taken back.",
    );
    await expect(run(calls)).rejects.toMatchObject({ code: "not-allowed" });

    // What was allowed still stands at primer, so a click in the page would get it all back without a question.
    vi.useFakeTimers({ toFake: ["Date"], now: Date.now() + 6001 });
    clickedJustNow(true);
    await expect(calls.allow()).rejects.toMatchObject({ code: "not-allowed" });
    fetched.mockResolvedValueOnce(new Response(null, { status: 204 }));
    await calls.takeBack();
    vi.setSystemTime(Date.now() + 6001);
    await calls.allow();
    expect((await run(calls)).head.status).toBe(200);
  });

  it("can be allowed again when it was taken back after all", async () => {
    const { calls } = make();
    await run(calls);
    vi.mocked(fetch).mockResolvedValueOnce(json({}, 502));
    await expect(calls.takeBack()).rejects.toThrow();
    permissions = [json([])];
    expect(await calls.allowed()).toEqual([]);

    vi.useFakeTimers({ toFake: ["Date"], now: Date.now() + 6001 });
    clickedJustNow(true);
    await calls.allow();
    expect((await run(calls)).head.status).toBe(200);
  });
});
