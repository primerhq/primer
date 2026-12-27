import { useQuery } from "@tanstack/react-query";
import { useCallback, useEffect, useState } from "react";
import { ApiError, apiGet, apiPost, apiPut, readRefusal } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import {
  Banner,
  Button,
  FormField,
  Input,
  Select,
  Skeleton,
} from "@/components/ui";
import type {
  DiscoveredModelsResp,
  LLMProvider,
  ModelProfile,
  PageResp,
} from "@/api/types";
import {
  MODEL_DEFAULT,
  REASONING_OPTIONS,
  storedReasoning,
} from "@/lib/reasoning";
import { AuthCard } from "./AuthScreens";

// Provider types the wizard offers, with the fields each one needs. The
// rest (claude_code, codex, antigravity, openresponses) stay in the
// classic console's full provider form; this wizard covers the common
// first-run paths.
const WIZARD_TYPES = [
  { value: "openchat", label: "OpenAI-compatible (OpenChat)" },
  { value: "ollama", label: "Ollama" },
  { value: "anthropic", label: "Anthropic" },
  { value: "gemini", label: "Google Gemini" },
  { value: "openrouter", label: "OpenRouter" },
] as const;

type WizardType = (typeof WIZARD_TYPES)[number]["value"];

const FLAVORS = [
  "openai",
  "lmstudio",
  "ollama",
  "vllm",
  "strata",
  "other",
] as const;

// Used when the provider reports no window. Shown, so the person can change it.
const FALLBACK_CONTEXT_WINDOW = 32000;

function needsUrl(type: WizardType): boolean {
  return type === "openchat" || type === "ollama";
}
function needsKey(type: WizardType): boolean {
  return type === "openrouter";
}
function showsKey(type: WizardType): boolean {
  return type !== "ollama";
}

function buildConfig(
  type: WizardType,
  fields: { url: string; apiKey: string; flavor: string },
): Record<string, unknown> {
  const config: Record<string, unknown> = {};
  if (needsUrl(type)) config.url = fields.url.trim();
  if (showsKey(type) && fields.apiKey.trim())
    config.api_key = fields.apiKey.trim();
  if (type === "openchat") config.flavor = fields.flavor;
  return config;
}

// The provider id the wizard uses: stable per type, so a rerun reuses the
// row instead of stacking duplicates (parity: legacy SW_providerId).
function providerIdFor(type: WizardType): string {
  return `llm-${type}`;
}

interface WizardError {
  title: string | null;
  detail: string;
}

interface SetupWizardProps {
  onComplete: () => void;
  // "Skip to console": walk into the shell with setup unfinished.
  // Defaults to onComplete when the caller has no separate skip path.
  onSkip?: () => void;
}

export function SetupWizard(props: SetupWizardProps) {
  return (
    <AuthCard
      maxWidth="440px"
      heading="Finish setting up this installation"
      guidance="Two short steps stand between you and the console."
    >
      <SetupWizardContent {...props} />
    </AuthCard>
  );
}

function SetupWizardContent({ onComplete, onSkip }: SetupWizardProps) {
  // Where the install stands: providers and profiles are facts about the
  // server, so the wizard re-enters at whichever step is still missing.
  const resume = useQuery({
    queryKey: [...queryKeys.providers, queryKeys.profiles],
    queryFn: async ({ signal }) => {
      const [providers, profiles] = await Promise.all([
        apiGet<PageResp<LLMProvider>>("/llm_providers?limit=50", { signal }),
        apiGet<PageResp<ModelProfile>>("/model_profiles?limit=50", { signal }),
      ]);
      return {
        providers: providers.items ?? [],
        profiles: profiles.items ?? [],
      };
    },
  });

  const [step, setStep] = useState<1 | 2>(1);
  const [type, setType] = useState<WizardType>("openchat");
  const [url, setUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [flavor, setFlavor] = useState<string>("openai");
  const [discovered, setDiscovered] = useState<
    Array<{ name: string; context_length?: number | null }>
  >([]);
  const [pickedModel, setPickedModel] = useState<string>("");
  const [typedWindow, setTypedWindow] = useState<string | null>(null);
  const [reasoning, setReasoning] = useState(MODEL_DEFAULT);
  const [savedProviderId, setSavedProviderId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<WizardError | null>(null);

  // The window follows the picked model until the person types one.
  const reportedWindow = discovered.find(
    (m) => m.name === pickedModel,
  )?.context_length;
  const contextWindow =
    typedWindow ?? String(reportedWindow || FALLBACK_CONTEXT_WINDOW);

  // A saved provider with no profile yet: the wizard resumes at step 2.
  const pendingProvider =
    resume.data?.providers.find(
      (p) => !resume.data.profiles.some((pr) => pr.provider_id === p.id),
    ) ?? null;

  const fail = useCallback((title: string, err: unknown): void => {
    setError({ title, detail: readRefusal(err).message });
  }, []);

  const probeSaved = useCallback(async (providerId: string): Promise<void> => {
    const probe = await apiGet<DiscoveredModelsResp>(
      `/llm_providers/${encodeURIComponent(providerId)}/discovered_models`,
    );
    const models = probe.models ?? [];
    if (models.length === 0) {
      throw new Error("that provider answered but listed no models");
    }
    setDiscovered(models);
    setPickedModel(models[0]?.name ?? "");
  }, []);

  // Resume: jump straight to step 2 for a provider that already has no
  // profile, probing its models once.
  const [resumed, setResumed] = useState(false);
  useEffect(() => {
    const pid = pendingProvider?.id ?? null;
    if (!resume.data || !pid || resumed) return;
    setResumed(true);
    setSavedProviderId(pid);
    setStep(2);
    void probeSaved(pid).catch((err: unknown) =>
      fail("Could not read that provider's models", err),
    );
  }, [resume.data, pendingProvider, resumed, probeSaved, fail]);

  const checkModels = async (): Promise<void> => {
    setError(null);
    const config = buildConfig(type, { url, apiKey, flavor });
    if (needsUrl(type) && !config.url) {
      setError({ title: null, detail: "Enter the provider's URL first." });
      return;
    }
    if (needsKey(type) && !config.api_key) {
      setError({ title: null, detail: "Enter the API key first." });
      return;
    }
    setBusy(true);
    try {
      const resp = await apiPost<DiscoveredModelsResp>(
        "/llm_providers/_discover_models",
        { provider: type, config },
      );
      const models = resp.models ?? [];
      if (models.length === 0) {
        setError({
          title: null,
          detail: "The provider answered but listed no models.",
        });
      } else {
        setDiscovered(models);
      }
    } catch (err) {
      fail("Model discovery failed", err);
    } finally {
      setBusy(false);
    }
  };

  const saveProviderAndContinue = async (): Promise<void> => {
    setError(null);
    const config = buildConfig(type, { url, apiKey, flavor });
    if (needsUrl(type) && !config.url) {
      setError({ title: null, detail: "Enter the provider's URL first." });
      return;
    }
    if (needsKey(type) && !config.api_key) {
      setError({ title: null, detail: "Enter the API key first." });
      return;
    }
    setBusy(true);
    const id = providerIdFor(type);
    try {
      const body = {
        id,
        provider: type,
        config,
        limits: { max_concurrency: 4 },
      };
      await apiPost("/llm_providers", body).catch(async (err: unknown) => {
        // 409: the row exists from an earlier run. A PUT replaces it whole, so
        // a key left blank here and the limits come from the stored row.
        if (!(err instanceof ApiError) || err.status !== 409) throw err;
        const path = `/llm_providers/${encodeURIComponent(id)}`;
        const stored = await apiGet<{ config?: object }>(path);
        await apiPut(path, {
          ...body,
          ...stored,
          config: { ...stored.config, ...config },
        });
      });
      setSavedProviderId(id);
      // A window typed for the last provider's model says nothing of this one.
      setTypedWindow(null);
      setStep(2);
      // The saved provider is probed live (a stored row's secret is
      // redacted on the wire, so the draft probe cannot re-authenticate).
      // A failed probe falls back to whatever step 1 discovered.
      await probeSaved(id).catch(() => undefined);
    } catch (err) {
      fail("Could not save the provider", err);
    } finally {
      setBusy(false);
    }
  };

  const createProfileAndSeed = async (): Promise<void> => {
    setError(null);
    if (!savedProviderId || !pickedModel) return;
    const contextLength = Number(contextWindow);
    if (!Number.isInteger(contextLength) || contextLength <= 0) {
      setError({
        title: null,
        detail: "Enter the context window as a whole number above 0.",
      });
      return;
    }
    setBusy(true);
    try {
      await apiPost("/model_profiles", {
        description: "Default profile created by first-run setup.",
        provider_id: savedProviderId,
        model_name: pickedModel,
        context_length: contextLength,
        config: { reasoning: storedReasoning(reasoning) },
      }).catch((err: unknown) => {
        // 409: the profile exists from an earlier run; that is success.
        if (!(err instanceof ApiError) || err.status !== 409) throw err;
      });
      await apiPost("/setup/seed");
      onComplete();
    } catch (err) {
      fail("Could not finish setup", err);
    } finally {
      setBusy(false);
    }
  };

  if (resume.isLoading) {
    return (
      <section
        aria-label="Checking this installation"
        className="flex flex-col gap-3"
      >
        <Skeleton className="h-5 w-40" />
        <Skeleton className="h-24 w-full" />
        <Skeleton className="h-9 w-32" />
      </section>
    );
  }

  const modelOptions = discovered.map((m) => ({
    value: m.name,
    label: m.name,
  }));

  return (
    <div className="flex flex-col gap-4">
      <p className="text-[13px] font-medium text-text-secondary">
        Step {step} of 2
        {step === 1
          ? " - connect a language model provider"
          : " - pick the default model and seed the installation"}
      </p>

      {error ? (
        <Banner tone="danger" title={error.title ?? undefined}>
          {error.detail}
        </Banner>
      ) : null}

      {step === 1 ? (
        <div className="flex flex-col gap-4">
          <FormField label="Provider type" required>
            <Select
              value={type}
              onValueChange={(v) => setType(v as WizardType)}
              options={[...WIZARD_TYPES]}
              aria-label="Provider type"
            />
          </FormField>
          {needsUrl(type) ? (
            <FormField
              label="URL"
              required
              help="Where the provider's API lives."
            >
              <Input
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                placeholder="http://localhost:8080/v1"
              />
            </FormField>
          ) : null}
          {showsKey(type) ? (
            <FormField
              label="API key"
              required={needsKey(type)}
              help={
                needsKey(type)
                  ? undefined
                  : "Optional for a local or proxy endpoint."
              }
            >
              <Input
                type="password"
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                placeholder="sk-..."
              />
            </FormField>
          ) : null}
          {type === "openchat" ? (
            <FormField
              label="API flavor"
              required
              help="The program that serves the models, also when a gateway sits in front of it. Choose vllm for a vLLM server. It decides how reasoning is switched on and off."
            >
              <Select
                value={flavor}
                onValueChange={setFlavor}
                options={FLAVORS.map((f) => ({ value: f, label: f }))}
                aria-label="API flavor"
              />
            </FormField>
          ) : null}
          <div className="flex flex-wrap gap-2">
            <Button variant="secondary" busy={busy} onClick={checkModels}>
              Check models
            </Button>
            <Button
              variant="primary"
              busy={busy}
              onClick={saveProviderAndContinue}
            >
              Save and continue
            </Button>
          </div>
          {discovered.length > 0 ? (
            <p className="text-[13px] text-text-secondary">
              Found {discovered.length} model
              {discovered.length === 1 ? "" : "s"} on this provider.
            </p>
          ) : null}
        </div>
      ) : (
        <div className="flex flex-col gap-4">
          {discovered.length > 0 ? (
            <FormField label="Model" required>
              <Select
                value={pickedModel}
                onValueChange={setPickedModel}
                options={modelOptions}
                aria-label="Model"
              />
            </FormField>
          ) : (
            <FormField
              label="Model"
              required
              help="No models were discovered; type the model name."
            >
              <Input
                value={pickedModel}
                onChange={(e) => setPickedModel(e.target.value)}
                placeholder="model name"
              />
            </FormField>
          )}
          <FormField
            label="Context window"
            required
            help={
              reportedWindow
                ? "The most tokens the model accepts in a request."
                : `This provider does not report it. Enter the model's real size, ${FALLBACK_CONTEXT_WINDOW} is a careful start.`
            }
          >
            <Input
              type="number"
              min={1}
              value={contextWindow}
              onChange={(e) => setTypedWindow(e.target.value)}
            />
          </FormField>
          <FormField
            label="Reasoning"
            help="How much the model thinks before it answers. Model default leaves that to the model."
          >
            <Select
              value={reasoning}
              onValueChange={setReasoning}
              options={REASONING_OPTIONS}
              aria-label="Reasoning"
            />
          </FormField>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="primary"
              busy={busy}
              onClick={createProfileAndSeed}
            >
              Create profile and finish
            </Button>
            <Button variant="ghost" onClick={() => setStep(1)}>
              Back
            </Button>
          </div>
        </div>
      )}

      <div className="border-t border-border-subtle pt-3">
        <Button variant="ghost" size="sm" onClick={onSkip ?? onComplete}>
          Skip to console
        </Button>
      </div>
    </div>
  );
}
