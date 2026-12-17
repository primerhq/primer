import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { useNavigate } from "react-router-dom";
import { apiGet, apiPost, readRefusal } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import {
  Button,
  Checkbox,
  Dialog,
  FormField,
  Input,
  Select,
  Textarea,
} from "@/components/ui";
import { useDialogStore } from "@/lib/ui-stores";
import { usePreferences } from "@/stores/preferences";
import { useWorkspaces } from "./use-workspaces";
import type { CatalogRow, PageResp, WorkspaceSession } from "@/api/types";

const schema = z.object({
  workspaceId: z.string(),
  binding: z.string(),
  title: z.string(),
  message: z.string(),
  startPaused: z.boolean(),
  root: z.string().optional(),
});

// The New Session dialog. Submits to POST /v1/workspaces/{wid}/sessions
// and lands the user straight in the new session. "Start paused" is the
// plain-language label for auto_start=false (never "parked").
export function CreateSessionDialog() {
  const open = useDialogStore((s) => s.sessionDialogOpen);
  const setOpen = useDialogStore((s) => s.setSessionDialogOpen);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { data: workspacePage } = useWorkspaces();
  const activeWorkspaceId = usePreferences((s) => s.activeWorkspaceId);

  const agents = useQuery({
    queryKey: queryKeys.agents,
    queryFn: ({ signal }) =>
      apiGet<PageResp<CatalogRow>>("/agents?limit=100", { signal }),
    staleTime: 60_000,
    enabled: open,
  });
  const graphs = useQuery({
    queryKey: queryKeys.graphs,
    queryFn: ({ signal }) =>
      apiGet<PageResp<CatalogRow>>("/graphs?limit=100", { signal }),
    staleTime: 60_000,
    enabled: open,
  });

  const workspaces = workspacePage?.items ?? [];
  const form = useForm<z.infer<typeof schema>>({
    resolver: zodResolver(schema),
    defaultValues: {
      workspaceId: "",
      binding: "",
      title: "",
      message: "",
      startPaused: false,
    },
  });

  const submit = form.handleSubmit(async (values) => {
    const workspaceId = values.workspaceId || activeWorkspaceId || "";
    if (!workspaceId) {
      form.setError("workspaceId", { message: "Choose a workspace" });
      return;
    }
    const binding = values.binding.startsWith("agent:")
      ? {
          kind: "agent" as const,
          agent_id: values.binding.slice("agent:".length),
        }
      : values.binding.startsWith("graph:")
        ? {
            kind: "graph" as const,
            graph_id: values.binding.slice("graph:".length),
          }
        : undefined;
    try {
      const created = await apiPost<WorkspaceSession>(
        `/workspaces/${encodeURIComponent(workspaceId)}/sessions`,
        {
          binding: binding ?? null,
          name: values.title.trim() || null,
          initial_instructions: values.message.trim() || null,
          auto_start: !values.startPaused,
          report_back: false,
        },
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.allSessions });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.sessions(workspaceId),
      });
      setOpen(false);
      form.reset();
      navigate(
        created.id
          ? `/studio/w/${encodeURIComponent(workspaceId)}/s/${encodeURIComponent(created.id)}`
          : `/studio/w/${encodeURIComponent(workspaceId)}`,
      );
    } catch (err) {
      form.setError("root", { message: readRefusal(err).message });
    }
  });

  const bindingOptions = [
    { value: "", label: "System default agent" },
    ...(agents.data?.items ?? []).map((a) => ({
      value: `agent:${a.id ?? ""}`,
      label: a.description || a.id || "agent",
    })),
    ...(graphs.data?.items ?? []).map((g) => ({
      value: `graph:${g.id ?? ""}`,
      label: g.description || g.id || "graph",
    })),
  ];

  return (
    <Dialog
      open={open}
      onOpenChange={setOpen}
      title="New session"
      description="Start a workstream in one of your workspaces."
    >
      <form onSubmit={submit} className="flex flex-col gap-4" noValidate>
        <FormField
          label="Workspace"
          required
          error={form.formState.errors.workspaceId?.message}
        >
          <Select
            value={form.watch("workspaceId") || activeWorkspaceId || undefined}
            onValueChange={(v) =>
              form.setValue("workspaceId", v, { shouldValidate: true })
            }
            options={workspaces.map((w) => ({
              value: w.id ?? "",
              label: w.name ?? w.id ?? "",
            }))}
            placeholder="Choose a workspace"
          />
        </FormField>
        <FormField
          label="Runs as"
          help="Leave the default to let the server pick."
        >
          <Select
            value={form.watch("binding")}
            onValueChange={(v) => form.setValue("binding", v)}
            options={bindingOptions}
          />
        </FormField>
        <FormField label="Title" help="Optional.">
          <Input
            {...form.register("title")}
            placeholder="Naming this session"
          />
        </FormField>
        <FormField label="Initial message" help="Optional first instruction.">
          <Textarea {...form.register("message")} rows={3} />
        </FormField>
        <div className="flex items-center gap-2">
          <Checkbox
            id="start-paused"
            checked={form.watch("startPaused")}
            onCheckedChange={(v) => form.setValue("startPaused", v === true)}
          />
          <label htmlFor="start-paused" className="text-[13px] text-text">
            Start paused
          </label>
        </div>
        {form.formState.errors.root?.message ? (
          <p role="alert" className="text-[13px] text-danger">
            {form.formState.errors.root?.message}
          </p>
        ) : null}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="ghost" onClick={() => setOpen(false)}>
            Cancel
          </Button>
          <Button
            type="submit"
            variant="primary"
            busy={form.formState.isSubmitting}
          >
            Create session
          </Button>
        </div>
      </form>
    </Dialog>
  );
}
