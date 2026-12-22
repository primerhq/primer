import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { useNavigate } from "react-router-dom";
import { apiGet, apiPost, readRefusal } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import {
  Button,
  Dialog,
  FormField,
  Input,
  Select,
  Skeleton,
} from "@/components/ui";
import { useDialogStore } from "@/lib/ui-stores";
import type { PageResp, Workspace, WorkspaceTemplate } from "@/api/types";

const schema = z.object({
  name: z.string(),
  templateId: z.string().min(1, "Choose a template"),
  root: z.string().optional(),
});

// The New Workspace dialog. The create body takes a template (it decides
// the provider and backend); the template's provider is shown as read-only
// info, not as a second selector the server would ignore.
export function CreateWorkspaceDialog() {
  const open = useDialogStore((s) => s.workspaceDialogOpen);
  const setOpen = useDialogStore((s) => s.setWorkspaceDialogOpen);
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const templates = useQuery({
    queryKey: queryKeys.templates,
    queryFn: ({ signal }) =>
      apiGet<PageResp<WorkspaceTemplate & { name?: string | null }>>(
        "/workspace_templates?limit=50",
        {
          signal,
        },
      ),
    staleTime: 60_000,
    enabled: open,
  });

  const form = useForm<z.infer<typeof schema>>({
    resolver: zodResolver(schema),
    defaultValues: { name: "", templateId: "", root: undefined },
  });

  const submit = form.handleSubmit(async (values) => {
    try {
      const created = await apiPost<Workspace>("/workspaces", {
        name: values.name.trim() || null,
        template_id: values.templateId,
      });
      void queryClient.invalidateQueries({ queryKey: queryKeys.workspaces });
      setOpen(false);
      form.reset();
      if (created.id) {
        navigate(`/studio/w/${encodeURIComponent(created.id)}`);
      }
    } catch (err) {
      form.setError("root", { message: readRefusal(err).message });
    }
  });

  const selectedTemplate = (templates.data?.items ?? []).find(
    (t) => t.id === form.watch("templateId"),
  );

  return (
    <Dialog
      open={open}
      onOpenChange={setOpen}
      title="New workspace"
      description="Workspaces hold the files and sessions one body of work lives in."
    >
      <form onSubmit={submit} className="flex flex-col gap-4" noValidate>
        <FormField
          label="Name"
          help="Optional. The workspace also keeps a stable ID."
        >
          <Input {...form.register("name")} placeholder="My project" />
        </FormField>
        <FormField
          label="Template"
          required
          error={form.formState.errors.templateId?.message}
        >
          {templates.isLoading ? (
            <Skeleton className="h-9 w-full" />
          ) : (
            <Select
              value={form.watch("templateId") || undefined}
              onValueChange={(v) =>
                form.setValue("templateId", v, { shouldValidate: true })
              }
              options={(templates.data?.items ?? []).map((t) => ({
                value: t.id ?? "",
                label: t.name?.trim() || t.id || "template",
                description: t.description?.trim() || undefined,
              }))}
              placeholder="Choose a template"
            />
          )}
        </FormField>
        {selectedTemplate?.provider_id ? (
          <p className="text-[12px] text-text-muted">
            Provider: {selectedTemplate.provider_id}
          </p>
        ) : null}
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
            Create workspace
          </Button>
        </div>
      </form>
    </Dialog>
  );
}
