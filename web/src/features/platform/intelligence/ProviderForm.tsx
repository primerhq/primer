import { useEffect, useMemo, useRef, useState } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { useQuery } from "@tanstack/react-query";
import {
  Badge,
  Button,
  FormField,
  Input,
  Select,
  Sheet,
  Switch,
  Textarea,
} from "@/components/ui";
import { apiGet, apiPost, readRefusal } from "@/api/client";
import { CapabilityBanner } from "../shared/CapabilityBanner";
import { FormSection } from "../shared/FormSection";
import { SecretRefInput } from "../shared/SecretRefInput";
import { useEditRow } from "../shared/useEditRow";
import {
  K8S_DEFAULTS,
  KUBERNETES_KIND,
  KubernetesProviderFields,
  type K8sState,
  hydrateK8s,
  k8sAdvanced,
  k8sBody,
  k8sErrors,
  paneError,
} from "./KubernetesProviderFields";

// Per-tab descriptor the form needs to build a valid create/update body.
export interface ProviderFormSpec {
  /** Base list path, e.g. "/llm_providers". */
  basePath: string;
  /** The body field naming the provider backend: "provider" or "provider_type". */
  kindField: "provider" | "provider_type";
  /** Selectable provider backend values (fallback when _types is absent). */
  kinds: string[];
  /** Whether the row carries a `limits` block. */
  hasLimits: boolean;
  /** Whether the row carries a top-level `models` list. */
  hasModels: boolean;
  /** Whether the row carries default_model / default_voice. */
  hasSpeechDefaults: boolean;
  /** Whether a "Test & discover models" action is offered (LLM only). */
  supportsDiscover: boolean;
  /** Whether GET {basePath}/_types serves the field metadata. */
  hasTypesEndpoint?: boolean;
  /** Whether POST {basePath}/_test probes the draft connection. */
  supportsTest?: boolean;
  /** Kinds the _types endpoint serves even when the tab filters them out. */
  fallbackKinds?: string[];
  /** Client-side kind filter for tabs that share a base path. */
  kindFilter?: { include?: string[]; exclude?: string[] };
}

// ---- the _types metadata shape the server serves --------------------------------

export interface FieldDesc {
  key: string;
  label?: string;
  /** "url" | "password" | "enum" | "text" | "number" | "integer" |
   *  "boolean" | "model_list"; anything else renders as a text input. */
  type?: string;
  required?: boolean;
  help?: string;
  options?: string[];
  placeholder?: string;
}

export interface ProviderTypeMeta {
  label?: string;
  config_fields?: Array<string | FieldDesc>;
  row_fields?: Array<string | FieldDesc>;
  discoverable?: boolean;
  limits?: boolean;
}

// Normalize a bare string in config_fields/row_fields into a descriptor:
// the older helpers served plain names; the newer ones serve dicts.
function normalizeField(entry: string | FieldDesc): FieldDesc {
  if (typeof entry === "string") {
    return {
      key: entry,
      label: entry.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()),
      type: "text",
    };
  }
  return entry;
}

// A field that carries a credential renders through the masked reference
// input no matter what type the server called it.
const SECRET_KEY_RE = /api_key|token|secret|password/i;

function isSecretField(field: FieldDesc): boolean {
  return field.type === "password" || SECRET_KEY_RE.test(field.key);
}

// The workspace kind that is a machine running primer-runner: its form is
// written by hand (one field), not built from _types.
const REMOTE_KIND = "remote";

// Set by the server's own probes, so a change in one is nobody's edit.
const PLATFORM_WRITTEN = ["last_probe_at", "last_probe_ok", "last_error"];

// The fields whose stored value is a list, shown as comma-separated text.
const LIST_KEYS: Record<string, true> = { pass_env: true };

const schema = z
  .object({
    id: z.string().optional(),
    kind: z.string().min(1, "Pick a provider backend"),
    configJson: z.string().optional(),
    // Dynamic field values live here: field key -> current value.
    fields: z.record(z.string(), z.union([z.string(), z.boolean()])).optional(),
    machineName: z.string().optional(),
  })
  .refine(
    (v) => v.kind !== REMOTE_KIND || (v.machineName ?? "").trim() !== "",
    {
      path: ["machineName"],
      message: "Name the machine",
    },
  );

type FormValues = z.infer<typeof schema>;

export interface ProviderFormProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  spec: ProviderFormSpec;
  /** The listed row to edit, or null when creating. */
  row: Record<string, unknown> | null;
  /** Sends a new row. An edit saves itself, over the stored row. */
  onCreate: (body: Record<string, unknown>) => Promise<void>;
}

// The ONE register/edit form for every provider backend: id, backend
// select, the dynamic config/row fields from the server's _types
// metadata (with a Base URL + API key fallback for tabs that serve no
// _types), the full limits block, a live connection test, and a raw
// JSON fallback for backend-specific options. A refusal renders
// inline and the operator's input is preserved (nothing is dismissed).
export function ProviderForm({
  open,
  onOpenChange,
  spec,
  row,
  onCreate,
}: ProviderFormProps) {
  const form = useForm<FormValues>({
    resolver: zodResolver(schema),
    defaultValues: {},
  });
  const [serverError, setServerError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [discoverBusy, setDiscoverBusy] = useState(false);
  const [discovered, setDiscovered] = useState<string[] | null>(null);
  const [discoverError, setDiscoverError] = useState<string | null>(null);
  const [testBusy, setTestBusy] = useState(false);
  const [testVerdict, setTestVerdict] = useState<string | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [hfCheckBusy, setHfCheckBusy] = useState(false);
  const [hfCheck, setHfCheck] = useState<string | null>(null);
  const [k8s, setK8s] = useState<K8sState>(K8S_DEFAULTS);

  // The server's field metadata for this backend: one entry per provider
  // kind. Fetched only while the sheet is open on a tab that serves it;
  // staleTime keeps it off the network between opens.
  const typesQuery = useQuery({
    queryKey: ["platform", "provider-types", spec.basePath],
    queryFn: ({ signal }) =>
      apiGet<Record<string, ProviderTypeMeta>>(`${spec.basePath}/_types`, {
        signal,
      }),
    enabled: open && spec.hasTypesEndpoint === true,
    staleTime: 5 * 60_000,
    retry: false,
  });

  const types = typesQuery.data ?? null;
  const selectedKind = form.watch("kind");
  const isRemote = selectedKind === REMOTE_KIND;
  const activeMeta: ProviderTypeMeta | null =
    types != null && selectedKind != null
      ? (types[selectedKind] ?? null)
      : null;

  // The selectable kinds: the _types keys (filtered by the tab's include/
  // exclude list) when it loaded, else the spec's static kinds.
  const availableKinds: string[] = (() => {
    if (types == null) return spec.kinds;
    const keys = Object.keys(types);
    if (spec.kindFilter?.include != null) {
      const kept = keys.filter((k) => spec.kindFilter?.include?.includes(k));
      if (kept.length > 0) return kept;
    }
    if (spec.kindFilter?.exclude != null) {
      const kept = keys.filter((k) => !spec.kindFilter?.exclude?.includes(k));
      if (kept.length > 0) return kept;
    }
    return keys.length > 0 ? keys : (spec.fallbackKinds ?? spec.kinds);
  })();

  const configFields = useMemo(
    () => (activeMeta?.config_fields ?? []).map(normalizeField),
    [activeMeta],
  );
  const rowFields = useMemo(
    () => (activeMeta?.row_fields ?? []).map(normalizeField),
    [activeMeta],
  );
  const hasDynamicFields = configFields.length > 0 || rowFields.length > 0;
  const showLimits =
    (activeMeta?.limits === true || spec.hasLimits) &&
    (types == null || activeMeta?.limits !== false);
  const showDiscover =
    types != null ? activeMeta?.discoverable === true : spec.supportsDiscover;
  // Embedding and speech providers fail after their retries, so only LLM providers have a backoff.
  const showBackoff = spec.basePath === "/llm_providers";

  // An edit is filled from the row as stored now, not as it was listed, and
  // saved over the row as it is then.
  const existing = useEditRow<Record<string, unknown>>(
    spec.basePath,
    open && row?.id != null ? String(row.id) : null,
    (stored) => {
      const draft = draftOf(spec, types, stored);
      return bodyOf(spec, types, stored, draft.values, draft.k8s);
    },
    PLATFORM_WRITTEN,
  );

  // The reset signature: the sheet-open event plus the row and spec. The
  // dynamic field lists DERIVE from the selected kind, so depending on them
  // would re-run the reset on every kind change and snap the select back
  // to its first option; the signature only changes when the sheet opens
  // for a different row (or none).
  const signature = `${row != null ? `row:${String(row.id ?? "")}` : "create"}:${spec.basePath}`;
  const lastResetRef = useRef<string | null>(null);
  // The opening whose values the form holds. Save waits for it.
  const [filled, setFilled] = useState<string | null>(null);
  const ready = filled === signature;
  useEffect(() => {
    if (!open) {
      lastResetRef.current = null;
      setFilled(null);
      return;
    }
    if (lastResetRef.current === signature) return;
    setServerError(null);
    setTestVerdict(null);
    setTestError(null);
    setDiscovered(null);
    setDiscoverError(null);
    setHfCheck(null);
    setAdvancedOpen(false);
    setK8s(K8S_DEFAULTS);
    if (row != null) {
      // In edit mode on a types-backed tab, wait for _types to settle
      // before hydrating: the unmapped-key computation needs the real
      // field list, and hydrating before it lands would dump every config
      // key into the advanced JSON pane.
      const stored = existing.row;
      if (
        stored === undefined ||
        (spec.hasTypesEndpoint === true &&
          types == null &&
          typesQuery.status !== "error")
      ) {
        // Blank meanwhile: nothing of the last opening may stay.
        form.reset({ id: "", kind: "", fields: {}, configJson: "" });
        return;
      }
      const draft = draftOf(spec, types, stored);
      setK8s(draft.k8s);
      if (draft.values.configJson !== "") setAdvancedOpen(true);
      form.reset(draft.values);
      createdLimitsRef.current = false;
    } else {
      const fields: Record<string, string | boolean> = {};
      if (spec.hasLimits) {
        fields.max_concurrency = "4";
        fields.connection_attempts = "4";
      }
      createdLimitsRef.current = spec.hasLimits;
      form.reset({
        kind: spec.kinds[0] ?? "",
        fields,
        configJson: "",
      });
    }
    lastResetRef.current = signature;
    setFilled(signature);
  }, [
    open,
    row,
    existing.row,
    signature,
    spec,
    form,
    types,
    typesQuery.status,
  ]);

  // The create-mode limit defaults must survive the _types-lands re-seed
  // below: that effect rewrites `fields` wholesale when the sheet opened
  // before _types had loaded, which would wipe the seeded values.
  const createdLimitsRef = useRef(false);

  // When _types lands after the sheet opened, re-seed the dynamic fields
  // so their defaults and descriptors are live (create mode only; an edit
  // keeps what the row already holds).
  useEffect(() => {
    if (!open || row != null || types == null) return;
    const meta = types[form.getValues("kind") ?? ""];
    if (meta == null) return;
    const fields: Record<string, string | boolean> = {};
    if (createdLimitsRef.current) {
      fields.max_concurrency = "4";
      fields.connection_attempts = "4";
    }
    for (const entry of [
      ...(meta.config_fields ?? []),
      ...(meta.row_fields ?? []),
    ]) {
      const field = normalizeField(entry);
      if (field.type === "boolean") fields[field.key] = false;
    }
    form.setValue("fields", fields, { shouldValidate: false });
  }, [types, open, row, form]);

  const fieldValue = (key: string): string | boolean =>
    form.watch("fields")?.[key] ?? "";

  const setFieldValue = (key: string, value: string | boolean): void => {
    const current = form.getValues("fields") ?? {};
    form.setValue(
      "fields",
      { ...current, [key]: value },
      { shouldValidate: false },
    );
  };

  const isK8s = selectedKind === KUBERNETES_KIND;
  const setK8sField = <K extends keyof K8sState>(
    key: K,
    value: K8sState[K],
  ): void => setK8s((prev) => ({ ...prev, [key]: value }));

  // Watched so the errors appear and clear while the operator types: the
  // pane's text and the reachability/connection picks all feed them.
  const configJsonLive = (form.watch("configJson") ?? "").trim();
  const livePaneError = isRemote ? null : paneError(configJsonLive);
  const reachabilityError = isK8s
    ? k8sErrors(k8s, configJsonLive).reachability
    : null;

  // Test & discover: probe the draft connection for its model inventory.
  const discover = async () => {
    setDiscoverError(null);
    setDiscovered(null);
    setDiscoverBusy(true);
    try {
      const values = form.getValues();
      const resp = await apiPost<{ models: Array<{ name: string }> }>(
        "/llm_providers/_discover_models",
        {
          provider: values.kind,
          config: buildConfig(values, configFields, rowFields),
        },
      );
      setDiscovered(resp.models.map((m) => m.name));
    } catch (err) {
      setDiscoverError(readRefusal(err).message);
    } finally {
      setDiscoverBusy(false);
    }
  };

  // Test connection: probe the draft with the tab's own _test route.
  const testConnection = async () => {
    setTestError(null);
    setTestVerdict(null);
    setTestBusy(true);
    try {
      const values = form.getValues();
      const resp = await apiPost<{ ok: boolean; error?: string }>(
        `${spec.basePath}/_test`,
        buildBody(spec, values, configFields, rowFields),
      );
      setTestVerdict(
        resp.ok
          ? "Connection OK."
          : `Connection failed: ${resp.error ?? "unknown error"}`,
      );
    } catch (err) {
      setTestError(readRefusal(err).message);
    } finally {
      setTestBusy(false);
    }
  };

  // HuggingFace model check: ask the Hub whether each named model exists
  // and whether the token can pull it.
  const checkHfModels = async () => {
    setHfCheck(null);
    setHfCheckBusy(true);
    try {
      const values = form.getValues();
      const config = buildConfig(values, configFields, rowFields);
      const modelsField = [...configFields, ...rowFields].find(
        (f) => f.type === "model_list",
      );
      const raw =
        modelsField != null
          ? String(values.fields?.[modelsField.key] ?? "")
          : String(values.fields?.models ?? "");
      const names = raw
        .split(",")
        .map((m) => m.trim())
        .filter(Boolean);
      if (names.length === 0) {
        setHfCheck("Name at least one model first.");
        return;
      }
      const token = String(config.token ?? config.api_key ?? "");
      const resp = await apiPost<{
        models: Array<{ name: string; ok: boolean; status: string }>;
      }>("/huggingface/_check_models", {
        models: names,
        ...(token !== "" ? { token } : {}),
      });
      const bad = resp.models.filter((m) => !m.ok);
      setHfCheck(
        bad.length === 0
          ? `All ${resp.models.length} model(s) check out.`
          : bad.map((m) => `${m.name}: ${m.status}`).join("; "),
      );
    } catch (err) {
      setHfCheck(readRefusal(err).message);
    } finally {
      setHfCheckBusy(false);
    }
  };

  const submit = form.handleSubmit(async (values) => {
    if (!ready) return;
    setServerError(null);
    setBusy(true);
    try {
      // The pane and the reachability pick must be saveable before the
      // body is built; the errors render on their own fields.
      const configJson = (values.configJson ?? "").trim();
      const badPane =
        values.kind === REMOTE_KIND ? null : paneError(configJson);
      if (badPane != null) {
        form.setError("configJson", { message: badPane });
        setAdvancedOpen(true); // the error shows only in the open pane
        return;
      }
      // A port_forward pick without a kubeconfig connection (or a gateway
      // reachability with no routing object in the pane) already shows its
      // reason on the Reachability field; block the save without duplicating
      // the message.
      if (
        values.kind === KUBERNETES_KIND &&
        k8sErrors(k8s, configJson).reachability != null
      ) {
        return;
      }
      const body = bodyOf(spec, types, existing.row ?? null, values, k8s);
      if (row != null) await existing.save(body);
      else await onCreate(body);
      onOpenChange(false);
    } catch (err) {
      setServerError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  });

  const renderField = (field: FieldDesc) => {
    const value = fieldValue(field.key);
    const label = field.label ?? field.key;
    if (isSecretField(field)) {
      return (
        <FormField
          key={field.key}
          label={label}
          required={field.required === true}
          help={field.help}
        >
          <SecretRefInput
            aria-label={label}
            value={typeof value === "string" ? value : ""}
            onChange={(v) => setFieldValue(field.key, v)}
            placeholder={field.placeholder}
          />
        </FormField>
      );
    }
    if (
      field.type === "enum" &&
      field.options != null &&
      field.options.length > 0
    ) {
      return (
        <FormField
          key={field.key}
          label={label}
          required={field.required === true}
          help={field.help}
        >
          <Select
            options={field.options.map((o) => ({ value: o, label: o }))}
            value={typeof value === "string" ? value : ""}
            onValueChange={(v) => setFieldValue(field.key, v)}
            aria-label={label}
          />
        </FormField>
      );
    }
    if (field.type === "boolean") {
      return (
        <div key={field.key} className="flex items-center gap-2">
          <Switch
            checked={value === true}
            onCheckedChange={(checked) => setFieldValue(field.key, checked)}
            aria-label={label}
          />
          <span className="text-[13px] text-text">{label}</span>
        </div>
      );
    }
    if (field.type === "number" || field.type === "integer") {
      return (
        <FormField
          key={field.key}
          label={label}
          required={field.required === true}
          help={field.help}
        >
          <Input
            type="number"
            placeholder={field.placeholder}
            value={typeof value === "string" ? value : ""}
            onChange={(e) => setFieldValue(field.key, e.target.value)}
            aria-label={label}
          />
        </FormField>
      );
    }
    if (field.type === "model_list") {
      return (
        <FormField
          key={field.key}
          label={label}
          required={field.required === true}
          help={field.help}
        >
          <Input
            placeholder="model-a, model-b"
            value={typeof value === "string" ? value : ""}
            onChange={(e) => setFieldValue(field.key, e.target.value)}
            aria-label={label}
          />
          {selectedKind === "huggingface" ? (
            <div className="mt-1.5 flex flex-col gap-1">
              <Button
                type="button"
                variant="secondary"
                size="sm"
                busy={hfCheckBusy}
                onClick={() => void checkHfModels()}
              >
                Check HuggingFace models
              </Button>
              {hfCheck != null ? (
                <p className="text-[12px] text-text-muted">{hfCheck}</p>
              ) : null}
            </div>
          ) : null}
        </FormField>
      );
    }
    // url / text / fallback.
    return (
      <FormField
        key={field.key}
        label={label}
        required={field.required === true}
        help={field.help}
      >
        <Input
          type={field.type === "url" ? "url" : "text"}
          placeholder={field.placeholder}
          value={typeof value === "string" ? value : ""}
          onChange={(e) => setFieldValue(field.key, e.target.value)}
          aria-label={label}
        />
      </FormField>
    );
  };

  const limitValue = (key: string): string =>
    typeof (form.watch("fields")?.[key] ?? "") === "string"
      ? String(form.watch("fields")?.[key] ?? "")
      : "";

  return (
    <Sheet
      open={open}
      onOpenChange={onOpenChange}
      title={row ? "Edit provider" : "Register provider"}
      width={640}
      footer={
        <div className="flex justify-end gap-2">
          <Button
            variant="ghost"
            onClick={() => onOpenChange(false)}
            aria-disabled={busy ? true : undefined}
          >
            Cancel
          </Button>
          <Button
            type="submit"
            form="provider-form"
            variant="primary"
            busy={busy}
            disabled={!ready}
          >
            {row ? "Save changes" : "Register"}
          </Button>
        </div>
      }
    >
      <form
        id="provider-form"
        onSubmit={submit}
        className="flex flex-col gap-4"
        noValidate
      >
        {spec.hasLimits || spec.kindField === "provider" ? (
          <CapabilityBanner providerType={selectedKind} />
        ) : null}
        <FormSection title="Identity & Backend">
          <FormField
            label="ID"
            help="Optional. The server assigns one when left blank."
          >
            <Input placeholder="auto" {...form.register("id")} />
          </FormField>
          <FormField
            label="Provider backend"
            required
            error={form.formState.errors.kind?.message}
          >
            <Select
              options={availableKinds.map((k) => ({
                value: k,
                label:
                  k === REMOTE_KIND
                    ? "Remote machine"
                    : (types?.[k]?.label ?? k),
              }))}
              value={selectedKind}
              onValueChange={(v) =>
                form.setValue("kind", v, { shouldValidate: true })
              }
              placeholder="Select a backend"
              aria-label="Provider backend"
            />
          </FormField>
        </FormSection>
        <FormSection
          title="Connection & Configuration"
          description={
            isRemote
              ? "The machine connects out to this server."
              : isK8s
                ? "How the platform reaches the cluster and its workspaces."
                : "How the platform reaches this backend."
          }
        >
          {isRemote ? (
            <FormField
              label="Machine name"
              required
              help="What people will call this machine."
              error={form.formState.errors.machineName?.message}
            >
              <Input
                aria-label="Machine name"
                maxLength={80}
                {...form.register("machineName")}
              />
            </FormField>
          ) : isK8s ? (
            <KubernetesProviderFields
              k8s={k8s}
              setField={setK8sField}
              reachabilityError={reachabilityError}
            />
          ) : hasDynamicFields ? (
            <>
              {configFields.map(renderField)}
              {rowFields.map(renderField)}
            </>
          ) : (
            <>
              <FormField
                label="Base URL"
                help="For backends that connect over HTTP."
              >
                <Input
                  placeholder="http://..."
                  value={
                    typeof fieldValue("url") === "string"
                      ? String(fieldValue("url"))
                      : ""
                  }
                  onChange={(e) => setFieldValue("url", e.target.value)}
                  aria-label="Base URL"
                />
              </FormField>
              <FormField
                label="API key"
                help="May be a $&#123;secret:NAME&#125; reference."
              >
                <SecretRefInput
                  aria-label="API key"
                  value={
                    typeof fieldValue("api_key") === "string"
                      ? String(fieldValue("api_key"))
                      : ""
                  }
                  onChange={(v) => setFieldValue("api_key", v)}
                />
              </FormField>
            </>
          )}
        </FormSection>
        {showLimits ? (
          <FormSection
            title="Limits & Retry Policy"
            description="Rate limits and retry policy for calls to this provider."
            columns={2}
          >
            <FormField label="Max concurrency">
              <Input
                type="number"
                min={1}
                placeholder="4"
                value={limitValue("max_concurrency")}
                onChange={(e) =>
                  setFieldValue("max_concurrency", e.target.value)
                }
                aria-label="Max concurrency"
              />
            </FormField>
            <FormField
              label="Stream stall timeout (s)"
              help="Per-event inactivity timeout while streaming."
            >
              <Input
                type="number"
                placeholder="300"
                value={limitValue("request_timeout_seconds")}
                onChange={(e) =>
                  setFieldValue("request_timeout_seconds", e.target.value)
                }
                aria-label="Stream stall timeout"
              />
            </FormField>
            <FormField
              label="Connect timeout (s)"
              help="Time to open the stream; blank means no limit."
            >
              <Input
                type="number"
                placeholder="No limit"
                value={limitValue("connect_timeout_seconds")}
                onChange={(e) =>
                  setFieldValue("connect_timeout_seconds", e.target.value)
                }
                aria-label="Connect timeout"
              />
            </FormField>
            <FormField
              label="Total timeout (s)"
              help="Wall-clock ceiling for one generation; blank means no limit."
            >
              <Input
                type="number"
                placeholder="No limit"
                value={limitValue("total_timeout_seconds")}
                onChange={(e) =>
                  setFieldValue("total_timeout_seconds", e.target.value)
                }
                aria-label="Total timeout"
              />
            </FormField>
            <FormField
              label="Connection attempts"
              help="Initial attempt plus retries; 4 means 3 retries."
            >
              <Input
                type="number"
                min={1}
                placeholder="4"
                value={limitValue("connection_attempts")}
                onChange={(e) =>
                  setFieldValue("connection_attempts", e.target.value)
                }
                aria-label="Connection attempts"
              />
            </FormField>
            <FormField
              label="Retry delay (s)"
              help="Wait before each retry: between this and twice this."
            >
              <Input
                type="number"
                placeholder="5"
                value={limitValue("retry_delay_seconds")}
                onChange={(e) =>
                  setFieldValue("retry_delay_seconds", e.target.value)
                }
                aria-label="Retry delay"
              />
            </FormField>
            {showBackoff ? (
              <FormField
                label="Backoff after all retries (s)"
                help="When every retry failed, wait this long and start again."
              >
                <Input
                  type="number"
                  placeholder="300"
                  value={limitValue("retry_backoff_seconds")}
                  onChange={(e) =>
                    setFieldValue("retry_backoff_seconds", e.target.value)
                  }
                  aria-label="Backoff after all retries"
                />
              </FormField>
            ) : null}
          </FormSection>
        ) : null}
        <div
          hidden={isRemote}
          className="rounded-lg border border-border-subtle bg-bg-1/50"
        >
          <button
            type="button"
            aria-expanded={advancedOpen}
            onClick={() => setAdvancedOpen((v) => !v)}
            className="flex w-full items-center justify-between px-4 py-3 text-[13px] font-semibold text-text"
          >
            Advanced options (JSON)
            <span aria-hidden="true" className="text-text-muted">
              {advancedOpen ? "Hide" : "Show"}
            </span>
          </button>
          {advancedOpen ? (
            <div className="border-t border-border-subtle p-4">
              <FormField
                label="Backend-specific options (JSON)"
                help="Merged under the typed fields above; also carries the limits block when you edit an existing row."
                error={
                  form.formState.errors.configJson?.message ??
                  livePaneError ??
                  undefined
                }
              >
                <Textarea
                  rows={6}
                  className="font-mono text-[13px]"
                  {...form.register("configJson")}
                />
              </FormField>
            </div>
          ) : null}
        </div>
        <div className="flex flex-col gap-2">
          {spec.supportsTest === true ? (
            <div>
              <Button
                type="button"
                variant="secondary"
                size="sm"
                busy={testBusy}
                onClick={() => void testConnection()}
              >
                Test connection
              </Button>
            </div>
          ) : null}
          {testError != null ? (
            <p role="alert" className="text-[13px] text-danger">
              {testError}
            </p>
          ) : null}
          {testVerdict != null ? (
            <p
              role="status"
              className={
                testVerdict.startsWith("Connection OK")
                  ? "text-[13px] text-success"
                  : "text-[13px] text-danger"
              }
              data-testid="test-verdict"
            >
              {testVerdict}
            </p>
          ) : null}
          {showDiscover ? (
            <div className="flex flex-col gap-2">
              <div>
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  busy={discoverBusy}
                  onClick={() => void discover()}
                >
                  Test &amp; discover models
                </Button>
              </div>
              {discoverError != null ? (
                <p role="alert" className="text-[13px] text-danger">
                  {discoverError}
                </p>
              ) : null}
              {discovered != null ? (
                <div
                  className="flex flex-wrap gap-1"
                  data-testid="discovered-models"
                >
                  {discovered.length === 0 ? (
                    <span className="text-[13px] text-text-muted">
                      No models found.
                    </span>
                  ) : (
                    discovered.map((name) => (
                      <Badge key={name} tone="info">
                        {name}
                      </Badge>
                    ))
                  )}
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
        {serverError != null ? (
          <p role="alert" className="text-[13px] text-danger">
            {serverError}
          </p>
        ) : null}
        {existing.error != null ? (
          <p role="alert" className="text-[13px] text-danger">
            {readRefusal(existing.error).message}
          </p>
        ) : null}
      </form>
    </Sheet>
  );
}

// The keys the typed limits block owns: they belong in body.limits, never
// in body.config.
const LIMIT_KEYS: Record<string, true> = {
  max_concurrency: true,
  request_timeout_seconds: true,
  connect_timeout_seconds: true,
  total_timeout_seconds: true,
  connection_attempts: true,
  retry_backoff_seconds: true,
  retry_delay_seconds: true,
};

// Build the config object: parsed advanced JSON first, then the typed
// field values overlay it (secrets and empty values never overwrite). The
// limits keys and the row-field keys are skipped so they never leak into
// body.config.
function buildConfig(
  values: FormValues,
  configFields: FieldDesc[],
  rowFields: FieldDesc[],
): Record<string, unknown> {
  const rowFieldKeys = new Set(rowFields.map((f) => f.key));
  const numericKeys = new Set(
    [...configFields, ...rowFields]
      .filter((f) => f.type === "number" || f.type === "integer")
      .map((f) => f.key),
  );
  let config: Record<string, unknown> = {};
  if (values.configJson?.trim()) {
    try {
      const parsed = JSON.parse(values.configJson) as Record<string, unknown>;
      const { limits: _limits, ...rest } = parsed;
      config = rest;
    } catch {
      // A half-typed JSON blob is ignored here; the submit path reports it.
    }
  }
  for (const [key, value] of Object.entries(values.fields ?? {})) {
    if (
      LIMIT_KEYS[key] === true ||
      rowFieldKeys.has(key) ||
      ROW_LEVEL_KEYS[key] === true
    ) {
      continue;
    }
    if (typeof value === "boolean") {
      config[key] = value;
    } else if (typeof value === "string" && value.trim() !== "") {
      config[key] = LIST_KEYS[key]
        ? value
            .split(",")
            .map((item) => item.trim())
            .filter(Boolean)
        : numericKeys.has(key) && Number.isFinite(Number(value))
          ? Number(value)
          : value.trim();
    }
  }
  return config;
}

// The body for a remote machine: its name is all there is to fill in.
function remoteBody(values: FormValues): Record<string, unknown> {
  const id = values.id?.trim();
  return {
    ...(id ? { id } : {}),
    provider: REMOTE_KIND,
    config: {
      kind: REMOTE_KIND,
      machine_name: (values.machineName ?? "").trim(),
    },
  };
}

// What the form holds when it is opened on a stored row.
function draftOf(
  spec: ProviderFormSpec,
  types: Record<string, ProviderTypeMeta> | null,
  row: Record<string, unknown>,
): { values: FormValues; k8s: K8sState } {
  const config = (row.config ?? {}) as Record<string, unknown>;
  const limits = (row.limits ?? null) as Record<string, unknown> | null;
  const kind = String(row[spec.kindField] ?? "");
  const id = typeof row.id === "string" ? row.id : "";
  if (kind === REMOTE_KIND) {
    const machineName = String(config.machine_name ?? "");
    return {
      values: { id, kind, machineName, fields: {}, configJson: "" },
      k8s: K8S_DEFAULTS,
    };
  }
  if (kind === KUBERNETES_KIND) {
    return {
      values: { id, kind, fields: {}, configJson: k8sAdvanced(config) },
      k8s: hydrateK8s(config),
    };
  }
  // The row's OWN kind metadata: the form's current kind may not be set yet.
  const meta = types?.[kind] ?? null;
  const configFields = (meta?.config_fields ?? []).map(normalizeField);
  const rowFields = (meta?.row_fields ?? []).map(normalizeField);
  // The config members that have an input. The pane holds every other one:
  // a hidden copy would override what the person writes there.
  const shown = new Set(
    configFields.length + rowFields.length > 0
      ? configFields.map((f) => f.key)
      : ["url", "api_key"],
  );
  const fields: Record<string, string | boolean> = {};
  const extra: Record<string, unknown> = {};
  const show = (key: string, value: unknown) => {
    if (
      typeof value === "string" ||
      typeof value === "boolean" ||
      typeof value === "number"
    ) {
      fields[key] = String(value);
    }
  };
  for (const [key, value] of Object.entries(config)) {
    if (LIMIT_KEYS[key] === true || ROW_LEVEL_KEYS[key] === true) continue;
    if (!shown.has(key)) extra[key] = value;
    else if (LIST_KEYS[key] && Array.isArray(value)) {
      show(key, value.join(", "));
    } else show(key, value);
  }
  // The row_fields entries hydrate from the top level of the row.
  for (const field of rowFields) {
    const value = row[field.key];
    if (field.type !== "model_list") show(field.key, value);
    else if (Array.isArray(value)) {
      fields[field.key] = value
        .map((m) =>
          typeof m === "object" && m !== null
            ? String((m as Record<string, unknown>).name ?? "")
            : String(m),
        )
        .filter(Boolean)
        .join(", ");
    }
  }
  // The limits block hydrates into the typed limit inputs, never the
  // advanced JSON pane.
  if (limits != null) {
    for (const key of Object.keys(LIMIT_KEYS)) {
      const value = limits[key];
      if (typeof value === "number") fields[key] = String(value);
    }
    if (typeof limits.max_retries === "number") {
      fields.connection_attempts = String(limits.max_retries + 1);
    }
  }
  const configJson =
    Object.keys(extra).length > 0 ? JSON.stringify(extra, null, 2) : "";
  return { values: { id, kind, fields, configJson }, k8s: K8S_DEFAULTS };
}

// The body the form sends for what it shows. `stored` is the row an edit was
// opened on; the form's own body never carries the rest of it.
function bodyOf(
  spec: ProviderFormSpec,
  types: Record<string, ProviderTypeMeta> | null,
  stored: Record<string, unknown> | null,
  values: FormValues,
  k8s: K8sState,
): Record<string, unknown> {
  if (values.kind === REMOTE_KIND) return remoteBody(values);
  if (values.kind === KUBERNETES_KIND) {
    return k8sBody(
      (values.id ?? "").trim(),
      k8s,
      (values.configJson ?? "").trim(),
    );
  }
  const meta = types?.[values.kind] ?? null;
  return buildBody(
    spec,
    values,
    (meta?.config_fields ?? []).map(normalizeField),
    (meta?.row_fields ?? []).map(normalizeField),
    stored,
  );
}

// Build the create/update body from the form values, per tab spec.
function buildBody(
  spec: ProviderFormSpec,
  values: FormValues,
  configFields: FieldDesc[],
  rowFields: FieldDesc[],
  stored: Record<string, unknown> | null = null,
): Record<string, unknown> {
  const config = buildConfig(values, configFields, rowFields);

  const body: Record<string, unknown> = { config };
  if (values.id?.trim()) body.id = values.id.trim();
  body[spec.kindField] = values.kind;
  applyRowFields(body, spec, values, rowFields, stored);

  // The advanced JSON pane may carry a limits block verbatim; typed limit
  // fields overlay it so the operator never has to hand-write JSON.
  let limits: Record<string, unknown> = {};
  if (values.configJson?.trim()) {
    try {
      const parsed = JSON.parse(values.configJson) as { limits?: unknown };
      if (parsed.limits != null && typeof parsed.limits === "object") {
        limits = { ...(parsed.limits as Record<string, unknown>) };
      }
    } catch {
      // Ignored here: an invalid blob surfaces on submit.
    }
  }
  const readNum = (key: string): number | null => {
    const raw = values.fields?.[key];
    if (typeof raw !== "string" || raw.trim() === "") return null;
    const n = Number(raw);
    return Number.isFinite(n) ? n : null;
  };
  const attempts = readNum("connection_attempts");
  if (attempts != null) {
    limits.max_retries = Math.max(0, Math.floor(attempts) - 1);
  }
  for (const key of [
    "max_concurrency",
    "request_timeout_seconds",
    "connect_timeout_seconds",
    "total_timeout_seconds",
    "retry_backoff_seconds",
    "retry_delay_seconds",
  ]) {
    const n = readNum(key);
    if (n != null) limits[key] = n;
  }
  delete limits.connection_attempts;

  if (spec.hasLimits || limits.max_concurrency != null) {
    // max_concurrency is required on every model-family provider row:
    // always emit a numeric value >= 1 so the create never 422s.
    if (limits.max_concurrency == null) limits.max_concurrency = 4;
    body.limits = limits;
  }
  return body;
}

// The models a field names. A stored model keeps the settings the field does
// not show.
function modelList(raw: unknown, stored: unknown): object[] {
  if (typeof raw !== "string") return [];
  const models = Array.isArray(stored)
    ? (stored as Array<{ name: string }>)
    : [];
  const known = new Map(models.map((m) => [m.name, m] as const));
  return raw
    .split(/[\n,]/)
    .map((s) => s.trim())
    .filter(Boolean)
    .map((name) => known.get(name) ?? { name });
}

// Populate the top-level body fields from the row_fields metadata and the
// form values: model lists become name objects, numbers coerce, booleans
// stay boolean, everything else emits the non-empty trimmed string.
function applyRowFields(
  body: Record<string, unknown>,
  spec: ProviderFormSpec,
  values: FormValues,
  rowFields: FieldDesc[],
  stored: Record<string, unknown> | null,
): void {
  const seen = new Set<string>();
  const emit = (field: FieldDesc) => {
    const raw = values.fields?.[field.key];
    seen.add(field.key);
    if (field.type === "model_list" || field.key === "models") {
      const models = modelList(raw, stored?.[field.key]);
      if (models.length > 0) body[field.key] = models;
      return;
    }
    if (typeof raw === "boolean") {
      body[field.key] = raw;
      return;
    }
    if (typeof raw === "string") {
      if (
        (field.type === "number" || field.type === "integer") &&
        raw.trim() !== ""
      ) {
        const n = Number(raw);
        if (Number.isFinite(n)) body[field.key] = n;
        return;
      }
      if (raw.trim() !== "") body[field.key] = raw.trim();
    }
  };
  for (const field of rowFields) emit(field);
  // The spec's fallback row fields: the models list and the speech
  // defaults ride on the top level even when _types names no field for
  // them.
  if (spec.hasModels && !seen.has("models")) {
    const models = modelList(values.fields?.models, stored?.models);
    if (models.length > 0) body.models = models;
  }
  if (spec.hasSpeechDefaults) {
    for (const key of ["default_model", "default_voice"]) {
      if (seen.has(key)) continue;
      const raw = values.fields?.[key];
      if (typeof raw === "string" && raw.trim() !== "") body[key] = raw.trim();
    }
  }
}

// The row-level keys the body may carry beyond config and limits.
const ROW_LEVEL_KEYS: Record<string, true> = {
  models: true,
  default_model: true,
  default_voice: true,
};
