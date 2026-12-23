import { QueryClient } from "@tanstack/react-query";
import { ApiError, MACHINE_OFFLINE } from "@/api/client";

// SSE keeps data fresh, so nothing refetches on window focus; a 4xx is a
// refusal, not a transient failure, so it does not retry. Neither does an
// offline machine: asking again at once cannot bring it back.
export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 30_000,
      gcTime: 5 * 60_000,
      refetchOnWindowFocus: false,
      retry: (failureCount, error) => {
        if (
          error instanceof ApiError &&
          ((error.status >= 400 && error.status < 500) ||
            error.type === MACHINE_OFFLINE)
        ) {
          return false;
        }
        return failureCount < 2;
      },
    },
  },
});

// Canonical query-key factory. Every invalidation in event-stream.ts goes
// through these, so keys never drift between producer and consumer.
export const queryKeys = {
  authStatus: ["auth", "status"] as const,
  capabilities: ["capabilities"] as const,
  workspaces: ["workspaces"] as const,
  workspaceAccess: (wid: string) => ["workspaces", wid, "access"] as const,
  sessions: (wid: string) => ["workspaces", wid, "sessions"] as const,
  allSessions: ["sessions"] as const,
  session: (sid: string) => ["session", sid] as const,
  sessionMessages: (sid: string) => ["session", sid, "messages"] as const,
  sessionGates: (wid: string, sid: string) =>
    ["workspaces", wid, "sessions", sid, "gates"] as const,
  sessionWaits: (sid: string) => ["session", sid, "waits"] as const,
  pendingYields: ["pending-yields"] as const,
  filesTree: (wid: string, path: string) => ["files", wid, path] as const,
  agents: ["agents"] as const,
  graphs: ["graphs"] as const,
  toolsets: ["toolsets"] as const,
  tools: ["tools"] as const,
  providers: ["providers"] as const,
  profiles: ["profiles"] as const,
  templates: ["templates"] as const,
  collections: ["collections"] as const,
  triggers: ["triggers"] as const,
  channels: ["channels"] as const,
  approvals: ["approvals"] as const,
  secrets: ["secrets"] as const,
  workers: ["workers"] as const,
  health: ["health"] as const,
  users: ["users"] as const,
  apiTokens: ["api-tokens"] as const,
  sso: ["sso"] as const,
  mcp: ["mcp"] as const,
  events: ["events"] as const,
};
