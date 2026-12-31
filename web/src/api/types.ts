// Wire-contract types the console codes against. Row shapes come from the
// generated OpenAPI schema; the loose shapes below are for endpoints the
// schema types only as free dicts (yields/pending) or projections the
// console does not need in full (palette catalog rows).
import type { components } from "@/api/schema";

export type AuthStatus = components["schemas"]["AuthStatus"];
export type SetupStateResponse = components["schemas"]["SetupStateResponse"];
export type SsoProvider = components["schemas"]["SsoProviderOut"];
export type Capabilities = components["schemas"]["CapabilitiesResponse"];
export type Workspace = components["schemas"]["Workspace"];
export type WorkspaceSession = components["schemas"]["WorkspaceSession"];
export type SessionCounts = components["schemas"]["SessionCounts"];
export type SessionTreeRow = components["schemas"]["SessionTreeRow"];
export type SessionTree = components["schemas"]["SessionTreeResponse"];
export type SessionDescendants =
  components["schemas"]["SessionDescendantsResponse"];
export type FileEntry = components["schemas"]["FileEntry"];
export type WorkspaceTodos = components["schemas"]["WorkspaceTodosResponse"];
export type AccessView = components["schemas"]["AccessView"];
export type Agent = components["schemas"]["Agent"];
export type Graph = components["schemas"]["Graph"];
export type Toolset = components["schemas"]["Toolset"];
export type LLMProvider = components["schemas"]["LLMProvider"];
export type ModelProfile = components["schemas"]["ModelProfile"];
export type WorkspaceTemplate = components["schemas"]["WorkspaceTemplate"];
export type WorkspaceProvider = components["schemas"]["WorkspaceProvider"];
export type Collection = components["schemas"]["Collection"];
export type Secret = components["schemas"]["Secret"];
export type ToolApprovalPolicy = components["schemas"]["ToolApprovalPolicy"];
export type Channel = components["schemas"]["Channel"];
export type Subscription = components["schemas"]["SubscriptionView"];
export type ArtifactInfo = components["schemas"]["ArtifactInfo"];
export type ArtifactListing = components["schemas"]["ArtifactListing"];

// The offset page shape every list endpoint answers (OffsetPageResponse).
export interface PageResp<T> {
  items: T[];
  total?: number | null;
  offset?: number;
  length?: number;
  next_cursor?: string | null;
}

// The approval preview the server attaches to approval rows (workspaces.py
// _approval_preview): the tool name plus a one-line argument summary.
export interface PendingYieldApproval {
  tool_name?: string;
  arguments?: string;
  truncated?: boolean;
  argument_keys?: string[];
}

// GET /v1/yields/pending (workspaces.py): a workspace-shaped projection of
// everything parked on a human. kind is "approval" | "ask" | "parked". One
// row per session: gate_id / tool_call_id name its primary gate only.
export interface PendingYieldItem {
  workspace_id: string;
  workspace_name?: string | null;
  session_id: string;
  session_name?: string | null;
  kind: "approval" | "ask" | "parked";
  created_at?: string;
  prompt?: string;
  approval?: PendingYieldApproval | null;
  // The id of the session's primary gate: sent back with the decision.
  gate_id?: string | null;
  tool_call_id?: string | null;
}

export interface PendingYieldsResp {
  items: PendingYieldItem[];
  total?: number;
}

// GET /v1/workspaces/{wid}/sessions/{sid}/yields/pending: EVERY undecided
// gate of one session, one item each. kind is "approval" for a tool-approval
// gate, "ask_user" for a question, or the waiting tool's name for a machine
// wait.
export interface SessionPendingYieldItem {
  session_id: string;
  kind: string;
  prompt?: string | null;
  tool_call_id?: string | null;
  // The id of THIS gate, sent back with the decision.
  gate_id?: string | null;
  // The wake key this gate waits on; null when the park recorded none.
  event_key?: string | null;
  parked_at?: string | null;
  approvers?: unknown;
  resume_metadata?: {
    original_call?: { id?: string; name?: string; arguments?: unknown } | null;
    response_schema?: unknown;
    // The server sends each choice as an object {label, description?}; the
    // label is what goes back in the answer.
    choices?: { label: string; description?: string | null }[] | null;
    multiple?: boolean | null;
    allow_other?: boolean | null;
  };
}

export interface SessionPendingYieldsResp {
  items: SessionPendingYieldItem[];
}

// POST /v1/llm_providers/_discover_models: {"models": [{name, context_length?}]}
export interface DiscoveredModelsResp {
  models: Array<{ name: string; context_length?: number | null }>;
}

// The palette's catalog search only needs an id and a name per row; every
// catalog entity (agents, graphs, toolsets, providers, profiles, templates,
// collections, triggers, channels, approval policies, secrets) exposes at
// least one of those, so one loose row type covers all of them.
export interface CatalogRow {
  id?: string | null;
  name?: string | null;
  description?: string | null;
}

// GET /v1/collections/system/documents: the wiki's pages.
export interface WikiDocList {
  documents: Array<{ path: string }>;
}
