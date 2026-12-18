import { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import {
  Badge,
  Button,
  FormField,
  Input,
  Select,
  Sheet,
  Textarea,
} from "@/components/ui";
import { apiPost, readRefusal } from "@/api/client";
import { CapabilityBanner } from "../shared/CapabilityBanner";
import { FormSection } from "../shared/FormSection";
import { SecretRefInput } from "../shared/SecretRefInput";

// Per-tab descriptor the form needs to build a valid create/update body.
export interface ProviderFormSpec {
  /** Base list path, e.g. "/llm_providers". */
  basePath: string;
  /** The body field naming the provider backend: "provider" or "provider_type". */
  kindField: "provider" | "provider_type";
  /** Selectable provider backend values. */
  kinds: string[];
  /** Whether the row carries a `limits` block. */
  hasLimits: boolean;
  /** Whether the row carries a top-level `models` list. */
  hasModels: boolean;
  /** Whether the row carries default_model / default_voice. */
  hasSpeechDefaults: boolean;
  /** Whether a "Test & discover models" action is offered (LLM only). */
  supportsDiscover: boolean;
}

const schema = z.object({
  id: z.string().optional(),
  kind: z.string().min(1, "Pick a provider backend"),
  url: z.string().optional(),
  apiKey: z.string().optional(),
  models: z.string().optional(),
  defaultModel: z.string().optional(),
  defaultVoice: z.string().optional(),
  maxConcurrency: z.string().optional(),
  requestTimeout: z.string().optional(),
  configJson: z.string().optional(),
});

type FormValues = z.infer<typeof schema>;

export interface ProviderFormProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  spec: ProviderFormSpec;
  /** Existing row to edit, or null when creating. */
  row: Record<string, unknown> | null;
  onSubmit: (body: Record<string, unknown>) => Promise<void>;
}

// The ONE register/edit form for every provider backend: id, backend
// select, base URL + API key conveniences, limits, per-type defaults, and
// a raw JSON fallback for backend-specific options. A refusal renders
// inline and the operator's input is preserved (nothing is dismissed).
export function ProviderForm({
  open,
  onOpenChange,
  spec,
  row,
  onSubmit,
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

  // Populate defaults when the sheet opens for create or edit.
  useEffect(() => {
    if (!open) return;
    setServerError(null);
    if (row) {
      const config = (row.config ?? {}) as Record<string, unknown>;
      form.reset({
        id: typeof row.id === "string" ? row.id : "",
        kind: String(row[spec.kindField] ?? ""),
        url: typeof config.url === "string" ? config.url : "",
        apiKey: typeof config.api_key === "string" ? config.api_key : "",
        models: Array.isArray(row.models)
          ? (row.models as Array<{ name?: string }>)
              .map((m) => m.name ?? "")
              .join(", ")
          : "",
        defaultModel:
          typeof row.default_model === "string" ? row.default_model : "",
        defaultVoice:
          typeof row.default_voice === "string" ? row.default_voice : "",
        maxConcurrency:
          row.limits &&
          typeof (row.limits as { max_concurrency?: unknown })
            .max_concurrency === "number"
            ? String(
                (row.limits as { max_concurrency: number }).max_concurrency,
              )
            : "",
        requestTimeout:
          row.limits &&
          (row.limits as { request_timeout_seconds?: unknown })
            .request_timeout_seconds != null
            ? String(
                (row.limits as { request_timeout_seconds: number })
                  .request_timeout_seconds,
              )
            : "",
        configJson: JSON.stringify(config, null, 2),
      });
    } else {
      form.reset({ kind: spec.kinds[0] ?? "" });
    }
  }, [open, row, form, spec]);

  const selectedKind = form.watch("kind");

  // Test & discover: probe the draft connection for its model inventory.
  const discover = async () => {
    setDiscoverError(null);
    setDiscovered(null);
    setDiscoverBusy(true);
    try {
      const values = form.getValues();
      const resp = await apiPost<{ models: Array<{ name: string }> }>(
        "/llm_providers/_discover_models",
        { provider: values.kind, config: buildConfig(values) },
      );
      setDiscovered(resp.models.map((m) => m.name));
    } catch (err) {
      setDiscoverError(readRefusal(err).message);
    } finally {
      setDiscoverBusy(false);
    }
  };

  const submit = form.handleSubmit(async (values) => {
    setServerError(null);
    setBusy(true);
    try {
      await onSubmit(buildBody(spec, values));
      onOpenChange(false);
    } catch (err) {
      setServerError(readRefusal(err).message);
    } finally {
      setBusy(false);
    }
  });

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
              options={spec.kinds.map((k) => ({ value: k, label: k }))}
              value={selectedKind}
              onValueChange={(v) =>
                form.setValue("kind", v, { shouldValidate: true })
              }
              placeholder="Select a backend"
              aria-label="Provider backend"
            />
          </FormField>
          {spec.hasModels ? (
            <FormField label="Models" help="Comma-separated model names.">
              <Input
                placeholder="model-a, model-b"
                {...form.register("models")}
              />
            </FormField>
          ) : null}
          {spec.hasSpeechDefaults ? (
            <FormField label="Default model">
              <Input {...form.register("defaultModel")} />
            </FormField>
          ) : null}
          {spec.hasSpeechDefaults ? (
            <FormField label="Default voice">
              <Input {...form.register("defaultVoice")} />
            </FormField>
          ) : null}
        </FormSection>
        <FormSection
          title="Connection"
          description="How the platform reaches this backend."
        >
          <FormField
            label="Base URL"
            help="For backends that connect over HTTP."
          >
            <Input placeholder="http://..." {...form.register("url")} />
          </FormField>
          <FormField
            label="API key"
            help="May be a $&#123;secret:NAME&#125; reference."
          >
            <SecretRefInput
              aria-label="API key"
              value={form.watch("apiKey") ?? ""}
              onChange={(v) =>
                form.setValue("apiKey", v, { shouldValidate: true })
              }
            />
          </FormField>
        </FormSection>
        {spec.hasLimits ? (
          <FormSection title="Limits & Timeouts">
            <FormField label="Max concurrency">
              <Input type="number" {...form.register("maxConcurrency")} />
            </FormField>
            <FormField label="Request timeout (s)">
              <Input type="number" {...form.register("requestTimeout")} />
            </FormField>
          </FormSection>
        ) : null}
        <FormSection
          title="Advanced Options"
          description="Backend-specific JSON merged over the fields above."
        >
          <FormField
            label="Backend-specific options (JSON)"
            error={form.formState.errors.configJson?.message}
          >
            <Textarea
              rows={6}
              className="font-mono text-[13px]"
              {...form.register("configJson")}
            />
          </FormField>
          {spec.supportsDiscover ? (
            <div className="flex flex-col gap-2">
              <div>
                <Button
                  variant="secondary"
                  size="sm"
                  busy={discoverBusy}
                  onClick={discover}
                >
                  Test &amp; discover models
                </Button>
              </div>
              {discoverError ? (
                <p role="alert" className="text-[13px] text-danger">
                  {discoverError}
                </p>
              ) : null}
              {discovered ? (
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
        </FormSection>
        {serverError ? (
          <p role="alert" className="text-[13px] text-danger">
            {serverError}
          </p>
        ) : null}
      </form>
    </Sheet>
  );
}

// Build the config object: parsed JSON first, then the URL/API-key fields
// overlay it.
function buildConfig(values: FormValues): Record<string, unknown> {
  let config: Record<string, unknown> = {};
  if (values.configJson?.trim()) {
    config = JSON.parse(values.configJson) as Record<string, unknown>;
  }
  if (values.url?.trim()) config.url = values.url.trim();
  if (values.apiKey?.trim()) config.api_key = values.apiKey.trim();
  return config;
}

// Build the create/update body from the form values, per tab spec.
function buildBody(
  spec: ProviderFormSpec,
  values: FormValues,
): Record<string, unknown> {
  const config = buildConfig(values);

  const body: Record<string, unknown> = { config };
  if (values.id?.trim()) body.id = values.id.trim();
  body[spec.kindField] = values.kind;

  if (spec.hasModels) {
    body.models = (values.models ?? "")
      .split(",")
      .map((m) => m.trim())
      .filter(Boolean)
      .map((name) => ({ name }));
  }
  if (spec.hasSpeechDefaults) {
    if (values.defaultModel?.trim())
      body.default_model = values.defaultModel.trim();
    if (values.defaultVoice?.trim())
      body.default_voice = values.defaultVoice.trim();
  }
  if (spec.hasLimits) {
    const limits: Record<string, unknown> = {};
    if (values.maxConcurrency?.trim())
      limits.max_concurrency = Number(values.maxConcurrency);
    if (values.requestTimeout?.trim())
      limits.request_timeout_seconds = Number(values.requestTimeout);
    if (Object.keys(limits).length > 0) body.limits = limits;
  }
  return body;
}
