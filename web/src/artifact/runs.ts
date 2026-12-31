import type { Approval } from "@/artifact/ApprovalPopup";
import {
  type Ask,
  answerIn,
  asJson,
  type PageCalls,
  send,
} from "@/artifact/calls";
import { PageError, type PortCall } from "@/artifact/frame-port";

const RUNS = "/v1/page/runs";

/** How long a run may say nothing before primer is asked how far it is. */
const QUIET_MS = 15_000;
/** The first wait when it should rest by now and does not yet. Each one after it is twice as long. */
const SOON_MS = 500;
/** How long an event stream goes on beside a newer one, for what was sent before that one listened. */
const HANDOVER_MS = 250;

interface ToolAnswer {
  output: string;
  is_error: boolean;
}

interface ApprovalAsked {
  challenge: string;
  tool: string;
  arguments: unknown;
  reason: string | null;
}

interface RunStarted {
  session_id: string;
  workspace_id: string;
}

/** Something a run needs a person for: a question to the page, or an approval, which never is one. */
interface Waiting {
  kind: string;
  prompt: string;
  tool_call_id: string;
  gate_id: string | null;
  reason: string | null;
  approvers: Approval["others"];
  may_decide: boolean;
  /** Of an approval: everything it is called with, as text, and where it works. */
  arguments?: string;
  workspace?: string;
  resume_metadata: { original_call?: unknown; [more: string]: unknown };
}

interface RunState {
  status: "running" | "waiting" | "done" | "stopped" | "failed";
  text: string | null;
  problem: string | null;
  waiting_for: Waiting[];
}

interface RunEvent {
  class: string;
  session_id: string;
  /** Counts what is kept. What only shows a text while it is written has none, but an id of its own. */
  seq?: number;
  frame_id?: string;
  node_id?: string | null;
  payload?: Record<string, unknown>;
}

const rejected = () =>
  new PageError("rejected", "The viewer did not approve this call.");

/** The events of a stream, one line of JSON each. */
async function* eventsIn(
  body: ReadableStream<Uint8Array>,
): AsyncGenerator<RunEvent> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let rest = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    const lines = (rest + decoder.decode(value, { stream: true })).split("\n");
    rest = lines.pop() ?? "";
    for (const line of lines)
      if (line.startsWith("data: ")) yield JSON.parse(line.slice(6));
  }
}

/** One run that the page follows. */
class Run {
  /** The last event the page has. */
  seq = 0;
  /** How its last turn ended, once it did. */
  ended: string | null = null;
  /** What the last tool answered. */
  result: ToolAnswer | null = null;
  /** How many messages it got from the page, and how many when it last came to rest. */
  messages = 0;
  answered = 0;
  /** What it needs a person for right now, by id. */
  readonly open = new Map<string, AbortController>();

  private readonly had = new Set<number | string>();
  private lookAt = Date.now() + QUIET_MS;
  private pace = QUIET_MS;
  private wake = () => {};

  constructor(
    readonly id: string,
    readonly workspace: string,
    readonly call: PortCall,
  ) {
    call.signal.addEventListener("abort", () => this.wake());
  }

  heard(event: RunEvent) {
    const { class: kind, seq, payload = {} } = event;
    const mark = seq ?? event.frame_id;
    if (mark !== undefined) {
      if (this.had.has(mark)) return;
      this.had.add(mark);
    }
    this.seq = Math.max(this.seq, seq ?? 0);
    this.call.part(event);
    if (kind === "tool_result")
      this.result = {
        output: String(payload.output),
        is_error: Boolean(payload.error),
      };
    const over =
      ["done", "cancelled", "error"].includes(kind) &&
      !event.node_id &&
      payload.stop_reason !== "tool_use";
    if (over) this.ended = kind;
    if (over || kind === "yielded") this.soon();
    else if (seq !== undefined) {
      // Somebody may have answered elsewhere what is asked here.
      if (this.open.size > 0)
        this.look(Math.min(SOON_MS, this.lookAt - Date.now()));
      // It works, so nothing is wrong. After an event that brought looks close together they go on: primer can write what a run waits
      // for a moment after it says so.
      else if (this.pace === QUIET_MS) this.look(QUIET_MS);
    }
  }

  /** It may rest now, or something is wrong: ask, and then again after longer and longer. */
  soon() {
    this.pace = SOON_MS;
    this.look(0);
  }

  /** Its last event can be slower than primer's word that it rests: once more, a moment later. */
  again() {
    this.look(SOON_MS);
  }

  /** It did not rest yet. */
  later() {
    this.look(this.pace);
    this.pace = Math.min(this.pace * 2, QUIET_MS);
  }

  told() {
    this.messages++;
    this.ended = null;
    this.look(QUIET_MS);
    this.wake();
  }

  async due() {
    while (Date.now() < this.lookAt) await this.pause(this.lookAt - Date.now());
  }

  async toldMore() {
    while (this.messages === this.answered) await this.pause();
  }

  private look(ms: number) {
    const at = Date.now() + ms;
    const earlier = at < this.lookAt;
    this.lookAt = at;
    if (earlier) this.wake();
  }

  private async pause(ms?: number) {
    const { signal } = this.call;
    signal.throwIfAborted();
    await new Promise<void>((resolve) => {
      this.wake = resolve;
      if (ms !== undefined) setTimeout(resolve, ms);
    });
    signal.throwIfAborted();
  }
}

/** What happens in the runs of one workspace. One stream for all: a browser opens six connections to a server, over all its tabs. */
class RunStream {
  private readonly runs = new Map<string, Run>();
  /** Oldest first. A new one takes over a moment after it opened, and until then the text of the other runs comes from the old one. */
  private readonly readers: AbortController[] = [];

  constructor(private readonly calls: PageCalls) {}

  add(run: Run) {
    this.runs.set(run.id, run);
    const reader = new AbortController();
    this.readers.push(reader);
    void this.read(reader);
  }

  remove(run: Run) {
    this.runs.delete(run.id);
    if (this.runs.size === 0) this.close(this.readers.length);
  }

  private close(count: number) {
    for (const reader of this.readers.splice(0, count)) reader.abort();
  }

  private async read(reader: AbortController) {
    const { signal } = reader;
    for (let wait = 1000; ; wait = Math.min(wait * 2, QUIET_MS)) {
      try {
        const runs = [...this.runs.values()].map((run) => [
          "run",
          `${run.id}:${run.seq}`,
        ]);
        const response = await this.calls.request(
          `${RUNS}/events?${new URLSearchParams(runs)}`,
          { signal },
        );
        if (response.ok && response.body) {
          setTimeout(
            () => this.close(this.readers.indexOf(reader)),
            HANDOVER_MS,
          );
          for await (const event of eventsIn(response.body)) {
            if (signal.aborted) return;
            wait = 1000;
            this.runs.get(event.session_id)?.heard(event);
          }
        }
      } catch {
        // What is wrong each run hears when it asks how far it is.
      }
      if (signal.aborted) return;
      for (const run of this.runs.values()) run.soon();
      await new Promise((resolve) => setTimeout(resolve, wait));
      if (signal.aborted) return;
    }
  }
}

/** The tools, agents and graphs that a page runs, and what the viewer is asked about them. */
export class PageRuns {
  private readonly runs = new Map<string, Run>();
  private readonly streams = new Map<string, RunStream>();

  constructor(
    private readonly page: string,
    private readonly calls: PageCalls,
    private readonly ask: Ask,
  ) {}

  /** Call one tool. It runs at once, after a yes, or in a session when it cannot run alone. */
  readonly tool = async (data: unknown, call: PortCall) => {
    const { signal } = call;
    const answer = await this.post<ToolAnswer | ApprovalAsked | RunStarted>(
      "/v1/page/tool",
      data,
      signal,
    );
    if ("output" in answer) return answer;
    if ("challenge" in answer) {
      this.calls.check();
      return this.approved(answer, signal);
    }
    const run = this.begin(answer, { signal, part: () => {} });
    try {
      const { status, text, problem } = await this.rest(run);
      if (problem === "tool_approval_rejected") throw rejected();
      return (
        run.result ?? {
          output: text ?? problem ?? status,
          is_error: status !== "done",
        }
      );
    } finally {
      this.end(run);
    }
  };

  /** Start an agent or a graph and tell the page what happens in it, each time it comes to rest included, until the page is gone. */
  readonly run = async (data: unknown, call: PortCall) => {
    const run = this.begin(
      await this.post<RunStarted>(RUNS, data, call.signal),
      call,
    );
    call.part({ id: run.id });
    try {
      for (;;) {
        const { status, text, problem } = await this.rest(run);
        call.part({ class: "rest", payload: { status, text, problem } });
        await run.toldMore();
      }
    } finally {
      this.end(run);
    }
  };

  readonly send = async (data: unknown, call: PortCall) => {
    const { id, text } = data as { id: unknown; text: unknown };
    const run = this.followed(id);
    await this.post(`${RUNS}/${run.id}/messages`, { text }, call.signal);
    run.told();
  };

  readonly answer = async (data: unknown, call: PortCall) => {
    const { id, ...answer } = data as { id: unknown };
    const run = this.followed(id);
    await this.post(`${RUNS}/${run.id}/answer`, answer, call.signal);
  };

  readonly stop = async (data: unknown, call: PortCall) => {
    const run = this.followed((data as { id: unknown }).id);
    await this.post(`${RUNS}/${run.id}/stop`, {}, call.signal);
    run.soon();
  };

  private async post<T>(path: string, body: unknown, signal: AbortSignal) {
    return answerIn<T>(
      await this.calls.request(path, { ...asJson("POST", body), signal }),
    );
  }

  private begin(started: RunStarted, call: PortCall): Run {
    const run = new Run(started.session_id, started.workspace_id, call);
    this.runs.set(run.id, run);
    return run;
  }

  /** The page is gone, or cannot follow it any more. It runs on, and what it waits for stays open. */
  private end(run: Run) {
    this.runs.delete(run.id);
    for (const gone of run.open.values()) gone.abort();
  }

  private followed(id: unknown): Run {
    const run = this.runs.get(String(id));
    if (!run)
      throw new PageError("gone", "This page does not follow this run.");
    return run;
  }

  private streamOf(workspace: string): RunStream {
    const stream = this.streams.get(workspace) ?? new RunStream(this.calls);
    this.streams.set(workspace, stream);
    return stream;
  }

  /** Until the run comes to rest. What it asks for on the way goes to the page or to the viewer. */
  private async rest(run: Run): Promise<RunState> {
    const stream = this.streamOf(run.workspace);
    stream.add(run);
    let sure = false;
    try {
      for (;;) {
        await run.due();
        const { messages } = run;
        const state = await this.stateOf(run);
        run.later();
        if (!state) continue;
        this.calls.check();
        this.bring(run, state.waiting_for);
        const { status } = state;
        if (status === "running" || status === "waiting") continue;
        // It was told something while primer answered: this is how far it was before that.
        if (run.messages !== messages) continue;
        if (status === "done" && run.ended === null && !sure) {
          sure = true;
          run.again();
          continue;
        }
        run.answered = messages;
        // Stopped in the middle, it can go on, so for primer it is at rest like any other.
        return status === "done" && run.ended === "cancelled"
          ? { ...state, status: "stopped" }
          : state;
      }
    } finally {
      stream.remove(run);
    }
  }

  /** How far the run is, or nothing while primer cannot be reached: it may well run on by then. */
  private async stateOf(run: Run): Promise<RunState | null> {
    const { signal } = run.call;
    try {
      return await answerIn<RunState>(
        await this.calls.request(`${RUNS}/${run.id}`, { signal }),
      );
    } catch (error) {
      if (error instanceof PageError && error.code === "unreachable")
        return null;
      throw error;
    }
  }

  /** Each thing it needs a person for is brought up once, and taken back when it was settled elsewhere. */
  private bring(run: Run, waiting: Waiting[]) {
    const idOf = (item: Waiting) => item.gate_id ?? item.tool_call_id;
    const still = new Set(waiting.map(idOf));
    for (const [id, gone] of run.open)
      if (!still.has(id)) {
        gone.abort();
        run.open.delete(id);
      }
    for (const item of waiting) {
      const id = idOf(item);
      if (run.open.has(id)) continue;
      const gone = new AbortController();
      run.open.set(id, gone);
      if (item.kind === "approval") void this.approve(run, item, gone.signal);
      else {
        const { original_call: _, ...form } = item.resume_metadata;
        run.call.part({
          class: "question",
          payload: { id, prompt: item.prompt, ...form },
        });
      }
    }
  }

  /** Bring an approval to the viewer, and their answer to primer. With their session: a page can never give it. */
  private async approve(run: Run, item: Waiting, gone: AbortSignal) {
    const approval: Approval = {
      tool: item.prompt,
      arguments: item.arguments ?? "",
      workspace: item.workspace,
      reason: item.reason,
      others: item.may_decide ? null : (item.approvers ?? {}),
    };
    for (let again = false; ; again = true) {
      const yes = await this.ask(
        { kind: "approval", approval: { ...approval, again } },
        gone,
      );
      if (gone.aborted || !item.may_decide) return;
      const decision = asJson("POST", {
        tool_call_id: item.tool_call_id,
        gate_id: item.gate_id ?? undefined,
        decision: yes ? "approved" : "rejected",
      });
      const { status } = await send(
        `/v1/sessions/${run.id}/tool_approval/respond`,
        decision,
      ).catch(() => ({ status: 500 }));
      // Any other refusal says that somebody was faster, or that it is not theirs to answer any more.
      if (status < 500 && status !== 401) return;
    }
  }

  /** Ask about a call that runs alone, and run it after a yes. */
  private async approved(asked: ApprovalAsked, signal: AbortSignal) {
    const { challenge, tool, arguments: args, reason } = asked;
    const approval = {
      tool,
      arguments: JSON.stringify(args, null, 2),
      reason,
      others: null,
    };
    const yes = await this.ask({ kind: "approval", approval }, signal);
    signal.throwIfAborted();
    const answer = send(
      `/a/_approve/${this.page}`,
      asJson("POST", { challenge, arguments: args, approved: yes }),
    );
    if (yes) return answerIn<ToolAnswer>(await answer);
    await answer.catch(() => {}); // it does not run either way
    throw rejected();
  }
}
