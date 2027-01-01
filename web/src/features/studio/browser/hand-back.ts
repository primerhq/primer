import { apiPost } from "@/api/client";
import type { AskGateInfo } from "../session/GateCard";
import type { SessionRow } from "../session/SessionHeader";

// What "Hand back" says when the person adds no words of their own.
export const DONE =
  "I am done with the browser. Look at the page again before you go on.";

// Giving the page back to the agent. An answer does not lift a pause, so with
// an open question the pause goes first and then the words are the answer; a
// question with choices is answered on its card. Without one it is a message,
// which starts the paused agent by itself.
export async function handBack(
  session: SessionRow,
  question: AskGateInfo | null,
  words: string,
): Promise<void> {
  const text = words.trim() || DONE;
  const wid = session.workspace_id ?? "";
  const sid = session.id ?? "";
  if (question != null) {
    if (session.pause_requested || session.status === "paused") {
      await apiPost(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/resume`,
        {},
      );
    }
    if (question.choices?.length) return;
    await apiPost(`/sessions/${encodeURIComponent(sid)}/ask_user/respond`, {
      tool_call_id: question.tool_call_id,
      response: text,
      gate_id: question.gate_id ?? undefined,
    });
    return;
  }
  await apiPost(
    `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/steer`,
    { instruction: text },
  );
}
