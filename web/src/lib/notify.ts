import { readRefusal } from "@/api/client";
import { useToastStore } from "@/components/ui";

// Push an error toast for a failed write, carrying the server's requestId
// so the operator can quote it. Every write failure in the console routes
// through here so severity is always "error" (never the legacy info tone).
export function notifyError(err: unknown, fallback: string): void {
  const refusal = readRefusal(err, fallback);
  useToastStore.getState().push({
    tone: "error",
    message: refusal.message,
    requestId: refusal.requestId,
  });
}

// Push a success toast for a completed write.
export function notifySuccess(message: string): void {
  useToastStore.getState().push({ tone: "success", message });
}
