import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type Ask, PageCalls } from "@/artifact/calls";
import { PageRuns } from "@/artifact/runs";

const RUN = "/v1/page/runs/ses-1";
const AGENT = { run: { kind: "agent", id: "report" }, input: "last week" };
const ANSWER = { output: "made", is_error: false };

/** What the server of these tests says by route, how far each run is, and the event streams that were opened. */
let routes: Record<string, () => Response> = {};
let states: Record<string, object> = {};
let streams: ReturnType<typeof openStream>["stream"][] = [];
let sent: { route: string; init: RequestInit }[] = [];

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const accepted = () => new Response(null, { status: 202 });
const started = (id: string) =>
  json({ session_id: id, workspace_id: "ws-1" }, 201);

const how = (status: string, more: object = {}) => ({
  status,
  text: null,
  problem: null,
  waiting_for: [],
  ...more,
});
const event = (kind: string, seq?: number, payload = {}, id = "ses-1") => ({
  class: kind,
  session_id: id,
  seq,
  payload,
});
const approval = (more: object = {}) => ({
  kind: "approval",
  prompt: "mail__send",
  arguments: '{"to": 12345678901234567890}',
  workspace: "Home",
  tool_call_id: "call-1",
  gate_id: "gate-1",
  reason: "It sends mail.",
  approvers: null,
  may_decide: true,
  resume_metadata: { original_call: { name: "send", arguments: {} } },
  ...more,
});

function openStream(url: URL, signal: AbortSignal) {
  let out: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({
    start: (controller) => {
      out = controller;
      signal.addEventListener("abort", () => controller.error(signal.reason));
    },
  });
  const stream = {
    runs: url.searchParams.getAll("run"),
    open: () => !signal.aborted,
    /** In two pieces, as a network may deliver them. */
    say: (...events: object[]) => {
      const text = events
        .map((one) => `id: x\ndata: ${JSON.stringify(one)}\n\n`)
        .join(": keepalive\n\n");
      out.enqueue(new TextEncoder().encode(text.slice(0, 9)));
      out.enqueue(new TextEncoder().encode(text.slice(9)));
    },
    end: () => out.close(),
  };
  return { stream, response: new Response(body) };
}

function make(yes = true) {
  const ask = vi.fn<Ask>(async () => yes);
  const calls = new PageCalls({ id: "page-1", version: 3 }, ask, () => {});
  const runs = new PageRuns("page-1", calls, ask);
  const gone = new AbortController();
  const heard: unknown[] = [];
  const call = { signal: gone.signal, part: (one: unknown) => heard.push(one) };
  return { runs, calls, ask, gone, heard, call };
}

const seen = (route: string) => sent.filter((one) => one.route === route);
const bodyOf = (route: string, index = 0) =>
  JSON.parse(String(seen(route)[index]?.init.body));
const opened = (count: number) =>
  vi.waitFor(() => expect(streams).toHaveLength(count));

/** An agent of the page at work, with its stream open. */
async function atWork(yes = true) {
  const world = make(yes);
  const running = world.runs.run(AGENT, world.call);
  running.catch(() => {});
  await opened(1);
  return { ...world, running };
}

beforeEach(() => {
  vi.useFakeTimers();
  routes = { "POST /v1/page/runs": () => started("ses-1") };
  states = { "ses-1": how("running") };
  streams = [];
  sent = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (address: string | URL, init: RequestInit = {}) => {
      const url = new URL(address, window.location.origin);
      const route = `${init.method ?? "GET"} ${url.pathname}`;
      sent.push({ route, init });
      if (url.pathname.startsWith("/a/_pass/"))
        return json({ token: "primer_pass_1", expires_in: 600, live: 3 });
      if (routes[route]) return routes[route]();
      if (route === "GET /v1/page/runs/events" && init.signal) {
        const { stream, response } = openStream(url, init.signal);
        streams.push(stream);
        return response;
      }
      return json(states[url.pathname.split("/").at(-1) ?? ""]);
    }),
  );
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("a tool", () => {
  const call = { tool: "system__create_agent", arguments: { id: "a" } };
  const asked = { ...call, challenge: "c-1", reason: null };

  it("answers at once when it runs alone", async () => {
    routes["POST /v1/page/tool"] = () => json(ANSWER);
    const { runs, ask, call: port } = make();

    expect(await runs.tool(call, port)).toEqual(ANSWER);
    expect(bodyOf("POST /v1/page/tool")).toEqual(call);
    expect(ask).not.toHaveBeenCalled();
  });

  it("runs after the viewer's yes, which goes with their session and not with the pass", async () => {
    routes["POST /v1/page/tool"] = () => json(asked, 202);
    routes["POST /a/_approve/page-1"] = () => json(ANSWER);
    const { runs, ask, call: port } = make();

    expect(await runs.tool(call, port)).toEqual(ANSWER);
    const shown = {
      tool: call.tool,
      arguments: '{\n  "id": "a"\n}',
      reason: null,
    };
    expect(ask.mock.calls[0]?.[0]).toEqual({
      kind: "approval",
      approval: { ...shown, others: null },
    });
    expect(bodyOf("POST /a/_approve/page-1")).toEqual({
      challenge: "c-1",
      arguments: call.arguments,
      approved: true,
    });
    const { init } = seen("POST /a/_approve/page-1")[0] ?? {};
    expect(init?.credentials).toBeUndefined();
    expect(new Headers(init?.headers).has("Authorization")).toBe(false);
  });

  it("does not run after a no", async () => {
    routes["POST /v1/page/tool"] = () => json(asked, 202);
    routes["POST /a/_approve/page-1"] = () =>
      new Response(null, { status: 204 });
    const { runs, call: port } = make(false);

    await expect(runs.tool(call, port)).rejects.toMatchObject({
      code: "rejected",
    });
    expect(bodyOf("POST /a/_approve/page-1").approved).toBe(false);
  });

  it("that was on its way when the viewer stopped the page asks nothing", async () => {
    const { runs, calls, ask, call: port } = make();
    routes["DELETE /a/_permission/page-1"] = () =>
      new Response(null, { status: 204 });
    routes["POST /v1/page/tool"] = () => {
      void calls.takeBack();
      return json(asked, 202);
    };

    await expect(runs.tool(call, port)).rejects.toMatchObject({
      code: "not-allowed",
    });
    expect(ask).not.toHaveBeenCalled();
  });

  it("that primer does not take says what is wrong with it", async () => {
    const errors = [{ msg: "an agent needs a message" }];
    routes["POST /v1/page/tool"] = () =>
      json({ detail: "Validation failed.", extensions: { errors } }, 422);
    const { runs, call: port } = make();

    await expect(runs.tool(call, port)).rejects.toMatchObject({
      code: "failed",
      message: "an agent needs a message",
    });
  });

  it("that needs a session answers what it answered there", async () => {
    routes["POST /v1/page/tool"] = () => started("ses-1");
    const { runs, heard, call: port } = make();
    const answer = runs.tool(call, port);
    await opened(1);

    states["ses-1"] = how("failed", { problem: "tool_execution_failed" });
    streams[0]?.say(
      event("tool_result", 1, { output: "no such file", error: true }),
      event("error", 2),
    );

    expect(await answer).toEqual({ output: "no such file", is_error: true });
    expect(heard).toEqual([]);
  });

  it("that somebody else did not approve is rejected", async () => {
    routes["POST /v1/page/tool"] = () => started("ses-1");
    const { runs, call: port } = make();
    const answer = runs.tool(call, port);
    answer.catch(() => {});
    await opened(1);

    states["ses-1"] = how("failed", { problem: "tool_approval_rejected" });
    streams[0]?.say(event("error", 1));

    await expect(answer).rejects.toMatchObject({ code: "rejected" });
  });
});

describe("a run", () => {
  it("tells the page what happens, each time it rests, and goes on after a message", async () => {
    const { runs, gone, heard, call, running } = await atWork();
    expect(bodyOf("POST /v1/page/runs")).toEqual(AGENT);
    expect(streams[0]?.runs).toEqual(["ses-1:0"]);

    states["ses-1"] = how("done", { text: "Up." });
    const happened = [
      event("text_delta"),
      event("assistant_token", 1, { text: "Up." }),
      event("done", 2, { stop_reason: "end_turn" }),
    ];
    streams[0]?.say(...happened);
    const rest = {
      class: "rest",
      payload: { status: "done", text: "Up.", problem: null },
    };
    await vi.waitFor(() =>
      expect(heard).toEqual([{ id: "ses-1" }, ...happened, rest]),
    );
    expect(streams[0]?.open()).toBe(false);

    routes[`POST ${RUN}/messages`] = accepted;
    await runs.send({ id: "ses-1", text: "And before?" }, call);
    expect(bodyOf(`POST ${RUN}/messages`)).toEqual({ text: "And before?" });
    await opened(2);
    expect(streams[1]?.runs).toEqual(["ses-1:2"]);
    streams[1]?.say(event("done", 4));
    await vi.waitFor(() => expect(heard.slice(-1)).toEqual([rest]));

    gone.abort();
    await expect(running).rejects.toThrow();
    await expect(
      runs.send({ id: "ses-1", text: "?" }, call),
    ).rejects.toMatchObject({ code: "gone" });
  });

  it("is not over between two steps, nor before primer says so", async () => {
    const { heard } = await atWork();
    streams[0]?.say(event("done", 1, { stop_reason: "tool_use" }));
    await vi.advanceTimersByTimeAsync(5_000);
    expect(seen(`GET ${RUN}`)).toHaveLength(0);

    streams[0]?.say(event("done", 2));
    await vi.waitFor(() => expect(seen(`GET ${RUN}`)).toHaveLength(1));
    expect(heard.slice(-1)).toEqual([event("done", 2)]);
    // The last piece of a text can come after the end.
    streams[0]?.say(event("text_delta"));
    states["ses-1"] = how("done");
    await vi.waitFor(() =>
      expect(heard.slice(-1)).toMatchObject([{ class: "rest" }]),
    );
  });

  it("was stopped when its last turn was cut off", async () => {
    const { runs, heard, call } = await atWork();
    routes[`POST ${RUN}/stop`] = accepted;
    await runs.stop({ id: "ses-1" }, call);
    states["ses-1"] = how("done");
    streams[0]?.say(event("cancelled", 1));

    await vi.waitFor(() =>
      expect(heard.slice(-1)).toMatchObject([
        { class: "rest", payload: { status: "stopped" } },
      ]),
    );
  });

  it("was stopped also when that is heard after primer says it rests", async () => {
    const { runs, heard, call } = await atWork();
    routes[`POST ${RUN}/stop`] = accepted;
    states["ses-1"] = how("done");
    await runs.stop({ id: "ses-1" }, call);
    await vi.waitFor(() => expect(seen(`GET ${RUN}`)).toHaveLength(1));
    streams[0]?.say(event("cancelled", 1));

    await vi.waitFor(() =>
      expect(heard.slice(-1)).toMatchObject([
        { class: "rest", payload: { status: "stopped" } },
      ]),
    );
  });

  it("looks again soon for what it waits for, whatever else happens", async () => {
    const { heard } = await atWork();
    streams[0]?.say(event("yielded", 1));
    await vi.waitFor(() => expect(seen(`GET ${RUN}`)).toHaveLength(1));
    streams[0]?.say(event("tool_result", 2));
    await vi.waitFor(() => expect(heard).toHaveLength(3));

    await vi.advanceTimersByTimeAsync(600);
    expect(seen(`GET ${RUN}`)).toHaveLength(2);
  });

  it("asks the page once, and takes its answer", async () => {
    const { runs, ask, heard, call } = await atWork();
    const question = {
      kind: "ask_user",
      prompt: "Which week?",
      gate_id: "gate-1",
      tool_call_id: "call-1",
      may_decide: true,
      resume_metadata: { original_call: null, choices: [{ label: "This" }] },
    };
    states["ses-1"] = how("waiting", { waiting_for: [question] });
    streams[0]?.say(event("yielded", 1));
    await vi.advanceTimersByTimeAsync(20_000);

    expect(heard.slice(2)).toEqual([
      {
        class: "question",
        payload: {
          id: "gate-1",
          prompt: "Which week?",
          choices: [{ label: "This" }],
        },
      },
    ]);
    expect(ask).not.toHaveBeenCalled();
    routes[`POST ${RUN}/answer`] = accepted;
    await runs.answer({ id: "ses-1", value: "This", question: "gate-1" }, call);
    expect(bodyOf(`POST ${RUN}/answer`)).toEqual({
      value: "This",
      question: "gate-1",
    });
  });

  it("goes on when the stream breaks or primer is away for a while", async () => {
    const { heard } = await atWork();
    streams[0]?.say(event("assistant_token", 7));
    await vi.waitFor(() => expect(heard).toHaveLength(2));
    routes[`GET ${RUN}`] = () => json({}, 502);
    streams[0]?.end();
    await vi.advanceTimersByTimeAsync(1_000);
    await opened(2);
    expect(streams[1]?.runs).toEqual(["ses-1:7"]);

    delete routes[`GET ${RUN}`];
    states["ses-1"] = how("done");
    await vi.advanceTimersByTimeAsync(10_000);
    expect(heard.slice(-1)).toMatchObject([{ class: "rest" }]);
  });

  it("ends for the page when it may not follow it any more", async () => {
    const { running } = await atWork();
    routes[`GET ${RUN}`] = () => json({ detail: "It is not there." }, 404);
    streams[0]?.end();
    await expect(running).rejects.toMatchObject({ code: "gone" });
    await vi.advanceTimersByTimeAsync(5_000);
    expect(streams).toHaveLength(1);
  });

  it("shares one stream with the others of its workspace", async () => {
    const { runs, heard: first, call } = await atWork();
    routes["POST /v1/page/runs"] = () => started("ses-2");
    const heard: unknown[] = [];
    const other = { ...call, part: (one: unknown) => heard.push(one) };
    runs.run(AGENT, other).catch(() => {});

    await opened(2);
    expect(streams[1]?.runs).toEqual(["ses-1:0", "ses-2:0"]);
    // The text of the first run is being written: no piece of it is lost or doubled while the new stream takes over.
    const piece = (n: number) => ({
      ...event("text_delta"),
      frame_id: `f${n}`,
    });
    const kept = event("reasoning", 1);
    streams[0]?.say(piece(1), kept);
    await vi.waitFor(() => expect(first).toHaveLength(3));
    streams[1]?.say(
      kept,
      piece(1),
      piece(2),
      event("reasoning", 1, {}, "ses-2"),
    );
    await vi.waitFor(() => expect(streams[0]?.open()).toBe(false));

    await vi.waitFor(() =>
      expect(heard).toEqual([
        { id: "ses-2" },
        event("reasoning", 1, {}, "ses-2"),
      ]),
    );
    expect(first).toEqual([{ id: "ses-1" }, piece(1), kept, piece(2)]);
  });
});

describe("the streams of many runs", () => {
  it("come down to one before any of them says something", async () => {
    const { runs, call } = await atWork();
    for (const n of [2, 3, 4]) {
      routes["POST /v1/page/runs"] = () => started(`ses-${n}`);
      runs.run(AGENT, call).catch(() => {});
      await opened(n);
    }
    await vi.advanceTimersByTimeAsync(300);
    expect(streams.map((stream) => stream.open())).toEqual([
      false,
      false,
      false,
      true,
    ]);
  });
});

describe("an approval in a run", () => {
  const DECIDE = "POST /v1/sessions/ses-1/tool_approval/respond";

  it.each([
    [true, "approved"],
    [false, "rejected"],
  ])("goes to the viewer and never to the page: %s", async (yes, decision) => {
    routes[DECIDE] = () => json({});
    const { ask, heard } = await atWork(yes);
    states["ses-1"] = how("waiting", { waiting_for: [approval()] });
    streams[0]?.say(event("yielded", 1));

    await vi.waitFor(() => expect(seen(DECIDE)).toHaveLength(1));
    expect(ask.mock.calls[0]?.[0]).toEqual({
      kind: "approval",
      approval: {
        tool: "mail__send",
        arguments: '{"to": 12345678901234567890}',
        workspace: "Home",
        reason: "It sends mail.",
        others: null,
        again: false,
      },
    });
    expect(bodyOf(DECIDE)).toEqual({
      tool_call_id: "call-1",
      gate_id: "gate-1",
      decision,
    });
    const { init } = seen(DECIDE)[0] ?? {};
    expect(new Headers(init?.headers).has("Authorization")).toBe(false);
    expect(heard).toEqual([{ id: "ses-1" }, event("yielded", 1)]);
    await vi.advanceTimersByTimeAsync(20_000);
    expect(ask).toHaveBeenCalledTimes(1);
  });

  it("is asked again when the answer did not arrive", async () => {
    const answers = [json({}, 503), json({})];
    routes[DECIDE] = () => answers.shift() ?? json({}, 500);
    const { ask } = await atWork();
    states["ses-1"] = how("waiting", { waiting_for: [approval()] });
    streams[0]?.say(event("yielded", 1));

    await vi.waitFor(() => expect(seen(DECIDE)).toHaveLength(2));
    const again = ask.mock.calls.map(
      ([question]) => question.kind === "approval" && question.approval.again,
    );
    expect(again).toEqual([false, true]);
  });

  it("names who decides when the viewer cannot, and then sends nothing", async () => {
    const { ask } = await atWork(false);
    const approvers = { kind: "users", users: ["ann"], roles: [] };
    const waiting = approval({ may_decide: false, approvers });
    states["ses-1"] = how("waiting", { waiting_for: [waiting] });
    streams[0]?.say(event("yielded", 1));

    await vi.waitFor(() => expect(ask).toHaveBeenCalledTimes(1));
    expect(ask.mock.calls[0]?.[0]).toMatchObject({
      approval: { others: { users: ["ann"] } },
    });
    await vi.advanceTimersByTimeAsync(20_000);
    expect(seen(DECIDE)).toHaveLength(0);
  });

  it.each(["settled elsewhere", "left behind by the page"])(
    "goes away undecided when it is %s",
    async (why) => {
      const { ask, gone } = await atWork();
      ask.mockImplementation(
        (_question, over) =>
          new Promise((answer) => {
            over?.addEventListener("abort", () => answer(false));
          }),
      );
      states["ses-1"] = how("waiting", { waiting_for: [approval()] });
      streams[0]?.say(event("yielded", 1));
      await vi.waitFor(() => expect(ask).toHaveBeenCalledTimes(1));

      if (why.startsWith("left")) gone.abort();
      else {
        states["ses-1"] = how("running");
        streams[0]?.say(event("resumed", 2));
      }

      await vi.waitFor(() =>
        expect(ask.mock.calls[0]?.[1]?.aborted).toBe(true),
      );
      await vi.advanceTimersByTimeAsync(1_000);
      expect(seen(DECIDE)).toHaveLength(0);
    },
  );
});
