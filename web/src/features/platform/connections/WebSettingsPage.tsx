import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, Globe, Search, ShieldCheck } from "lucide-react";
import { apiGet, apiPut, readRefusal } from "@/api/client";
import {
  Badge,
  Button,
  FormField,
  Select,
  Skeleton,
  Textarea,
} from "@/components/ui";
import { notifyError, notifySuccess } from "@/lib/notify";

interface ProviderOption {
  id: string;
  provider_type?: string;
}

interface ActiveConfig {
  id?: string | null;
  config?: Record<string, unknown>;
}

interface ProviderListOption {
  value: string;
  label: string;
}

// The shared footer: a dirty indicator plus explicit Save / Revert. Nothing
// is written until Save is pressed, so there is no auto-save to undo.
function SaveRevertBar({
  dirty,
  busy,
  onSave,
  onRevert,
}: {
  dirty: boolean;
  busy: boolean;
  onSave: () => void;
  onRevert: () => void;
}) {
  return (
    <div className="mt-5">
      <div className="mt-auto flex items-center gap-2 border-t border-border-subtle pt-4">
        {dirty ? <Badge tone="warn">Unsaved changes</Badge> : null}
        <div className="ml-auto flex gap-2">
          <Button
            variant="ghost"
            size="sm"
            disabled={!dirty}
            onClick={onRevert}
          >
            Revert
          </Button>
          <Button
            variant="primary"
            size="sm"
            busy={busy}
            disabled={!dirty}
            onClick={onSave}
          >
            Save
          </Button>
        </div>
      </div>
    </div>
  );
}

function ProviderFallbackList({
  options,
  providerIds,
  onChange,
  emptyMessage,
}: {
  options: ProviderListOption[];
  providerIds: string[];
  onChange: (providerIds: string[]) => void;
  emptyMessage: string;
}) {
  return (
    <div className="flex flex-col gap-2">
      <div className="flex items-center justify-between gap-3">
        <p className="text-[13px] font-medium text-text">
          Providers (in order)
        </p>
        <span className="shrink-0 text-[12px] text-text-muted">
          {providerIds.length} active
        </span>
      </div>
      {options.length === 0 ? (
        <div className="rounded-lg border border-border-subtle bg-bg-1 px-3 py-4 text-[13px] text-text-muted">
          {emptyMessage}
        </div>
      ) : (
        <div className="divide-y divide-border-subtle overflow-hidden rounded-lg border border-border-subtle bg-bg-1">
          {options.map((opt) => {
            const selected = providerIds.includes(opt.value);
            const orderIndex = providerIds.indexOf(opt.value);
            return (
              <label
                key={opt.value}
                className="flex cursor-pointer items-center justify-between gap-3 px-3 py-2.5 text-[13px] transition-colors hover:bg-bg-hover"
              >
                <span className="flex min-w-0 items-center gap-2.5">
                  <input
                    type="checkbox"
                    aria-label={opt.label}
                    checked={selected}
                    onChange={(e) =>
                      onChange(
                        e.target.checked
                          ? [...providerIds, opt.value]
                          : providerIds.filter((id) => id !== opt.value),
                      )
                    }
                    className="h-4 w-4 shrink-0 rounded accent-[var(--accent)]"
                  />
                  <span
                    className={
                      selected
                        ? "min-w-0 break-words font-medium text-text"
                        : "min-w-0 break-words text-text-secondary"
                    }
                  >
                    {opt.label}
                  </span>
                </span>
                {selected ? (
                  <span className="shrink-0 rounded border border-accent/30 bg-accent-dim px-1.5 py-0.5 font-mono text-[11px] text-accent tabular-nums">
                    #{orderIndex + 1}
                  </span>
                ) : (
                  <span className="shrink-0 text-[11px] text-text-muted">
                    Off
                  </span>
                )}
              </label>
            );
          })}
        </div>
      )}
    </div>
  );
}

// ---- web search provider -------------------------------------------------

function WebSearchSection() {
  const queryClient = useQueryClient();
  const config = useQuery({
    queryKey: ["system", "web-search-config"],
    queryFn: ({ signal }) =>
      apiGet<ActiveConfig>("/web_search_active_config", { signal }),
  });
  const providers = useQuery({
    queryKey: ["system", "web-search-providers"],
    queryFn: ({ signal }) =>
      apiGet<{ items: ProviderOption[] }>("/web_search_providers?limit=200", {
        signal,
      }),
  });

  const [mode, setMode] = useState("single");
  const [providerId, setProviderId] = useState("");
  const [providerIds, setProviderIds] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Seed the draft from the loaded config exactly once.
  useEffect(() => {
    const cfg = config.data?.config;
    if (!cfg) return;
    setMode(cfg.mode === "aggregated" ? "aggregated" : "single");
    if (cfg.mode === "aggregated" && Array.isArray(cfg.provider_ids)) {
      setProviderIds(cfg.provider_ids as string[]);
    } else if (typeof cfg.provider_id === "string") {
      setProviderId(cfg.provider_id);
    }
  }, [config.data]);

  const dirty =
    config.data != null &&
    JSON.stringify({ mode, providerId, providerIds }) !==
      JSON.stringify({
        mode:
          config.data.config?.mode === "aggregated" ? "aggregated" : "single",
        providerId:
          config.data.config?.mode === "aggregated"
            ? ""
            : typeof config.data.config?.provider_id === "string"
              ? config.data.config.provider_id
              : "",
        providerIds:
          config.data.config?.mode === "aggregated" &&
          Array.isArray(config.data.config?.provider_ids)
            ? (config.data.config.provider_ids as string[])
            : [],
      });

  const save = async () => {
    setError(null);
    setBusy(true);
    const nextConfig =
      mode === "aggregated"
        ? { mode: "aggregated", provider_ids: providerIds }
        : { mode: "single", provider_id: providerId };
    try {
      await apiPut("/web_search_active_config", { config: nextConfig });
      notifySuccess("Web search settings saved");
      await queryClient.invalidateQueries({
        queryKey: ["system", "web-search-config"],
      });
    } catch (err) {
      notifyError(err, "Could not save web search settings");
      setError(readRefusal(err, "Could not save").message);
    } finally {
      setBusy(false);
    }
  };

  if (config.isLoading) {
    return <Skeleton className="h-64 w-full rounded-xl" />;
  }
  if (config.error) {
    return (
      <p role="alert" className="text-[13px] text-danger">
        {
          readRefusal(config.error, "Could not load web search settings")
            .message
        }
      </p>
    );
  }

  const options = (providers.data?.items ?? []).map((p) => ({
    value: p.id,
    label: `${p.provider_type ?? "provider"} - ${p.id}`,
  }));

  return (
    <section className="flex h-full flex-col rounded-xl border border-border-subtle bg-bg-elev p-5 shadow-[var(--shadow-sm)]">
      <div className="flex items-start justify-between gap-3">
        <div className="flex min-w-0 items-start gap-3">
          <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-border-subtle bg-bg-2/80 text-text-secondary">
            <Search aria-hidden="true" size={16} />
          </span>
          <div className="min-w-0">
            <h2 className="text-[15px] font-semibold text-text">
              Web search provider
            </h2>
            <p className="mt-0.5 text-[13px] text-text-secondary">
              Which provider answers web search calls.
            </p>
          </div>
        </div>
        <Badge
          tone={mode === "aggregated" ? "info" : "neutral"}
          className="shrink-0"
        >
          {mode === "aggregated" ? "Fallback chain" : "Single"}
        </Badge>
      </div>
      <div className="mt-4 flex flex-1 flex-col gap-4">
        <FormField label="Mode">
          <Select
            aria-label="Web search mode"
            value={mode}
            onValueChange={(v) => setMode(v)}
            options={[
              { value: "single", label: "Single provider" },
              { value: "aggregated", label: "Aggregated (fallback order)" },
            ]}
          />
        </FormField>
        {mode === "single" ? (
          <FormField label="Provider">
            <Select
              aria-label="Web search provider"
              value={providerId}
              onValueChange={setProviderId}
              options={options}
              placeholder="Pick a provider"
            />
          </FormField>
        ) : (
          <ProviderFallbackList
            options={options}
            providerIds={providerIds}
            onChange={setProviderIds}
            emptyMessage="No web search providers configured."
          />
        )}
        {error ? (
          <p role="alert" className="text-[13px] text-danger">
            {error}
          </p>
        ) : null}
      </div>
      <SaveRevertBar
        dirty={dirty}
        busy={busy}
        onSave={save}
        onRevert={() => {
          const cfg = config.data?.config;
          setMode(cfg?.mode === "aggregated" ? "aggregated" : "single");
          setProviderIds(
            Array.isArray(cfg?.provider_ids)
              ? (cfg?.provider_ids as string[])
              : [],
          );
          setProviderId(
            typeof cfg?.provider_id === "string" ? cfg.provider_id : "",
          );
        }}
      />
    </section>
  );
}

// ---- web fetch provider --------------------------------------------------

function WebFetchSection() {
  const queryClient = useQueryClient();
  const config = useQuery({
    queryKey: ["system", "web-fetch-config"],
    queryFn: ({ signal }) =>
      apiGet<ActiveConfig>("/web_fetch_active_config", { signal }),
  });
  const providers = useQuery({
    queryKey: ["system", "web-fetch-providers"],
    queryFn: ({ signal }) =>
      apiGet<{ items: ProviderOption[] }>("/web_fetch_providers?limit=200", {
        signal,
      }),
  });

  const [mode, setMode] = useState("single");
  const [providerId, setProviderId] = useState("");
  const [providerIds, setProviderIds] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const cfg = config.data?.config;
    if (!cfg) return;
    setMode(cfg.mode === "aggregated" ? "aggregated" : "single");
    if (cfg.mode === "aggregated" && Array.isArray(cfg.provider_ids)) {
      setProviderIds(cfg.provider_ids as string[]);
    } else if (typeof cfg.provider_id === "string") {
      setProviderId(cfg.provider_id);
    }
  }, [config.data]);

  const dirty =
    config.data != null &&
    JSON.stringify({ mode, providerId, providerIds }) !==
      JSON.stringify({
        mode:
          config.data.config?.mode === "aggregated" ? "aggregated" : "single",
        providerId:
          config.data.config?.mode === "aggregated"
            ? ""
            : typeof config.data.config?.provider_id === "string"
              ? config.data.config.provider_id
              : "",
        providerIds:
          config.data.config?.mode === "aggregated" &&
          Array.isArray(config.data.config?.provider_ids)
            ? (config.data.config.provider_ids as string[])
            : [],
      });

  const save = async () => {
    setError(null);
    setBusy(true);
    const nextConfig =
      mode === "aggregated"
        ? { mode: "aggregated", provider_ids: providerIds }
        : { mode: "single", provider_id: providerId };
    try {
      await apiPut("/web_fetch_active_config", { config: nextConfig });
      notifySuccess("Web fetch settings saved");
      await queryClient.invalidateQueries({
        queryKey: ["system", "web-fetch-config"],
      });
    } catch (err) {
      notifyError(err, "Could not save web fetch settings");
      setError(readRefusal(err, "Could not save").message);
    } finally {
      setBusy(false);
    }
  };

  if (config.isLoading) {
    return <Skeleton className="h-64 w-full rounded-xl" />;
  }
  if (config.error) {
    return (
      <p role="alert" className="text-[13px] text-danger">
        {readRefusal(config.error, "Could not load web fetch settings").message}
      </p>
    );
  }

  const options = (providers.data?.items ?? []).map((p) => ({
    value: p.id,
    label: `${p.provider_type ?? "provider"} - ${p.id}`,
  }));

  return (
    <section className="flex h-full flex-col rounded-xl border border-border-subtle bg-bg-elev p-5 shadow-[var(--shadow-sm)]">
      <div className="flex items-start justify-between gap-3">
        <div className="flex min-w-0 items-start gap-3">
          <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-border-subtle bg-bg-2/80 text-text-secondary">
            <Download aria-hidden="true" size={16} />
          </span>
          <div className="min-w-0">
            <h2 className="text-[15px] font-semibold text-text">
              Web fetch provider
            </h2>
            <p className="mt-0.5 text-[13px] text-text-secondary">
              Which provider fetches page content for the agent.
            </p>
          </div>
        </div>
        <Badge
          tone={mode === "aggregated" ? "info" : "neutral"}
          className="shrink-0"
        >
          {mode === "aggregated" ? "Fallback chain" : "Single"}
        </Badge>
      </div>
      <div className="mt-4 flex flex-1 flex-col gap-4">
        <FormField label="Mode">
          <Select
            aria-label="Web fetch mode"
            value={mode}
            onValueChange={(v) => setMode(v)}
            options={[
              { value: "single", label: "Single provider" },
              { value: "aggregated", label: "Aggregated (fallback order)" },
            ]}
          />
        </FormField>
        {mode === "single" ? (
          <FormField label="Provider">
            <Select
              aria-label="Web fetch provider"
              value={providerId}
              onValueChange={setProviderId}
              options={options}
              placeholder="Pick a provider"
            />
          </FormField>
        ) : (
          <ProviderFallbackList
            options={options}
            providerIds={providerIds}
            onChange={setProviderIds}
            emptyMessage="No web fetch providers configured."
          />
        )}
        {error ? (
          <p role="alert" className="text-[13px] text-danger">
            {error}
          </p>
        ) : null}
      </div>
      <SaveRevertBar
        dirty={dirty}
        busy={busy}
        onSave={save}
        onRevert={() => {
          const cfg = config.data?.config;
          setMode(cfg?.mode === "aggregated" ? "aggregated" : "single");
          setProviderIds(
            Array.isArray(cfg?.provider_ids)
              ? (cfg?.provider_ids as string[])
              : [],
          );
          setProviderId(
            typeof cfg?.provider_id === "string" ? cfg.provider_id : "",
          );
        }}
      />
    </section>
  );
}

// ---- egress allowlist ----------------------------------------------------

function EgressSection() {
  const queryClient = useQueryClient();
  const policy = useQuery({
    queryKey: ["system", "egress-policy"],
    queryFn: ({ signal }) =>
      apiGet<{ allow: string[]; baseline: string[] }>("/egress_policy", {
        signal,
      }),
  });
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (policy.data) setText(policy.data.allow.join("\n"));
  }, [policy.data]);

  const allow = text
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
  const dirty =
    policy.data != null &&
    JSON.stringify(allow) !== JSON.stringify(policy.data.allow);

  const save = async () => {
    setError(null);
    setBusy(true);
    try {
      await apiPut("/egress_policy", { allow });
      notifySuccess("Egress allowlist saved");
      await queryClient.invalidateQueries({
        queryKey: ["system", "egress-policy"],
      });
    } catch (err) {
      notifyError(err, "Could not save the egress allowlist");
      setError(readRefusal(err, "Could not save").message);
    } finally {
      setBusy(false);
    }
  };

  if (policy.isLoading) {
    return <Skeleton className="h-64 w-full rounded-xl" />;
  }
  if (policy.error) {
    return (
      <p role="alert" className="text-[13px] text-danger">
        {readRefusal(policy.error, "Could not load the egress policy").message}
      </p>
    );
  }

  return (
    <section className="rounded-xl border border-border-subtle bg-bg-elev p-5 shadow-[var(--shadow-sm)]">
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
        <div className="flex flex-col gap-4 lg:col-span-5">
          <div className="flex flex-wrap items-center gap-2.5">
            <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-border-subtle bg-bg-2/80 text-text-secondary">
              <ShieldCheck aria-hidden="true" size={16} />
            </span>
            <h2 className="text-[15px] font-semibold text-text">
              Egress allowlist
            </h2>
            <Badge tone="neutral">
              {allow.length} {allow.length === 1 ? "rule" : "rules"}
            </Badge>
          </div>
          <p className="text-[13px] text-text-secondary">
            Internal targets the agent web tools and the Python tools may reach.
            One CIDR, IP, or host name per line.
          </p>
          {allow.length > 0 ? (
            <div className="flex flex-wrap gap-1.5">
              {[...new Set(allow)].map((entry) => (
                <span
                  key={entry}
                  className="max-w-full break-all rounded-md border border-border-subtle bg-bg-1 px-2 py-0.5 font-mono text-[12px] text-text-secondary"
                >
                  {entry}
                </span>
              ))}
            </div>
          ) : null}
          {policy.data && policy.data.baseline.length > 0 ? (
            <div className="rounded-lg border border-border-subtle bg-bg-1 px-3 py-2 text-[12px] text-text-muted">
              <span className="break-words">
                Deployment baseline (read-only):{" "}
                {policy.data.baseline.join(", ")}
              </span>
            </div>
          ) : null}
          <p className="font-mono text-[11px] leading-relaxed text-text-muted">
            Examples: 10.20.0.0/16, 100.64.0.0/10, registry.internal
          </p>
        </div>
        <div className="flex flex-col lg:col-span-7">
          <p
            aria-hidden="true"
            className="mb-1.5 font-mono text-[11px] uppercase tracking-wider text-text-muted"
          >
            Allowed targets
          </p>
          <Textarea
            aria-label="Egress allowlist"
            rows={7}
            value={text}
            onChange={(e) => setText(e.target.value)}
            placeholder={"10.20.0.0/16\nregistry.internal"}
            className="min-h-[168px] font-mono text-[13px] leading-relaxed"
          />
          {error ? (
            <p role="alert" className="mt-2 text-[13px] text-danger">
              {error}
            </p>
          ) : null}
        </div>
      </div>
      <SaveRevertBar
        dirty={dirty}
        busy={busy}
        onSave={save}
        onRevert={() => setText((policy.data?.allow ?? []).join("\n"))}
      />
    </section>
  );
}

export function WebSettingsPage() {
  return (
    <div className="flex w-full flex-col gap-6">
      <div className="flex flex-col gap-1 border-b border-border-subtle pb-4">
        <div className="flex items-center gap-2.5">
          <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-border-subtle bg-bg-1 text-accent">
            <Globe aria-hidden="true" size={16} />
          </span>
          <h1 className="text-[20px] font-semibold tracking-tight text-text">
            Web
          </h1>
        </div>
        <p className="text-[13px] text-text-secondary">
          Web search, web fetch, and outbound network settings. Changes apply
          when you save.
        </p>
      </div>
      <div className="grid grid-cols-1 items-stretch gap-5 lg:grid-cols-2">
        <WebSearchSection />
        <WebFetchSection />
      </div>
      <EgressSection />
    </div>
  );
}
