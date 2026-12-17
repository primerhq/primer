import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
import {
  Badge,
  Button,
  FormField,
  Input,
  Select,
  Sheet,
  Skeleton,
  Switch,
  Tabs,
  TabsList,
  Tab,
  TabPanel,
  Textarea,
} from "@/components/ui";
import { EntityListPage, useBulkDelete, useEntityPage } from "../shared";
import { notifySuccess } from "@/lib/notify";

interface PolicyRow {
  id?: string | null;
  toolset_id?: string;
  tool_name?: string;
  enabled?: boolean;
  approval?: {
    type?: string;
    policy?: string;
    provider_id?: string;
    model?: string;
    prompt?: string;
  };
  timeout_seconds?: number | null;
}

interface RecordRow {
  id?: string | null;
  tool_name?: string;
  decision?: string;
  decided_at?: string;
  session_id?: string | null;
  workspace_id?: string | null;
  toolset_id?: string | null;
  reason?: string | null;
  decided_by?: string | null;
}

const DECISION_TONE: Record<string, "success" | "danger" | "warn" | "neutral"> =
  {
    approved: "success",
    rejected: "danger",
    timeout: "warn",
    cancelled: "neutral",
  };

// ---- policy editor -------------------------------------------------------

function PolicyForm({
  open,
  onClose,
  editing,
}: {
  open: boolean;
  onClose: () => void;
  editing: PolicyRow | null;
}) {
  const queryClient = useQueryClient();
  const [toolsetId, setToolsetId] = useState("");
  const [toolName, setToolName] = useState("");
  const [enabled, setEnabled] = useState(true);
  const [approvalType, setApprovalType] = useState("required");
  const [rego, setRego] = useState("");
  const [providerId, setProviderId] = useState("");
  const [model, setModel] = useState("");
  const [prompt, setPrompt] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [seededId, setSeededId] = useState<string | null>(null);
  const currentId = editing?.id ?? null;
  if (open && currentId !== seededId) {
    setSeededId(currentId);
    setToolsetId(editing?.toolset_id ?? "");
    setToolName(editing?.tool_name ?? "");
    setEnabled(editing?.enabled ?? true);
    setApprovalType(editing?.approval?.type ?? "required");
    setRego(editing?.approval?.policy ?? "");
    setProviderId(editing?.approval?.provider_id ?? "");
    setModel(editing?.approval?.model ?? "");
    setPrompt(editing?.approval?.prompt ?? "");
    setError(null);
  }
  if (!open && seededId !== null) setSeededId(null);

  const buildApproval = () => {
    if (approvalType === "policy") return { type: "policy", policy: rego };
    if (approvalType === "llm")
      return { type: "llm", provider_id: providerId, model, prompt };
    return { type: "required" };
  };

  const submit = async () => {
    setError(null);
    setBusy(true);
    const body = {
      toolset_id: toolsetId.trim(),
      tool_name: toolName.trim(),
      enabled,
      approval: buildApproval(),
    };
    try {
      if (editing?.id) {
        await apiPut(
          `/tool_approval_policies/${encodeURIComponent(editing.id)}`,
          body,
        );
      } else {
        await apiPost("/tool_approval_policies", body);
      }
      await queryClient.invalidateQueries({
        queryKey: ["platform", "/tool_approval_policies"],
      });
      notifySuccess(editing?.id ? "Policy saved" : "Policy created");
      onClose();
    } catch (err) {
      setError(readRefusal(err, "Could not save the policy").message);
    } finally {
      setBusy(false);
    }
  };

  const canSubmit =
    toolsetId.trim().length > 0 &&
    toolName.trim().length > 0 &&
    (approvalType !== "policy" || rego.trim().length > 0) &&
    (approvalType !== "llm" || (providerId && model && prompt));

  return (
    <Sheet
      open={open}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      title={editing?.id ? "Edit approval policy" : "New approval policy"}
      width={480}
    >
      <div className="flex flex-col gap-4">
        <FormField
          label="Toolset"
          required
          help="The toolset whose tool this policy gates."
        >
          <Input
            value={toolsetId}
            onChange={(e) => setToolsetId(e.target.value)}
            placeholder="workspaces"
          />
        </FormField>
        <FormField
          label="Tool name"
          required
          help="The bare tool name within that toolset."
        >
          <Input
            value={toolName}
            onChange={(e) => setToolName(e.target.value)}
          />
        </FormField>
        <FormField label="Approval" required>
          <Select
            aria-label="Approval type"
            value={approvalType}
            onValueChange={setApprovalType}
            options={[
              { value: "required", label: "Required (always ask)" },
              { value: "policy", label: "Policy (Rego)" },
              { value: "llm", label: "LLM judge" },
            ]}
          />
        </FormField>
        {approvalType === "policy" ? (
          <FormField label="Rego policy" required>
            <Textarea
              rows={6}
              value={rego}
              onChange={(e) => setRego(e.target.value)}
            />
          </FormField>
        ) : null}
        {approvalType === "llm" ? (
          <>
            <FormField label="Provider id" required>
              <Input
                value={providerId}
                onChange={(e) => setProviderId(e.target.value)}
              />
            </FormField>
            <FormField label="Model" required>
              <Input value={model} onChange={(e) => setModel(e.target.value)} />
            </FormField>
            <FormField label="Judge prompt" required>
              <Textarea
                rows={4}
                value={prompt}
                onChange={(e) => setPrompt(e.target.value)}
              />
            </FormField>
          </>
        ) : null}
        <div className="flex items-center justify-between gap-3">
          <p className="text-[13px] font-medium text-text">Enabled</p>
          <Switch
            aria-label="Enabled"
            checked={enabled}
            onCheckedChange={setEnabled}
          />
        </div>
        {error ? (
          <p role="alert" className="text-[13px] text-danger">
            {error}
          </p>
        ) : null}
        <div className="flex justify-end gap-2">
          <Button
            variant="ghost"
            onClick={onClose}
            aria-disabled={busy ? true : undefined}
          >
            Cancel
          </Button>
          <Button
            variant="primary"
            busy={busy}
            disabled={!canSubmit}
            onClick={submit}
          >
            {editing?.id ? "Save changes" : "Create policy"}
          </Button>
        </div>
      </div>
    </Sheet>
  );
}

// ---- policies tab --------------------------------------------------------

function PoliciesTab() {
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const page = useEntityPage<PolicyRow>({
    path: "/tool_approval_policies",
    search,
    offset,
  });
  const bulkDelete = useBulkDelete("/tool_approval_policies");
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<PolicyRow | null>(null);

  return (
    <>
      <EntityListPage<PolicyRow>
        title="Approval policies"
        noun="policies"
        singular="policy"
        total={page.data?.total ?? null}
        items={page.data?.items ?? []}
        getId={(row) => String(row.id ?? "")}
        loading={page.isLoading}
        error={page.error}
        onRetry={() => page.refetch()}
        onSearch={(q) => {
          setSearch(q);
          setOffset(0);
        }}
        onNew={() => {
          setEditing(null);
          setFormOpen(true);
        }}
        newLabel="New policy"
        renderRow={(row) => (
          <div className="flex w-full flex-col gap-0.5">
            <span className="flex items-center gap-2">
              <span className="text-[14px] font-medium text-text">
                {row.toolset_id} - {row.tool_name}
              </span>
              {row.enabled ? (
                <Badge tone="success">enabled</Badge>
              ) : (
                <Badge tone="neutral">disabled</Badge>
              )}
              <Badge tone="neutral">{row.approval?.type ?? "required"}</Badge>
            </span>
          </div>
        )}
        rowActions={(row) => (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              setEditing(row);
              setFormOpen(true);
            }}
          >
            Edit
          </Button>
        )}
        onDeleteSelected={bulkDelete}
        offset={offset}
        limit={50}
        onPageChange={setOffset}
        emptyHeading="No approval policies yet"
        emptyGuidance="A policy decides whether a tool call needs a human approval."
      />
      <PolicyForm
        open={formOpen}
        editing={editing}
        onClose={() => {
          setFormOpen(false);
          setEditing(null);
        }}
      />
    </>
  );
}

// ---- decisions audit tab -------------------------------------------------

function AuditTab() {
  const [status, setStatus] = useState("all");
  const [offset, setOffset] = useState(0);
  const length = 50;
  const records = useQuery({
    queryKey: ["platform", "/tool_approval/records", status, offset],
    queryFn: ({ signal }) =>
      apiGet<{ items: RecordRow[]; total?: number | null }>(
        `/tool_approval/records?status=${status}&offset=${offset}&length=${length}`,
        { signal },
      ),
  });
  const items = records.data?.items ?? [];
  const total = records.data?.total ?? null;
  const canPrev = offset > 0;
  const canNext =
    total != null ? offset + length < total : items.length === length;

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <div className="flex items-center gap-2">
        <label
          className="text-[13px] font-medium text-text"
          htmlFor="audit-status"
        >
          Decision
        </label>
        <Select
          aria-label="Decision filter"
          value={status}
          onValueChange={(v) => {
            setStatus(v);
            setOffset(0);
          }}
          options={[
            { value: "all", label: "All" },
            { value: "approved", label: "Approved" },
            { value: "rejected", label: "Rejected" },
            { value: "timeout", label: "Timed out" },
            { value: "cancelled", label: "Cancelled" },
          ]}
        />
      </div>
      {records.isLoading ? (
        <div className="flex flex-col gap-2">
          {Array.from({ length: 5 }).map((_, i) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: fixed skeleton rows
            <Skeleton key={`sk-${i}`} className="h-12 w-full" />
          ))}
        </div>
      ) : items.length === 0 ? (
        <p className="text-[13px] text-text-muted">
          No approval decisions recorded yet.
        </p>
      ) : (
        <ul aria-label="Approval decisions" className="flex flex-col gap-1">
          {items.map((row) => (
            <li
              key={String(row.id ?? "")}
              className="flex items-center gap-3 rounded-md border border-border-subtle bg-bg-1 px-3 py-2.5"
            >
              <div className="min-w-0 flex-1">
                <span className="flex items-center gap-2">
                  <span className="text-[14px] text-text">{row.tool_name}</span>
                  <Badge tone={DECISION_TONE[row.decision ?? ""] ?? "neutral"}>
                    {row.decision}
                  </Badge>
                </span>
                <span className="tabular-nums text-[13px] text-text-muted">
                  {row.decided_at}
                  {row.session_id ? (
                    <>
                      {" - "}
                      <Link
                        to={`/studio/w/${encodeURIComponent(String(row.workspace_id ?? ""))}/s/${encodeURIComponent(String(row.session_id))}`}
                        className="text-accent hover:underline"
                      >
                        open session
                      </Link>
                    </>
                  ) : null}
                </span>
              </div>
            </li>
          ))}
        </ul>
      )}
      <nav
        aria-label="Decisions pagination"
        className="mt-auto flex items-center justify-between gap-3 pt-2"
      >
        <p className="text-[13px] text-text-muted">
          Page starting at <span className="tabular-nums">{offset}</span>
        </p>
        <div className="flex gap-2">
          <Button
            variant="secondary"
            size="sm"
            disabled={!canPrev}
            onClick={() => setOffset(Math.max(0, offset - length))}
          >
            Previous
          </Button>
          <Button
            variant="secondary"
            size="sm"
            disabled={!canNext}
            onClick={() => setOffset(offset + length)}
          >
            Next
          </Button>
        </div>
      </nav>
    </div>
  );
}

export function ApprovalsPage() {
  const [tab, setTab] = useState("policies");
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-4">
      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <Tab value="policies">Policies</Tab>
          <Tab value="audit">Decisions Audit</Tab>
        </TabsList>
        <TabPanel value="policies">
          <PoliciesTab />
        </TabPanel>
        <TabPanel value="audit">
          <AuditTab />
        </TabPanel>
      </Tabs>
    </div>
  );
}
