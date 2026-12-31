import { apiGet } from "@/api/client";
import type {
  SessionPendingYieldItem,
  SessionPendingYieldsResp,
} from "@/api/types";
import type { GateInfo } from "./GateCard";

// One list entry becomes one card. A tool-approval gate carries the literal
// gated call in its resume metadata; a question carries the prompt and its
// choices. Every other kind (a machine wait: sleep, watch_files, ...) is not
// a request for a person and earns no card here.
function gatesFromPendingItems(items: SessionPendingYieldItem[]): GateInfo[] {
  const gates: GateInfo[] = [];
  for (const item of items) {
    if (item.kind === "approval") {
      const original = item.resume_metadata?.original_call;
      gates.push({
        kind: "approval",
        tool_call_id: item.tool_call_id ?? "",
        gate_id: item.gate_id ?? null,
        event_key: item.event_key ?? null,
        tool_name: original?.name ?? item.prompt ?? "tool call",
        arguments: original?.arguments,
      });
    } else if (item.kind === "ask_user") {
      gates.push({
        kind: "ask",
        tool_call_id: item.tool_call_id ?? "",
        gate_id: item.gate_id ?? null,
        event_key: item.event_key ?? null,
        prompt: item.prompt ?? "",
        choices: item.resume_metadata?.choices ?? null,
        multiple: item.resume_metadata?.multiple ?? false,
        allow_other: item.resume_metadata?.allow_other ?? true,
      });
    }
  }
  return gates;
}

// Everything one session waits on a person for.
export async function readGates(
  wid: string,
  sid: string,
  signal: AbortSignal,
): Promise<GateInfo[]> {
  const resp = await apiGet<SessionPendingYieldsResp>(
    `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/yields/pending`,
    { signal },
  );
  return gatesFromPendingItems(resp.items ?? []);
}
