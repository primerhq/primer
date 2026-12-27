// The agent / model popover in the message box: an explicit Cancel button, a Close
// X, Escape dismiss and outside-click dismiss. It never mutates the session
// until Apply is pressed. The label names ids only: model names stay with admins.
import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, Sparkles, Workflow, X } from "lucide-react";
import { Button, Popover, useToastStore } from "@/components/ui";
import { apiGet, apiPost, readRefusal } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { useAuth } from "@/features/auth/useAuth";
import type { CatalogRow } from "@/api/types";
import type { SessionRow } from "./SessionHeader";

export function AgentModelPicker({
  session,
  wid,
  sid,
}: {
  session: SessionRow;
  wid: string;
  sid: string;
}) {
  const pushToast = useToastStore((s) => s.push);
  const queryClient = useQueryClient();
  const { isAdmin, auth } = useAuth();
  const [bindingOpen, setBindingOpen] = useState(false);
  const isAdminUser = isAdmin || auth?.role === "admin";

  const agentsQuery = useQuery({
    queryKey: queryKeys.agents,
    queryFn: ({ signal }) =>
      apiGet<{ items: CatalogRow[] }>("/agents", { signal }),
    enabled: bindingOpen && isAdminUser,
  });
  const profilesQuery = useQuery({
    queryKey: queryKeys.profiles,
    queryFn: ({ signal }) =>
      apiGet<{ items: CatalogRow[] }>("/model_profiles/choices", { signal }),
    enabled: bindingOpen,
  });

  const binding = session.binding;
  const isGraph = binding != null && binding.kind === "graph";
  const currentAgentId =
    binding != null && binding.kind === "agent" ? binding.agent_id : null;
  const label =
    binding != null && binding.kind === "graph"
      ? binding.graph_id
      : [currentAgentId, session.model_profile_id].filter(Boolean).join(" / ");
  const [pendingAgent, setPendingAgent] = useState<string | null>(null);
  const [pendingProfile, setPendingProfile] = useState<string | null>(null);

  // Reset the pending selection whenever the popover closes.
  useEffect(() => {
    if (!bindingOpen) {
      setPendingAgent(null);
      setPendingProfile(null);
    }
  }, [bindingOpen]);

  const applyBinding = async (): Promise<void> => {
    if (binding == null) return;
    const body: Record<string, unknown> =
      binding.kind === "agent"
        ? {
            kind: "agent",
            agent_id: pendingAgent ?? currentAgentId,
            profile_id: pendingProfile ?? undefined,
          }
        : { kind: "graph", graph_id: binding.graph_id };
    try {
      await apiPost(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/binding`,
        body,
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.session(sid) });
      setBindingOpen(false);
      pushToast({ tone: "success", message: "Binding updated" });
    } catch (err) {
      pushToast({
        tone: "error",
        message: readRefusal(err, "Could not switch").message,
      });
    }
  };

  const Icon = isGraph ? Workflow : Sparkles;

  return (
    <Popover
      open={bindingOpen}
      onOpenChange={setBindingOpen}
      align="start"
      trigger={
        <button
          type="button"
          className="inline-flex max-w-full items-center gap-1.5 rounded-full border border-border-subtle px-3 py-1 text-[13px] text-text-secondary hover:bg-bg-hover hover:text-text max-sm:min-h-[44px]"
          data-testid="binding-trigger"
        >
          <Icon aria-hidden="true" size={13} className="shrink-0" />
          <span className="sr-only">Change agent or model: </span>
          <span className="truncate">{label}</span>
          <ChevronDown aria-hidden="true" size={13} className="shrink-0" />
        </button>
      }
    >
      <div
        className="w-[280px] max-w-[calc(100vw-16px)]"
        data-testid="binding-popover"
      >
        <div className="flex items-center justify-between">
          <p className="text-[13px] font-medium text-text">Agent and model</p>
          <button
            type="button"
            aria-label="Close"
            onClick={() => setBindingOpen(false)}
            className="rounded p-1 text-text-muted hover:bg-bg-hover hover:text-text"
          >
            <X aria-hidden="true" size={14} />
          </button>
        </div>
        {isGraph ? (
          <p className="mt-2 text-[13px] text-text-secondary">
            This session runs a graph. Switch it to an agent from the agent
            list.
          </p>
        ) : null}
        {isAdminUser ? (
          <label className="mt-2 block text-[13px] text-text-secondary">
            Agent
            <select
              aria-label="Agent"
              value={pendingAgent ?? currentAgentId ?? ""}
              onChange={(e) => setPendingAgent(e.target.value || null)}
              className="mt-1 w-full rounded border border-border-control bg-bg-2 px-2 py-1.5 text-[13px] text-text"
            >
              {(agentsQuery.data?.items ?? []).map((a) => (
                <option
                  key={a.id ?? ""}
                  value={a.id ?? ""}
                  title={a.description?.trim() || undefined}
                >
                  {a.name?.trim() || a.id || ""}
                </option>
              ))}
            </select>
          </label>
        ) : null}
        <label className="mt-2 block text-[13px] text-text-secondary">
          Model profile
          <select
            aria-label="Model profile"
            value={pendingProfile ?? ""}
            onChange={(e) => setPendingProfile(e.target.value || null)}
            className="mt-1 w-full rounded border border-border-control bg-bg-2 px-2 py-1.5 text-[13px] text-text"
          >
            <option value="">Session default</option>
            {(profilesQuery.data?.items ?? []).map((p) => (
              <option
                key={p.id ?? ""}
                value={p.id ?? ""}
                title={p.description?.trim() || undefined}
              >
                {p.name?.trim() || p.id || ""}
              </option>
            ))}
          </select>
        </label>
        <div className="mt-3 flex justify-end gap-2">
          <Button
            variant="ghost"
            size="sm"
            onClick={() => setBindingOpen(false)}
            data-testid="binding-cancel"
          >
            Cancel
          </Button>
          <Button
            variant="primary"
            size="sm"
            onClick={() => void applyBinding()}
            data-testid="binding-apply"
          >
            Apply
          </Button>
        </div>
      </div>
    </Popover>
  );
}
