// Normalized append-only session store: one Zustand store per (wid, sid),
// fed by the workspace tap hub (ephemeral delta frames + durable records) and
// by REST seed / catch-up reads. The store is the single source for a
// session's transcript, split into two disjoint slices so the 60fps streaming
// discipline holds:
//
//   completedItems  - the DURABLE transcript, recomputed ONLY when a durable
//                     record lands (durableVersion bumps). Token deltas never
//                     touch it, so completed turns keep their reference and
//                     text selection survives streaming.
//   liveParts       - the EPHEMERAL streaming half (the in-flight turn's
//                     parts), updated only by the 50ms-coalesced delta flush.
//                     Only <ActiveStreamingTurn /> subscribes to it.
//
// The internal bookkeeping (recordsBySeq / recordMap / finalizedPartIds /
// pendingDeltas) is deliberately NON-reactive: it lives on the store handle,
// not in Zustand state, so inserting a record or buffering a delta does not
// notify subscribers. Only the derived snapshots above are committed.

import { createStore, type StoreApi } from "zustand/vanilla";
import { useStore } from "zustand";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
} from "react";
import { apiGet, apiPost, ApiError } from "@/api/client";

// ---- wire shapes we accept (kept loose on purpose: the normalizer's job) ----

// A tap durable frame (primer/tap/event.py TapEvent): kind is `class`, the
// timestamp is `ts`.
interface TapDurableFrame {
  seq?: unknown;
  class?: unknown;
  ts?: unknown;
  payload?: unknown;
  node_id?: unknown;
  session_id?: unknown;
  workspace_id?: unknown;
}

// A REST history record (GET /sessions/{sid}/messages): kind is `kind`, the
// timestamp is `created_at`.
interface RestRecord {
  seq?: unknown;
  kind?: unknown;
  created_at?: unknown;
  payload?: unknown;
  node_id?: unknown;
}

// A legacy {role, parts} Message row (no seq at all).
interface LegacyMessage {
  role?: unknown;
  parts?: unknown;
}

export type IncomingRecord = TapDurableFrame | RestRecord | LegacyMessage;

// ---- the one canonical record shape -----------------------------------------

export interface CanonicalRecord {
  seq: number;
  kind: string;
  createdAt: string;
  payload: Record<string, unknown>;
  nodeId: string | null;
  turnNo: number | null;
  sessionId: string | null;
  // True for legacy {role, parts} user placeholders, which carry no seq. They
  // are kept out of recordsBySeq and appended AFTER the durable log (never
  // ahead of it) until a real record for the same text lands.
  legacy: boolean;
  role: "user" | "assistant" | null;
}

function asString(v: unknown): string | null {
  return typeof v === "string" ? v : null;
}

function asPayload(v: unknown): Record<string, unknown> {
  return v && typeof v === "object" && !Array.isArray(v)
    ? (v as Record<string, unknown>)
    : {};
}

// Normalize ANY of the three accepted shapes into one CanonicalRecord. Returns
// null for input it cannot make sense of (no usable kind).
export function normalizeRecord(raw: IncomingRecord): CanonicalRecord | null {
  if (!raw || typeof raw !== "object") return null;

  // Legacy {role, parts}: no seq, no kind. Only user rows survive: the
  // assistant/tool mirror rows of a real messages.jsonl are ALWAYS
  // represented chronologically by seq-numbered records, so keeping them
  // here would double the transcript.
  if ("role" in raw && "parts" in raw) {
    const legacy = raw as LegacyMessage;
    if (legacy.role !== "user") return null;
    const role = "user" as const;
    const parts = Array.isArray(legacy.parts) ? legacy.parts : [];
    const text = parts
      .filter((p): p is { type: string; text: string } =>
        Boolean(
          p &&
            typeof p === "object" &&
            (p as { type?: unknown }).type === "text" &&
            typeof (p as { text?: unknown }).text === "string",
        ),
      )
      .map((p) => p.text)
      .join("\n");
    if (!text) return null;
    return {
      seq: 0,
      kind: "legacy",
      createdAt: "",
      payload: { text },
      nodeId: null,
      turnNo: null,
      sessionId: null,
      legacy: true,
      role,
    };
  }

  const tap = raw as TapDurableFrame;
  const rest = raw as RestRecord;

  // kind: tap names it `class`, REST names it `kind`.
  const kind = asString(tap.class) ?? asString(rest.kind);
  if (!kind) return null;

  // seq: only durable records have a numeric seq.
  const seqRaw = tap.seq ?? rest.seq;
  const seq = typeof seqRaw === "number" ? seqRaw : Number.NaN;

  // createdAt: tap names it `ts`, REST names it `created_at`.
  const createdAt =
    asString(tap.ts) ?? asString(rest.created_at) ?? new Date().toISOString();

  const nodeId = asString(tap.node_id) ?? asString(rest.node_id) ?? null;
  const sessionId = asString(tap.session_id) ?? null;

  return {
    seq: Number.isFinite(seq) ? seq : 0,
    kind,
    createdAt,
    payload: asPayload(tap.payload ?? rest.payload),
    nodeId,
    turnNo: null,
    sessionId,
    legacy: false,
    role: null,
  };
}

// ---- turn-closing rule (mirror of the legacy SS_closesTurnRecord) -----------

// Python truthiness: empty list/object/0/false/null/"" are falsy.
function pyTruthy(v: unknown): boolean {
  if (v === null || v === undefined || v === false || v === 0 || v === "") {
    return false;
  }
  if (Array.isArray(v)) return v.length > 0;
  if (typeof v === "object") return Object.keys(v as object).length > 0;
  return true;
}

// Whether a durable record ENDS the session's turn. A graph node's terminal
// ends that node's stream only (node_id says so); a subagent's terminal ends
// the subagent's turn (payload.delegated); a non-fatal error is a notice
// inside the turn; a done that ended in a tool call ends a ROUND, not the
// turn. Everything else terminal (done, cancelled, fatal errors) closes it.
export function isSessionTurnClosing(rec: CanonicalRecord): boolean {
  const kind = rec.kind;
  if (kind !== "done" && kind !== "cancelled" && kind !== "error") return false;
  if (pyTruthy(rec.nodeId)) return false;
  const payload = rec.payload;
  if (pyTruthy(payload.delegated)) return false;
  if (kind === "error" && payload.fatal === false) return false;
  if (kind === "done" && payload.stop_reason === "tool_use") return false;
  return true;
}

// ---- the transcript item model ----------------------------------------------

export interface ToolItemArgs {
  id: string;
  name: string | null;
  args: unknown;
  result: unknown;
  isError: boolean;
  status: "running" | "done" | "error";
  startedAt: string;
  completedAt: string | null;
  seq: number;
}

export type TranscriptItem =
  | {
      kind: "user";
      seq: number;
      text: string;
      attachments: Array<{ path: string }>;
      createdAt: string;
      steered: boolean;
    }
  | { kind: "thought"; seq: number; text: string; createdAt: string }
  | { kind: "tool"; item: ToolItemArgs }
  | {
      kind: "assistant";
      seq: number;
      text: string;
      createdAt: string;
      turnNo: number | null;
    }
  | {
      kind: "lifecycle";
      seq: number;
      divider:
        | "session_ended"
        | "error"
        | "compacted"
        | "graph_transition"
        | "cancelled"
        | "invocation"
        | "binding"
        | "yield"
        | "resume";
      title: string;
      detail: string | null;
      next: string | null;
      createdAt: string;
    }
  | { kind: "legacy"; role: "user" | "assistant"; text: string };

// Fold the durable records (in seq order) into the chronological transcript.
// Tool calls are paired IN PLACE with their results (never orphaned at the
// end): a tool_result updates the tool item registered under its call id.
// Consecutive reasoning rows merge into one block, and so do assistant_token
// rows of one turn window: an answer after a closed turn is its own block.
export function foldTranscriptItems(
  records: CanonicalRecord[],
): TranscriptItem[] {
  const out: TranscriptItem[] = [];
  // tool_call id -> index in `out`, so a tool_result can close it in place.
  const toolIndex = new Map<string, number>();
  // The 0-based window ordinal the backend's TurnWindowScanner would file
  // records under: every terminal that closes the session's turn opens the
  // next window. Assistant prose is stamped with it so a turn's trace icon
  // can address that turn.
  let windowIndex = 0;

  for (const rec of records) {
    if (rec.legacy) {
      const text = asString(rec.payload.text) ?? "";
      if (!text) continue;
      out.push({ kind: "legacy", role: rec.role ?? "user", text });
      continue;
    }
    const payload = rec.payload;
    switch (rec.kind) {
      case "user_input":
      case "steer": {
        const text = asString(payload.text) ?? "";
        const attachments = Array.isArray(payload.attachments)
          ? (payload.attachments as Array<{ path: string }>)
          : [];
        out.push({
          kind: "user",
          seq: rec.seq,
          text,
          attachments,
          createdAt: rec.createdAt,
          steered: rec.kind === "steer",
        });
        break;
      }
      case "reasoning": {
        const text = asString(payload.text) ?? "";
        if (!text) break;
        const last = out[out.length - 1];
        if (last != null && last.kind === "thought") {
          out[out.length - 1] = {
            kind: "thought",
            seq: rec.seq,
            text: `${last.text}${text}`,
            createdAt: last.createdAt,
          };
        } else {
          out.push({
            kind: "thought",
            seq: rec.seq,
            text,
            createdAt: rec.createdAt,
          });
        }
        break;
      }
      case "assistant_token": {
        const text = asString(payload.text) ?? "";
        if (!text) break;
        const last = out[out.length - 1];
        if (last?.kind === "assistant" && last.turnNo === windowIndex) {
          out[out.length - 1] = {
            kind: "assistant",
            seq: rec.seq,
            text: `${last.text}${text}`,
            createdAt: last.createdAt,
            turnNo: last.turnNo,
          };
        } else {
          out.push({
            kind: "assistant",
            seq: rec.seq,
            text,
            createdAt: rec.createdAt,
            turnNo: windowIndex,
          });
        }
        break;
      }
      case "tool_call":
      case "external_tool_call": {
        const id = asString(payload.id) ?? `tc-${rec.seq}`;
        const item: ToolItemArgs = {
          id,
          name: asString(payload.name),
          args: payload.arguments ?? payload.input ?? null,
          result: null,
          isError: false,
          status: "running",
          startedAt: rec.createdAt,
          completedAt: null,
          seq: rec.seq,
        };
        toolIndex.set(id, out.length);
        out.push({ kind: "tool", item });
        break;
      }
      case "tool_result": {
        const callId =
          asString(payload.call_id) ?? asString(payload.tool_call_id);
        const idx = callId != null ? toolIndex.get(callId) : undefined;
        const isError = Boolean(payload.error);
        if (idx != null && out[idx] && out[idx].kind === "tool") {
          const tool = out[idx] as { kind: "tool"; item: ToolItemArgs };
          tool.item.result = payload.output ?? null;
          tool.item.isError = isError;
          tool.item.status = isError ? "error" : "done";
          tool.item.completedAt = rec.createdAt;
        } else {
          // A result with no matching call still renders, in place. The
          // result row may still carry the tool's name (a tail fetch can
          // slice in the middle of a call), so read it instead of leaving
          // the card nameless.
          out.push({
            kind: "tool",
            item: {
              id: callId ?? `result-${rec.seq}`,
              name: asString(payload.tool_name) ?? asString(payload.name),
              args: null,
              result: payload.output ?? null,
              isError,
              status: isError ? "error" : "done",
              startedAt: rec.createdAt,
              completedAt: rec.createdAt,
              seq: rec.seq,
            },
          });
        }
        break;
      }
      case "error": {
        // One failure can leave several records behind it: the first says what
        // happened, the ones right after it add nothing.
        const before = out[out.length - 1];
        if (before?.kind === "lifecycle" && before.divider === "error") break;
        const code = asString(payload.code);
        const words = code != null ? failureWords(code) : null;
        out.push({
          kind: "lifecycle",
          seq: rec.seq,
          divider: "error",
          title: words != null ? `Turn failed: ${words.what}` : "Turn failed",
          detail: asString(payload.message),
          next:
            words != null
              ? words.next
              : "Open the turn's trace for the cause, or send a message to try again.",
          createdAt: rec.createdAt,
        });
        break;
      }
      case "cancelled": {
        out.push({
          kind: "lifecycle",
          seq: rec.seq,
          divider: "cancelled",
          title: "Turn stopped",
          detail: null,
          next: "Send a message to continue.",
          createdAt: rec.createdAt,
        });
        break;
      }
      case "compaction_marker": {
        out.push({
          kind: "lifecycle",
          seq: rec.seq,
          divider: "compacted",
          title: "History compacted",
          detail: null,
          next: null,
          createdAt: rec.createdAt,
        });
        break;
      }
      case "graph_transition": {
        const nodeId = asString(payload.node_id);
        const phase = asString(payload.phase);
        out.push({
          kind: "lifecycle",
          seq: rec.seq,
          divider: "graph_transition",
          title:
            nodeId != null
              ? `Node ${nodeId} ${phase ?? "changed"}`
              : "Graph step",
          detail: null,
          next: null,
          createdAt: rec.createdAt,
        });
        break;
      }
      case "invocation_divider": {
        const inv =
          typeof payload.invocation === "number" ? payload.invocation : null;
        out.push({
          kind: "lifecycle",
          seq: rec.seq,
          divider: "invocation",
          title: inv != null ? `Invocation ${inv}` : "New invocation",
          detail: null,
          next: null,
          createdAt: rec.createdAt,
        });
        break;
      }
      case "agent_marker": {
        out.push({
          kind: "lifecycle",
          seq: rec.seq,
          divider: "binding",
          title: "Agent changed",
          detail: null,
          next: null,
          createdAt: rec.createdAt,
        });
        break;
      }
      case "yielded": {
        out.push({
          kind: "lifecycle",
          seq: rec.seq,
          divider: "yield",
          title: "Waiting",
          detail: asString(payload.tool_name),
          next: null,
          createdAt: rec.createdAt,
        });
        break;
      }
      case "resumed": {
        out.push({
          kind: "lifecycle",
          seq: rec.seq,
          divider: "resume",
          title: "Resumed",
          detail: null,
          next: null,
          createdAt: rec.createdAt,
        });
        break;
      }
      default:
        // done, llm_call, compaction_note, client_action, canvas_op,
        // canvas_event, pause_superseded, rewind_marker, history_edit:
        // trace-only or structural; the transcript does not show them.
        break;
    }
    if (isSessionTurnClosing(rec)) windowIndex += 1;
  }

  return out;
}

// ---- plain-language failure words (port of the legacy NV_failureWords) ------

export interface FailureWords {
  what: string;
  next: string;
}

const FAILURE_WORDS: Record<string, FailureWords> = {
  server_error: {
    what: "the model provider had a server error",
    next: "Send a message to try again in a moment. If it keeps happening, check the provider's status.",
  },
  network_error: {
    what: "the connection to the model provider failed",
    next: "Send a message to try again. If it keeps happening, check that the provider is running and its address is right.",
  },
  rate_limit: {
    what: "the model provider is rate limiting requests",
    next: "Wait a moment, then send a message to try again.",
  },
  auth_error: {
    what: "the model provider rejected the credentials",
    next: "Check the provider's API key, then send a message to try again.",
  },
  stream_timeout: {
    what: "the model stopped sending data in the middle of its answer",
    next: "Send a message to try again. If it keeps happening, the model may be overloaded or the provider's request timeout may be too short.",
  },
  generation_timeout: {
    what: "the model took longer than the provider's total time limit to answer",
    next: "Send a message to try again, ask for something smaller, or raise the provider's total time limit.",
  },
  context_overflow_unrecoverable: {
    what: "the conversation no longer fits the model's context window",
    next: "Start a new session, or switch the agent to a model with a larger context window.",
  },
  bad_request: {
    what: "the model provider rejected the request",
    next: "Open the turn's trace for the provider's message; the agent's model or settings may not suit this provider.",
  },
  connect_timeout: {
    what: "the model provider did not accept the connection in time",
    next: "Check that the provider is running and reachable, then send a message to try again.",
  },
  machine_offline: {
    what: "the machine this workspace is on was offline or could not be used",
    next: "Send a message to try again once the machine is back.",
  },
  workspace_unreachable: {
    what: "the connection to the workspace was lost",
    next: "Send a message to try again. A command that was running may or may not have finished.",
  },
  database_unreachable: {
    what: "the connection to primer's database was lost",
    next: "Send a message to try again once the database is back.",
  },
  llm_stream_error: {
    what: "the model stopped answering part-way through",
    next: "Send a message to try again. If it keeps happening, check the provider's status.",
  },
  max_tokens: {
    what: "the reply was cut off at the output length limit",
    next: "Send a message to go on.",
  },
  content_filter: {
    what: "the model provider's content filter stopped the reply",
    next: "Send a message that asks for something else.",
  },
  repeated_reply: {
    what: "the model only repeated itself",
    next: "Send a message to try again, or ask for something smaller.",
  },
  tool_turn_cap: {
    what: "the agent reached its limit of tool turns (Max tool turns)",
    next: "Send a message to restart the session.",
  },
  turn_wall_clock: {
    what: "the agent reached its time limit for one turn",
    next: "Send a message to restart the session.",
  },
  never_started: {
    what: "the session never started",
    next: "Send a message to restart it.",
  },
};

export function failureWords(code: string): FailureWords | null {
  return (
    (Object.hasOwn(FAILURE_WORDS, code) ? FAILURE_WORDS[code] : undefined) ??
    null
  );
}

// ---- the reactive state + the non-reactive handle ---------------------------

export interface LivePart {
  partId: string;
  kind: "text" | "reasoning" | "tool_call";
  toolName?: string;
  text: string;
  startedAt: string;
  state: "streaming" | "done";
}

export interface OptimisticMessage {
  clientId: string;
  text: string;
  attachments: Array<{ path: string }>;
  createdAt: string;
  status: "sending" | "failed";
  errorMessage?: string;
}

export type ConnState = "connecting" | "live" | "error";

// The finer-grained sub-state of an in-flight turn, mirrored from the
// session row's agent_phase (and the tap's phase delta frames).
export type AgentPhase =
  "thinking" | "responding" | "executing" | "waiting" | "retrying";

const AGENT_PHASES: ReadonlySet<string> = new Set([
  "thinking",
  "responding",
  "executing",
  "waiting",
  "retrying",
]);

export interface SessionStoreState {
  durableVersion: number;
  completedItems: TranscriptItem[];
  liveParts: LivePart[];
  optimisticMessages: OptimisticMessage[];
  connState: ConnState;
  turnStatus: string | null;
  sessionStatus: string | null;
  // The live turn's sub-state: null when no turn is in flight. Driven by the
  // session row (syncSessionRow) and the tap's phase frames.
  agentPhase: AgentPhase | null;
  // Set only while agentPhase is "retrying": when the next try is (null once
  // it was asked for now) and the failure code of the last one.
  retryAt: string | null;
  retryReason: string | null;
  // When the current turn started (ISO), null when idle. Drives the
  // elapsed clock in the activity indicator.
  turnStartedAt: string | null;
  // The turn number the live state belongs to; fences stale phase writes.
  turnNo: number | null;
  // True between an optimistic send and the server confirming the turn is
  // active: the activity indicator shows while the POST is still in flight.
  turnActiveOptimistic: boolean;
  hasOlder: boolean;
  // Which page the last read failed on, if it failed.
  readFailed: "newest" | "older" | null;
  totalRecords: number;
}

// The delta frames are ephemeral and id-keyed (primer/tap/delta.py). Their
// wire classes are distinct from the durable record kinds.
const DELTA_CLASSES = new Set([
  "part_start",
  "text_delta",
  "reasoning_delta",
  "tool_input_delta",
  "part_end",
  "phase",
  "canvas",
]);

export interface SessionStoreHandle {
  wid: string;
  sid: string;
  store: StoreApi<SessionStoreState>;
  // Non-reactive bookkeeping.
  recordsBySeq: CanonicalRecord[];
  recordMap: Map<number, CanonicalRecord>;
  finalizedPartIds: Set<string>;
  // The delta frames already used: two open streams can carry the same one.
  seenFrames: Set<string>;
  legacyRecords: CanonicalRecord[];
  pendingDeltas: Map<string, string>;
  flushTimer: ReturnType<typeof setTimeout> | null;
  optimisticAfterSeq: number;
  refs: number;
  evictTimer: ReturnType<typeof setTimeout> | null;
  catchUpInFlight: boolean;
  // Where a catch-up asked for during that read starts, once it is done.
  catchUpNext: number | null;
  // Log lines read back from the end: where the next older page starts. Not
  // the records held: a history line counts on the server and draws nothing.
  tailRead: number;
}

const STORES = new Map<string, SessionStoreHandle>();
const STORE_KEY_PREFIX = "session-store:";

function storeKey(wid: string, sid: string): string {
  return `${STORE_KEY_PREFIX}${wid}:${sid}`;
}

const EVICT_AFTER_MS = 10 * 60 * 1000;

function initialState(): SessionStoreState {
  return {
    durableVersion: 0,
    completedItems: [],
    liveParts: [],
    optimisticMessages: [],
    connState: "connecting",
    turnStatus: null,
    sessionStatus: null,
    agentPhase: null,
    retryAt: null,
    retryReason: null,
    turnStartedAt: null,
    turnNo: null,
    turnActiveOptimistic: false,
    hasOlder: false,
    readFailed: null,
    totalRecords: 0,
  };
}

// Create (or return the existing) store for one (wid, sid).
export function getSessionStore(wid: string, sid: string): SessionStoreHandle {
  const key = storeKey(wid, sid);
  const existing = STORES.get(key);
  if (existing) {
    // Re-retain cancels a pending eviction.
    if (existing.evictTimer != null) {
      clearTimeout(existing.evictTimer);
      existing.evictTimer = null;
    }
    return existing;
  }
  const handle: SessionStoreHandle = {
    wid,
    sid,
    store: createStore<SessionStoreState>()(() => initialState()),
    recordsBySeq: [],
    recordMap: new Map(),
    finalizedPartIds: new Set(),
    seenFrames: new Set(),
    legacyRecords: [],
    pendingDeltas: new Map(),
    flushTimer: null,
    optimisticAfterSeq: 0,
    refs: 0,
    evictTimer: null,
    catchUpInFlight: false,
    catchUpNext: null,
    tailRead: 0,
  };
  STORES.set(key, handle);
  scheduleEvict(handle);
  return handle;
}

export function peekSessionStore(
  wid: string,
  sid: string,
): SessionStoreHandle | null {
  return STORES.get(storeKey(wid, sid)) ?? null;
}

// All stores for a workspace (the hub's catch-up and cursor walk these).
export function storesForWorkspace(wid: string): SessionStoreHandle[] {
  const prefix = `${STORE_KEY_PREFIX}${wid}:`;
  const out: SessionStoreHandle[] = [];
  for (const [key, handle] of STORES) {
    if (key.startsWith(prefix)) out.push(handle);
  }
  return out;
}

function scheduleEvict(handle: SessionStoreHandle): void {
  if (handle.evictTimer != null) return;
  handle.evictTimer = setTimeout(() => {
    handle.evictTimer = null;
    evictIfIdle(handle);
  }, EVICT_AFTER_MS);
}

function hasSubscribers(handle: SessionStoreHandle): boolean {
  // Zustand tracks listener count internally; we approximate liveness by the
  // ref count plus whether any selector subscription is active. The ref count
  // is the authoritative "a consumer holds it" signal.
  return handle.refs > 0;
}

function evictIfIdle(handle: SessionStoreHandle): boolean {
  if (hasSubscribers(handle)) return false;
  const key = storeKey(handle.wid, handle.sid);
  if (STORES.get(key) !== handle) return false;
  if (handle.flushTimer != null) {
    clearTimeout(handle.flushTimer);
    handle.flushTimer = null;
  }
  STORES.delete(key);
  return true;
}

// A consumer holding the store: the tap catches such a store up on reconnect
// and puts it in the resume cursor.
export function retainSessionStore(handle: SessionStoreHandle): void {
  handle.refs += 1;
  if (handle.evictTimer != null) {
    clearTimeout(handle.evictTimer);
    handle.evictTimer = null;
  }
}

export function releaseSessionStore(handle: SessionStoreHandle): void {
  handle.refs = Math.max(0, handle.refs - 1);
  if (handle.refs <= 0) scheduleEvict(handle);
}

// ---- the high-water seq (the resume cursor's anchor) ------------------------

export function highWater(handle: SessionStoreHandle): number {
  const last = handle.recordsBySeq[handle.recordsBySeq.length - 1];
  const seq = last && typeof last.seq === "number" ? last.seq : 0;
  return Math.max(seq, handle.optimisticAfterSeq);
}

// ---- inserting a durable record (O(1) append / binary-search insert) --------

function insertRecord(
  handle: SessionStoreHandle,
  rec: CanonicalRecord,
): boolean {
  if (rec.legacy) {
    // Legacy user rows are the fallback for an instruction that has not
    // landed its seq-numbered user_input yet: dedupe by trimmed text against
    // the user_input/steer records (a real record always wins) and against
    // the other legacy rows. They append at the TAIL, never ahead of the
    // durable log.
    const text = (asString(rec.payload.text) ?? "").trim();
    if (!text) return false;
    const alreadyReal = handle.recordsBySeq.some(
      (r) =>
        (r.kind === "user_input" || r.kind === "steer") &&
        (asString(r.payload.text) ?? "").trim() === text,
    );
    if (alreadyReal) return false;
    const alreadyLegacy = handle.legacyRecords.some(
      (r) => (asString(r.payload.text) ?? "").trim() === text,
    );
    if (alreadyLegacy) return false;
    handle.legacyRecords.push(rec);
    return true;
  }

  const seq = rec.seq;
  if (!Number.isFinite(seq) || seq <= 0) return false;
  if (handle.recordMap.has(seq)) return false;

  handle.recordMap.set(seq, rec);
  const arr = handle.recordsBySeq;
  const last = arr[arr.length - 1];
  if (last == null || last.seq < seq) {
    // In-order append: O(1).
    arr.push(rec);
  } else {
    // Out of order: binary-search the insertion point.
    let lo = 0;
    let hi = arr.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      const candidate = arr[mid];
      if (candidate != null && candidate.seq < seq) lo = mid + 1;
      else hi = mid;
    }
    arr.splice(lo, 0, rec);
  }
  return true;
}

// ---- finalizing live parts --------------------------------------------------

// A durable record that carries a part_id REPLACES the accumulated live part
// and marks it final. The durable record is authoritative; later deltas for
// the same part_id are no-ops.
function finalizePartByRecord(
  handle: SessionStoreHandle,
  rec: CanonicalRecord,
): void {
  const payload = rec.payload;
  let partId = asString(payload.part_id);
  if (partId == null && rec.kind === "tool_call") {
    partId = asString(payload.id);
  }
  if (partId == null) return;
  handle.finalizedPartIds.add(partId);
  handle.pendingDeltas.delete(partId);
  const parts = handle.store.getState().liveParts;
  const idx = parts.findIndex((p) => p.partId === partId);
  if (idx >= 0) {
    const next = parts.slice();
    next.splice(idx, 1);
    handle.store.setState({ liveParts: next });
  }
}

// Finalize every live part that never got its durable record: the turn is
// over, so it will not. Zero stuck "streaming" parts can survive.
function finalizeLingeringParts(handle: SessionStoreHandle): void {
  if (handle.flushTimer != null) {
    clearTimeout(handle.flushTimer);
    handle.flushTimer = null;
  }
  handle.pendingDeltas.clear();
  const parts = handle.store.getState().liveParts;
  if (parts.length === 0) return;
  for (const p of parts) handle.finalizedPartIds.add(p.partId);
  handle.store.setState({ liveParts: [] });
}

// Commit the durable snapshot after a batch of records was inserted: reconcile
// parts + optimistic rows, run the turn-closing cleanup, and recompute
// completedItems ONCE. This is the single durable-commit path shared by live
// frames, REST catch-up and the initial seed.
function commitDurable(
  handle: SessionStoreHandle,
  records: CanonicalRecord[],
): void {
  for (const rec of records) {
    finalizePartByRecord(handle, rec);
    if (
      (rec.kind === "user_input" || rec.kind === "steer") &&
      rec.seq > handle.optimisticAfterSeq
    ) {
      reconcileOptimistic(handle, rec);
    }
  }
  const last = handle.recordsBySeq[handle.recordsBySeq.length - 1];
  const tailClosing = last != null && isSessionTurnClosing(last);
  if (tailClosing || rowSaysIdle(handle)) {
    finalizeLingeringParts(handle);
    // The turn is over: clear the live indicator state too. A durable
    // terminal record flips turnStatus to idle so the indicator disappears
    // the moment the done/cancelled/error record lands, even before the next
    // session row read.
    const clear: Partial<SessionStoreState> = {
      agentPhase: null,
      turnStartedAt: null,
      turnActiveOptimistic: false,
    };
    if (tailClosing) clear.turnStatus = "idle";
    handle.store.setState(clear);
  }
  // Prune legacy user rows whose text has now landed as a real
  // user_input/steer record: a batch can insert the legacy row BEFORE the
  // real record (the order a messages.jsonl page arrives in), so the
  // insert-time dedupe alone would miss it. The real record always wins.
  if (handle.legacyRecords.length > 0) {
    handle.legacyRecords = handle.legacyRecords.filter((leg) => {
      const text = (asString(leg.payload.text) ?? "").trim();
      return !handle.recordsBySeq.some(
        (r) =>
          (r.kind === "user_input" || r.kind === "steer") &&
          (asString(r.payload.text) ?? "").trim() === text,
      );
    });
  }
  const state = handle.store.getState();
  handle.store.setState({
    durableVersion: state.durableVersion + 1,
    completedItems: foldTranscriptItems([
      ...handle.recordsBySeq,
      ...handle.legacyRecords,
    ]),
    totalRecords: handle.recordsBySeq.length,
  });
}

// ---- the durable-record apply path -----------------------------------------

function applyDurableRecord(
  handle: SessionStoreHandle,
  rec: CanonicalRecord,
): void {
  const inserted = insertRecord(handle, rec);
  if (!inserted) return;
  // Commit the durable snapshot: reconcile parts + optimistic rows, run the
  // turn-closing cleanup, and recompute completedItems ONLY here (never on the
  // 50ms token deltas).
  commitDurable(handle, [rec]);
}

// The phases that are live while no turn runs: "executing", tool calls that run as
// jobs, and "retrying", an answered session that waits for its workspace before
// its turn goes on.
const LIVE_WITHOUT_A_TURN: readonly unknown[] = ["executing", "retrying"];

// Whether the session's polled/pushed row says the turn is done.
function rowSaysIdle(handle: SessionStoreHandle): boolean {
  const s = handle.store.getState();
  return (
    (s.turnStatus === "idle" && !LIVE_WITHOUT_A_TURN.includes(s.agentPhase)) ||
    s.sessionStatus === "ended"
  );
}

// The fields of a session row the live indicator reads. Loose on purpose:
// callers pass whatever slice of the REST row they hold.
export interface SessionRowSync {
  status?: string | null;
  turn_status?: string | null;
  agent_phase?: string | null;
  turn_started_at?: string | null;
  turn_no?: number | null;
  retry_at?: string | null;
  retry_reason?: string | null;
}

// Whether a turn can be stopped. A parked turn reads idle in turn_status while
// the row still says running.
export function rowRunning(row: SessionRowSync): boolean {
  return (
    row.turn_status === "running" ||
    row.turn_status === "claimable" ||
    row.turn_status === "arming" ||
    row.status === "running"
  );
}

// The two retry fields that go with a phase, from a row or a phase frame.
function retryFields(
  phase: string | null,
  from: { retry_at?: unknown; retry_reason?: unknown },
): Pick<SessionStoreState, "retryAt" | "retryReason"> {
  const text = (value: unknown): string | null =>
    phase === "retrying" && typeof value === "string" ? value : null;
  return { retryAt: text(from.retry_at), retryReason: text(from.retry_reason) };
}

// Sync the store's live-turn fields from a session row. The row is the
// server's authoritative view: an active row confirms the turn (clearing any
// optimistic flag), an idle/ended row clears the whole live state, and a
// redundant row (nothing changed) does not notify subscribers at all.
export function syncSessionRow(
  handle: SessionStoreHandle,
  row: SessionRowSync,
): void {
  const state = handle.store.getState();
  const turnStatus = row.turn_status ?? null;
  const sessionStatus = row.status ?? null;
  const turnNo = typeof row.turn_no === "number" ? row.turn_no : state.turnNo;
  const liveWithoutATurn =
    sessionStatus !== "paused" &&
    turnStatus === "idle" &&
    LIVE_WITHOUT_A_TURN.includes(row.agent_phase);
  const activeFromRow =
    sessionStatus !== "ended" &&
    (turnStatus === "running" ||
      turnStatus === "claimable" ||
      turnStatus === "arming" ||
      liveWithoutATurn);
  const idleFromRow =
    sessionStatus === "ended" || (turnStatus === "idle" && !liveWithoutATurn);

  const patch: Partial<SessionStoreState> = {};
  if (idleFromRow) {
    Object.assign(patch, { agentPhase: null, ...retryFields(null, row) });
    patch.turnStartedAt = null;
    patch.turnActiveOptimistic = false;
  } else if (activeFromRow) {
    // The server confirmed the turn: the optimistic flag stands down. An
    // unknown or absent phase keeps the last one we saw.
    patch.agentPhase =
      typeof row.agent_phase === "string" && AGENT_PHASES.has(row.agent_phase)
        ? (row.agent_phase as AgentPhase)
        : state.agentPhase;
    patch.turnStartedAt =
      row.turn_started_at ?? state.turnStartedAt ?? new Date().toISOString();
    patch.turnActiveOptimistic = false;
    Object.assign(patch, retryFields(patch.agentPhase ?? null, row));
  }
  patch.turnStatus = turnStatus;
  patch.sessionStatus = sessionStatus;
  patch.turnNo = turnNo;

  const changed = (Object.keys(patch) as Array<keyof SessionStoreState>).some(
    (key) => patch[key] !== state[key],
  );
  if (!changed) return;
  handle.store.setState(patch);
  if (idleFromRow && handle.store.getState().liveParts.length > 0) {
    finalizeLingeringParts(handle);
  }
}

// ---- delta frames (the ephemeral hot path) ---------------------------------

function extractToolName(frame: Record<string, unknown>): string | undefined {
  const direct = frame.name ?? frame.tool_name;
  if (typeof direct === "string" && direct) return direct;
  const payload = frame.payload;
  if (payload && typeof payload === "object") {
    const name = (payload as Record<string, unknown>).name;
    if (typeof name === "string" && name) return name;
  }
  return undefined;
}

function deltaKind(
  frame: Record<string, unknown>,
): "text" | "reasoning" | "tool_call" {
  const k = frame.kind;
  if (k === "reasoning") return "reasoning";
  if (k === "tool") return "tool_call";
  return "text";
}

function scheduleFlush(handle: SessionStoreHandle): void {
  if (handle.flushTimer != null) return;
  handle.flushTimer = setTimeout(() => {
    handle.flushTimer = null;
    flushDeltas(handle);
  }, 50);
}

function flushDeltas(handle: SessionStoreHandle): void {
  if (handle.pendingDeltas.size === 0) return;
  const parts = handle.store.getState().liveParts;
  let changed = false;
  const next = parts.map((p) => {
    const pending = handle.pendingDeltas.get(p.partId);
    if (pending != null && p.state === "streaming") {
      changed = true;
      return { ...p, text: p.text + pending };
    }
    return p;
  });
  handle.pendingDeltas.clear();
  if (changed) handle.store.setState({ liveParts: next });
}

// Whether this delta frame is new to the store. The oldest ids are forgotten:
// two streams of one server are never this many frames apart.
const SEEN_FRAMES = 500;
function isNewFrame(
  handle: SessionStoreHandle,
  frame: Record<string, unknown>,
): boolean {
  const id = asString(frame.frame_id);
  if (id == null) return true;
  if (handle.seenFrames.has(id)) return false;
  handle.seenFrames.add(id);
  if (handle.seenFrames.size > SEEN_FRAMES) {
    for (const oldest of handle.seenFrames) {
      handle.seenFrames.delete(oldest);
      break;
    }
  }
  return true;
}

function applyDeltaFrame(
  handle: SessionStoreHandle,
  frame: Record<string, unknown>,
): void {
  if (!isNewFrame(handle, frame)) return;
  const cls = frame.class;
  const partId = typeof frame.part_id === "string" ? frame.part_id : null;

  // Any live-turn frame stamps the turn's start time once: the indicator's
  // elapsed clock needs it even before the first token lands.
  if (
    cls === "part_start" ||
    cls === "text_delta" ||
    cls === "reasoning_delta" ||
    cls === "tool_input_delta"
  ) {
    const s = handle.store.getState();
    if (s.turnStartedAt == null) {
      handle.store.setState({ turnStartedAt: new Date().toISOString() });
    }
  }

  if (cls === "part_start") {
    if (partId != null && !handle.finalizedPartIds.has(partId)) {
      const parts = handle.store.getState().liveParts;
      if (!parts.some((p) => p.partId === partId)) {
        const next = [
          ...parts,
          {
            partId,
            kind: deltaKind(frame),
            toolName: extractToolName(frame),
            text: "",
            startedAt: new Date().toISOString(),
            state: "streaming" as const,
          },
        ];
        handle.store.setState({ liveParts: next });
      }
    }
    return;
  }

  if (
    cls === "text_delta" ||
    cls === "reasoning_delta" ||
    cls === "tool_input_delta"
  ) {
    if (partId == null || handle.finalizedPartIds.has(partId)) return;
    const delta = typeof frame.delta === "string" ? frame.delta : "";
    if (!delta) return;
    // A delta for an unknown part synthesizes the missed part_start (a client
    // that connected mid-response never saw it).
    const parts = handle.store.getState().liveParts;
    if (!parts.some((p) => p.partId === partId)) {
      handle.store.setState({
        liveParts: [
          ...parts,
          {
            partId,
            kind: deltaKind(frame),
            toolName: extractToolName(frame),
            text: "",
            startedAt: new Date().toISOString(),
            state: "streaming" as const,
          },
        ],
      });
    }
    handle.pendingDeltas.set(
      partId,
      (handle.pendingDeltas.get(partId) ?? "") + delta,
    );
    scheduleFlush(handle);
    return;
  }

  if (cls === "part_end") {
    // An early caret hint; the durable record is the real finalize. Flush now.
    if (partId != null) {
      const parts = handle.store.getState().liveParts;
      const idx = parts.findIndex((p) => p.partId === partId);
      if (idx >= 0 && parts[idx] && parts[idx].state === "streaming") {
        const next = parts.slice();
        const part = next[idx];
        if (part) next[idx] = { ...part, state: "done" };
        handle.store.setState({ liveParts: next });
      }
    }
    flushDeltas(handle);
    return;
  }

  if (cls === "phase") {
    // The turn's sub-state. Ignore unknown values, and fence stale writes:
    // a phase for a turn that already ended must not resurrect the indicator.
    const phase = frame.phase;
    if (typeof phase !== "string" || !AGENT_PHASES.has(phase)) return;
    const state = handle.store.getState();
    const frameTurnNo =
      typeof frame.turn_no === "number" ? frame.turn_no : null;
    if (
      frameTurnNo != null &&
      state.turnNo != null &&
      frameTurnNo < state.turnNo
    ) {
      return;
    }
    const patch: Partial<SessionStoreState> = {
      agentPhase: phase as AgentPhase,
      ...retryFields(phase, frame),
      turnStatus:
        state.turnStatus === "idle" || state.turnStatus == null
          ? "running"
          : state.turnStatus,
      turnStartedAt: state.turnStartedAt ?? new Date().toISOString(),
      turnNo: frameTurnNo ?? state.turnNo,
    };
    const changed = (Object.keys(patch) as Array<keyof SessionStoreState>).some(
      (key) => patch[key] !== state[key],
    );
    if (changed) handle.store.setState(patch);
    if (phase === "retrying") {
      // A tool call the broken reply was still writing gets no record of its own, so nothing else would take it away.
      const parts = handle.store.getState().liveParts;
      const kept = parts.filter((p) => p.kind !== "tool_call");
      if (kept.length < parts.length) {
        for (const p of parts)
          if (p.kind === "tool_call") handle.finalizedPartIds.add(p.partId);
        handle.store.setState({ liveParts: kept });
      }
    }
    return;
  }

  // canvas frames are session-scoped signals; the session view refetches on
  // them. We surface nothing here beyond a no-op (the canvas panel owns
  // those reads).
}

// ---- the single frame entry point (the hub routes here) --------------------

export function routeFrameToSessionStore(
  wid: string,
  frame: Record<string, unknown>,
): void {
  const sid = typeof frame.session_id === "string" ? frame.session_id : null;
  if (sid == null) return;
  const handle = peekSessionStore(wid, sid);
  if (handle == null) return; // the hub never creates a store
  applyFrame(handle, frame);
}

export function applyFrame(
  handle: SessionStoreHandle,
  frame: Record<string, unknown>,
): void {
  if (!frame || typeof frame !== "object") return;
  const sid = typeof frame.session_id === "string" ? frame.session_id : null;
  if (sid != null && sid !== handle.sid) return;

  const cls = frame.class;
  if (typeof cls === "string" && DELTA_CLASSES.has(cls)) {
    applyDeltaFrame(handle, frame);
    return;
  }

  // A durable record has a numeric seq.
  const seq = frame.seq;
  if (typeof seq === "number") {
    const rec = normalizeRecord(frame as IncomingRecord);
    if (rec != null) applyDurableRecord(handle, rec);
  }
}

// Set the connection state for every store of a workspace (the hub's single
// source). Called on open / error.
export function setWorkspaceConnState(wid: string, state: ConnState): void {
  for (const handle of storesForWorkspace(wid)) {
    if (handle.store.getState().connState !== state) {
      handle.store.setState({ connState: state });
    }
  }
}

// ---- optimistic send --------------------------------------------------------

function reconcileOptimistic(
  handle: SessionStoreHandle,
  rec: CanonicalRecord,
): void {
  const text = asString(rec.payload.text);
  const messages = handle.store.getState().optimisticMessages;
  const idx = messages.findIndex(
    (m) => m.status === "sending" && (text == null || m.text === text),
  );
  if (idx >= 0) {
    const next = messages.slice();
    next.splice(idx, 1);
    handle.store.setState({ optimisticMessages: next });
  }
  handle.optimisticAfterSeq = Math.max(handle.optimisticAfterSeq, rec.seq);
}

export interface SendOptions {
  text: string;
  attachments?: Array<{ path: string }>;
  mode?: "invoke" | "steer";
}

export interface SendResult {
  dropped_attachments: Array<{ path: string; reason?: string }> | null;
  [key: string]: unknown;
}

// Insert an optimistic user row BEFORE the POST and return the full response
// (preserving dropped_attachments so the Composer can warn). On rejection the
// row is marked failed with a one-click Retry / Dismiss.
export async function sendOptimisticMessage(
  wid: string,
  sid: string,
  opts: SendOptions,
): Promise<SendResult> {
  const handle = getSessionStore(wid, sid);
  const clientId = `opt-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const row: OptimisticMessage = {
    clientId,
    text: opts.text,
    attachments: opts.attachments ?? [],
    createdAt: new Date().toISOString(),
    status: "sending",
  };
  handle.store.setState((s) => ({
    optimisticMessages: [...s.optimisticMessages, row],
    // The turn is logically active from the moment the user sends, even
    // before the server confirms it: show the activity indicator at once.
    turnActiveOptimistic: true,
    turnStartedAt: s.turnStartedAt ?? new Date().toISOString(),
    agentPhase: s.agentPhase ?? "thinking",
  }));
  handle.optimisticAfterSeq = Math.max(
    handle.optimisticAfterSeq,
    highWater(handle),
  );

  const body: Record<string, unknown> = { instruction: opts.text };
  if (opts.attachments && opts.attachments.length > 0) {
    body.attachments = opts.attachments;
  }

  try {
    const res = await apiPost<SendResult>(
      `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/steer`,
      body,
    );
    return res;
  } catch (err) {
    const message =
      err instanceof ApiError ? (err.detail ?? err.message) : "Could not send";
    handle.store.setState((s) => {
      const optimisticMessages = s.optimisticMessages.map((m) =>
        m.clientId === clientId
          ? { ...m, status: "failed" as const, errorMessage: message }
          : m,
      );
      const patch: Partial<SessionStoreState> = { optimisticMessages };
      // Nothing else is in flight and the server never saw the turn: stand
      // the indicator down.
      const anySending = optimisticMessages.some((m) => m.status === "sending");
      if (!anySending && s.turnStatus !== "running") {
        patch.turnActiveOptimistic = false;
        patch.agentPhase = null;
      }
      return patch;
    });
    throw err;
  }
}

export function retryOptimisticMessage(
  wid: string,
  sid: string,
  clientId: string,
): void {
  const handle = peekSessionStore(wid, sid);
  if (handle == null) return;
  handle.store.setState((s) => ({
    optimisticMessages: s.optimisticMessages.map((m) =>
      m.clientId === clientId
        ? { ...m, status: "sending" as const, errorMessage: undefined }
        : m,
    ),
  }));
  const row = handle.store
    .getState()
    .optimisticMessages.find((m) => m.clientId === clientId);
  if (row == null) return;
  void sendOptimisticMessage(wid, sid, {
    text: row.text,
    attachments: row.attachments,
  }).catch(() => undefined);
}

export function dismissOptimisticMessage(
  wid: string,
  sid: string,
  clientId: string,
): void {
  const handle = peekSessionStore(wid, sid);
  if (handle == null) return;
  handle.store.setState((s) => ({
    optimisticMessages: s.optimisticMessages.filter(
      (m) => m.clientId !== clientId,
    ),
  }));
}

// ---- REST catch-up (the SS_catchUp regression fix) --------------------------

const CATCHUP_PAGE = 1000;
const CATCHUP_MAX_PAGES = 10;

// Re-read the REST log after the high-water and merge anything the tap missed.
// After inserting ALL records, if the tail record is turn-closing OR the
// session's row says idle/ended, lingering live parts are finalized - this is
// what permanently fixes the stuck-streaming-parts bug on reconnect.
export async function catchUpSession(
  handle: SessionStoreHandle,
  from: number = highWater(handle),
): Promise<void> {
  if (handle.catchUpInFlight) {
    // The read in flight may be past this point already: go again after it.
    handle.catchUpNext = Math.min(from, handle.catchUpNext ?? from);
    return;
  }
  handle.catchUpInFlight = true;
  const all: CanonicalRecord[] = [];
  let afterSeq = from;
  let pages = 0;
  try {
    for (;;) {
      pages += 1;
      const res = await apiGet<{ items: IncomingRecord[]; total?: number }>(
        `/sessions/${encodeURIComponent(handle.sid)}/messages?after_seq=${afterSeq}&limit=${CATCHUP_PAGE}`,
      );
      const items = Array.isArray(res.items) ? res.items : [];
      for (const item of items) {
        const rec = normalizeRecord(item);
        if (rec != null) all.push(rec);
      }
      const lastItem = items[items.length - 1];
      const lastSeqRaw =
        lastItem != null ? (lastItem as TapDurableFrame).seq : undefined;
      const lastSeq = typeof lastSeqRaw === "number" ? lastSeqRaw : null;
      if (
        items.length >= CATCHUP_PAGE &&
        pages < CATCHUP_MAX_PAGES &&
        lastSeq != null
      ) {
        afterSeq = lastSeq;
      } else {
        break;
      }
    }
  } catch {
    // best-effort; the next reconnect or poll retries.
  }

  let merged = 0;
  for (const rec of all) {
    if (insertRecord(handle, rec)) merged += 1;
  }

  if (merged > 0) {
    commitDurable(handle, all);
  }
  handle.catchUpInFlight = false;
  const next = handle.catchUpNext;
  if (next !== null) {
    handle.catchUpNext = null;
    await catchUpSession(handle, next);
  }
}

// A status-only catch-up for stores no transcript reads (a pulse dot): one
// tail read applied to the row status alone.
export async function catchUpSessionStatus(
  handle: SessionStoreHandle,
): Promise<void> {
  if (handle.catchUpInFlight) return;
  handle.catchUpInFlight = true;
  try {
    const res = await apiGet<{ items: IncomingRecord[] }>(
      `/sessions/${encodeURIComponent(handle.sid)}/messages?tail=1&limit=50`,
    );
    const items = Array.isArray(res.items) ? res.items : [];
    const after = highWater(handle);
    let applied = false;
    for (const item of items) {
      const rec = normalizeRecord(item);
      if (rec == null || rec.seq <= after) continue;
      handle.optimisticAfterSeq = Math.max(handle.optimisticAfterSeq, rec.seq);
      applied = true;
    }
    if (applied) {
      handle.store.setState({ turnStatus: handle.store.getState().turnStatus });
    }
  } catch {
    // best-effort; the next reconnect retries.
  }
  handle.catchUpInFlight = false;
}

// Whether a store is one an open session document reads (a transcript
// subscriber): only those get the full catch-up and the resume cursor.
export function storeHasTranscriptReader(handle: SessionStoreHandle): boolean {
  return handle.refs > 0;
}

// ---- REST seed + "load earlier" (the transcript's initial window) ----------

const SEED_PAGE = 200;

// One page counted from the end of the log, offset 0 being the newest. The
// server counts every line, so the position is kept in lines. Appends shift a
// later page towards newer lines: it can repeat records, never skip one.
// Null when the read failed.
async function readTailPage(
  handle: SessionStoreHandle,
  offset: number,
): Promise<CanonicalRecord[] | null> {
  try {
    const older = offset > 0 ? `&offset=${offset}` : "";
    const res = await apiGet<{ items: IncomingRecord[]; total?: number }>(
      `/sessions/${encodeURIComponent(handle.sid)}/messages?tail=1&limit=${SEED_PAGE}${older}`,
    );
    const items = Array.isArray(res.items) ? res.items : [];
    const records: CanonicalRecord[] = [];
    for (const item of items) {
      const rec = normalizeRecord(item);
      if (rec != null) records.push(rec);
    }
    let merged = 0;
    for (const rec of records) {
      if (insertRecord(handle, rec)) merged += 1;
    }
    if (merged > 0) commitDurable(handle, records);
    // The newest page starts the position over: more than a page may have
    // arrived since. An older one moves it only from where it began.
    if (offset === 0 || offset === handle.tailRead) {
      handle.tailRead = offset + items.length;
    }
    const total = typeof res.total === "number" ? res.total : handle.tailRead;
    handle.store.setState({
      hasOlder: items.length > 0 && handle.tailRead < total,
      readFailed: null,
    });
    return records;
  } catch {
    // Not knowing what is there is not having read it all.
    const readFailed = offset === 0 ? "newest" : "older";
    handle.store.setState({ hasOlder: true, readFailed });
    return null;
  }
}

// Seed the store with the NEWEST page of the log. Answers that page's newest
// seq, where a catch-up starts, or null when the read failed.
export async function seedSessionTail(
  handle: SessionStoreHandle,
): Promise<number | null> {
  const page = await readTailPage(handle, 0);
  return page === null ? null : Math.max(0, ...page.map((rec) => rec.seq));
}

// The next OLDER page. False when the read failed.
export async function loadEarlierRecords(
  handle: SessionStoreHandle,
): Promise<boolean> {
  return (await readTailPage(handle, handle.tailRead)) !== null;
}

// Older pages one after another, while `next` names a store that somebody
// still holds: a page can add nothing to show, so one is often not enough.
export async function readEarlier(
  next: () => SessionStoreHandle | null,
): Promise<void> {
  for (let store = next(); store !== null && store.refs > 0; store = next()) {
    if (!(await loadEarlierRecords(store))) return;
  }
}

// One press starts one run of pages, and the run ends with the view.
export function useReadEarlier(): (
  next: () => SessionStoreHandle | null,
) => Promise<void> {
  const busy = useRef(false);
  const open = useRef(true);
  useEffect(() => {
    open.current = true;
    return () => {
      open.current = false;
    };
  }, []);
  return useCallback(async (next) => {
    if (busy.current) return;
    busy.current = true;
    await readEarlier(() => (open.current ? next() : null));
    busy.current = false;
  }, []);
}

// ---- React binding (proper selector hooks, no inline subscribe lambdas) ----

export function useSessionStoreState<T>(
  handle: SessionStoreHandle,
  selector: (state: SessionStoreState) => T,
): T {
  return useStore(handle.store, selector);
}

// ---- the (wid, sid) context + convenience hooks ----------------------------

export interface SessionIds {
  wid: string;
  sid: string;
}

export const SessionContext = createContext<SessionIds | null>(null);

export function useSessionIds(): SessionIds | null {
  return useContext(SessionContext);
}

// A stable no-op store for components rendered outside a SessionContext, so
// the selector hook below is ALWAYS called (Rules of Hooks) even when there is
// no session to read.
const DUMMY_HANDLE: SessionStoreHandle = {
  wid: "",
  sid: "",
  store: createStore<SessionStoreState>()(() => initialState()),
  recordsBySeq: [],
  recordMap: new Map(),
  finalizedPartIds: new Set(),
  seenFrames: new Set(),
  legacyRecords: [],
  pendingDeltas: new Map(),
  flushTimer: null,
  optimisticAfterSeq: 0,
  refs: 0,
  evictTimer: null,
  catchUpInFlight: false,
  catchUpNext: null,
  tailRead: 0,
};

// The store for the current session context, or a stable no-op store when
// there is none. getSessionStore is a plain function, so the conditional
// below does not break the Rules of Hooks.
export function useSessionHandle(): SessionStoreHandle {
  const ids = useSessionIds();
  return ids != null ? getSessionStore(ids.wid, ids.sid) : DUMMY_HANDLE;
}

export function useCompletedItems(): TranscriptItem[] {
  const handle = useSessionHandle();
  return useSessionStoreState(handle, (s) => s.completedItems);
}

export function useLiveParts(): LivePart[] {
  const handle = useSessionHandle();
  return useSessionStoreState(handle, (s) => s.liveParts);
}

export function useOptimisticMessages(): OptimisticMessage[] {
  const handle = useSessionHandle();
  return useSessionStoreState(handle, (s) => s.optimisticMessages);
}

// Primitive-slice hooks for the live indicator. Each reads ONE primitive via
// its own useStore call (never a freshly allocated object), so
// useSyncExternalStore never loops. Safe outside a SessionContext: the hook
// falls back to the stable no-op store.

export function useTurnStatus(): string | null {
  const handle = useSessionHandle();
  return useSessionStoreState(handle, (s) => s.turnStatus);
}

export function useAgentPhase(): AgentPhase | null {
  const handle = useSessionHandle();
  return useSessionStoreState(handle, (s) => s.agentPhase);
}

export function useRetryAt(): string | null {
  const handle = useSessionHandle();
  return useSessionStoreState(handle, (s) => s.retryAt);
}

export function useRetryReason(): string | null {
  const handle = useSessionHandle();
  return useSessionStoreState(handle, (s) => s.retryReason);
}

export function useTurnStartedAt(): string | null {
  const handle = useSessionHandle();
  return useSessionStoreState(handle, (s) => s.turnStartedAt);
}

export function useTurnActiveOptimistic(): boolean {
  const handle = useSessionHandle();
  return useSessionStoreState(handle, (s) => s.turnActiveOptimistic);
}
