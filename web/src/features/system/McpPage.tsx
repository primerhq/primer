import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiGet, apiPut } from "@/api/client";
import {
  Badge,
  Button,
  FormField,
  Select,
  Skeleton,
  Switch,
} from "@/components/ui";
import { Copy } from "lucide-react";
import { notifyError, notifySuccess } from "@/lib/notify";
import { formatFullDate, formatRelativeDate } from "@/lib/format-date";

interface ExposureRow {
  id?: string;
  enabled?: boolean;
  mode?: string;
  allowed_tools?: string[];
  updated_at?: string | null;
  updated_by?: string | null;
}

interface AvailableTool {
  scoped_id?: string;
  toolset_id?: string;
  description?: string;
  exposable?: boolean;
  reason?: string | null;
  currently_allowed?: boolean;
}

export function McpPage() {
  const queryClient = useQueryClient();
  const endpointUrl = `${window.location.origin}/v1/mcp`;
  const snippet = JSON.stringify(
    { mcpServers: { primer: { url: endpointUrl } } },
    null,
    2,
  );

  const exposure = useQuery({
    queryKey: ["system", "mcp-exposure"],
    queryFn: ({ signal }) => apiGet<ExposureRow>("/mcp_exposure", { signal }),
  });
  const available = useQuery({
    queryKey: ["system", "mcp-available"],
    queryFn: ({ signal }) =>
      apiGet<{ items: AvailableTool[] }>("/mcp_exposure/available", { signal }),
  });

  const [enabled, setEnabled] = useState(false);
  const [mode, setMode] = useState("allowlist");
  const [allowed, setAllowed] = useState<string[]>([]);
  const [seeded, setSeeded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);

  if (exposure.data && !seeded) {
    setSeeded(true);
    setEnabled(Boolean(exposure.data.enabled));
    setMode(exposure.data.mode ?? "allowlist");
    setAllowed(exposure.data.allowed_tools ?? []);
  }

  const dirty =
    exposure.data != null &&
    (enabled !== Boolean(exposure.data.enabled) ||
      mode !== (exposure.data.mode ?? "allowlist") ||
      JSON.stringify([...allowed].sort()) !==
        JSON.stringify([...(exposure.data.allowed_tools ?? [])].sort()));

  const save = async () => {
    setBusy(true);
    try {
      await apiPut("/mcp_exposure", {
        enabled,
        mode,
        allowed_tools: allowed,
      });
      notifySuccess("MCP exposure saved");
      await queryClient.invalidateQueries({
        queryKey: ["system", "mcp-exposure"],
      });
      setSeeded(false);
    } catch (err) {
      notifyError(err, "Could not save MCP exposure");
    } finally {
      setBusy(false);
    }
  };

  const tools = available.data?.items ?? [];
  const exposable = tools.filter((t) => t.exposable);

  const copySnippet = async () => {
    await navigator.clipboard.writeText(snippet);
    setCopied(true);
  };

  return (
    <div className="flex max-w-[70ch] flex-col gap-5">
      <div>
        <h1 className="text-[18px] font-semibold text-text">MCP server</h1>
        <p className="mt-1 text-[14px] text-text-secondary">
          The Model Context Protocol endpoint and the tools it may expose.
        </p>
      </div>

      <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
        <h2 className="text-[15px] font-semibold text-text">Endpoint</h2>
        <div className="mt-2 flex items-center gap-2">
          <code className="min-w-0 flex-1 truncate rounded-md border border-border-subtle bg-bg-1 p-2 text-[13px] text-text">
            {endpointUrl}
          </code>
          <Button
            variant="secondary"
            size="sm"
            onClick={() => void navigator.clipboard.writeText(endpointUrl)}
          >
            <Copy aria-hidden="true" size={14} />
            Copy URL
          </Button>
        </div>
        <p className="mt-3 text-[13px] font-medium text-text">Client config</p>
        <pre className="mt-1 overflow-x-auto rounded-md border border-border-subtle bg-bg-1 p-2 text-[12px] text-text">
          {snippet}
        </pre>
        <div className="mt-2">
          <Button variant="ghost" size="sm" onClick={copySnippet}>
            <Copy aria-hidden="true" size={14} />
            {copied ? "Copied" : "Copy config"}
          </Button>
        </div>
      </section>

      <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
        <h2 className="text-[15px] font-semibold text-text">Exposure</h2>
        {exposure.isLoading ? (
          <Skeleton className="mt-3 h-24 w-full" />
        ) : (
          <div className="mt-3 flex flex-col gap-4">
            <div className="flex items-center justify-between gap-3">
              <p className="text-[13px] font-medium text-text">Enabled</p>
              <Switch
                aria-label="MCP enabled"
                checked={enabled}
                onCheckedChange={setEnabled}
              />
            </div>
            <FormField label="Mode">
              <Select
                aria-label="Exposure mode"
                value={mode}
                onValueChange={setMode}
                options={[
                  { value: "allowlist", label: "Allowlist (pick tools)" },
                  { value: "rbac", label: "RBAC (role-based)" },
                ]}
              />
            </FormField>
            {mode === "allowlist" ? (
              <div className="flex flex-col gap-1">
                <p className="text-[13px] font-medium text-text">
                  Exposable tools ({exposable.length})
                </p>
                {exposable.length === 0 ? (
                  <p className="text-[13px] text-text-muted">
                    No exposable tools found.
                  </p>
                ) : (
                  exposable.map((tool) => (
                    <label
                      key={String(tool.scoped_id ?? "")}
                      className="flex items-center gap-2 text-[13px] text-text"
                    >
                      <input
                        type="checkbox"
                        aria-label={String(tool.scoped_id ?? "")}
                        checked={allowed.includes(String(tool.scoped_id ?? ""))}
                        onChange={(e) =>
                          setAllowed((prev) =>
                            e.target.checked
                              ? [...prev, String(tool.scoped_id ?? "")]
                              : prev.filter((id) => id !== tool.scoped_id),
                          )
                        }
                      />
                      <span className="font-mono text-[12px]">
                        {tool.scoped_id}
                      </span>
                      {tool.description ? (
                        <span className="text-text-muted">
                          {tool.description}
                        </span>
                      ) : null}
                    </label>
                  ))
                )}
              </div>
            ) : null}
            <div className="flex items-center gap-2">
              {dirty ? <Badge tone="warn">Unsaved changes</Badge> : null}
              <Button
                variant="primary"
                size="sm"
                busy={busy}
                disabled={!dirty}
                onClick={save}
              >
                Save
              </Button>
            </div>
            {exposure.data?.updated_at ? (
              <p
                className="text-[12px] text-text-muted"
                title={formatFullDate(exposure.data.updated_at)}
              >
                Last updated {formatRelativeDate(exposure.data.updated_at)}
              </p>
            ) : null}
          </div>
        )}
      </section>
    </div>
  );
}
