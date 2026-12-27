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

const API = "API providers";
const AGENT = "Agent providers";
// Provider types the wizard offers. Only openresponses stays in the full
// provider form.
const WIZARD_TYPES = [
  { value: "openchat", label: "OpenAI-compatible (OpenChat)", group: API },
  { value: "ollama", label: "Ollama", group: API },
  { value: "anthropic", label: "Anthropic", group: API },
  { value: "gemini", label: "Google Gemini", group: API },
  { value: "openrouter", label: "OpenRouter", group: API },
  { value: "claude_code", label: "Claude Code", group: AGENT },
  { value: "codex", label: "Codex", group: AGENT },
  { value: "antigravity", label: "Antigravity", group: AGENT },
] as const;

type WizardType = (typeof WIZARD_TYPES)[number]["value"];

// An agent runtime is a program on primer's machine with a login of its own,
// so it takes no URL and no key.
const RUNTIME_PROGRAM: Partial<Record<WizardType, string>> = {
  claude_code: "claude",
  codex: "codex",
  antigravity: "agy",
};

const FLAVORS = [
  "openai",
  "lmstudio",
  "ollama",
  "vllm",
  "strata",
  "other",
] as const;

// Used when the provider reports no window. Shown, so the person can change it.
const FALLBACK_CONTEXT_WINDOW = 262144;

function needsUrl(type: WizardType): boolean {
  return type === "openchat" || type === "ollama";
}
function needsKey(type: WizardType): boolean {
  return type === "openrouter";
}
function showsKey(type: WizardType): boolean {
  return type !== "ollama" && !RUNTIME_PROGRAM[type];
}

function buildConfig(
  type: WizardType,
  fields: { url: string; apiKey: string; flavor: string; cliPath: string },
): Record<string, unknown> {
  const config: Record<string, unknown> = {};
  if (needsUrl(type)) config.url = fields.url.trim();
  if (showsKey(type) && fields.apiKey.trim())
    config.api_key = fields.apiKey.trim();
  if (type === "openchat") config.flavor = fields.flavor;
  // Only a runtime has the field, and a change of type empties it.
  if (fields.cliPath.trim()) config.binary_path = fields.cliPath.trim();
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
  const [cliPath, setCliPath] = useState("");
  const [discovered, setDiscovered] = useState<DiscoveredModelsResp["models"]>(
    [],
  );
  const [pickedModel, setPickedModel] = useState<string>("");
  const [typedWindow, setTypedWindow] = useState<string | null>(null);
  const [reasoning, setReasoning] = useState(MODEL_DEFAULT);
  const [savedProviderId, setSavedProviderId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // Step 2 waits for the saved provider: its form would say that no models or
  // window are reported, and Back could start a second question.
  const [asking, setAsking] = useState(false);
  const [error, setError] = useState<WizardError | null>(null);

  const program = RUNTIME_PROGRAM[type];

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

  // The list and the pick change together, so they cannot disagree.
  const showModels = useCallback(
    (models: DiscoveredModelsResp["models"]): void => {
      setDiscovered(models);
      setPickedModel(models[0]?.name ?? "");
    },
    [],
  );

  // Asks for a list of models; says why on the screen when none comes back.
  const askForModels = useCallback(
    async (title: string, ask: () => Promise<DiscoveredModelsResp>) => {
      try {
        const models = (await ask()).models ?? [];
        if (models.length > 0) return models;
        setError({
          title,
          detail: "The provider answered but listed no models.",
        });
      } catch (err) {
        fail(title, err);
      }
      return null;
    },
    [fail],
  );

  const askDraft = (config: Record<string, unknown>) =>
    askForModels("Model discovery failed", () =>
      apiPost<DiscoveredModelsResp>("/llm_providers/_discover_models", {
        provider: type,
        config,
      }),
    );

  const readSaved = useCallback(
    async (providerId: string): Promise<void> => {
      setAsking(true);
      const models = await askForModels(
        "Could not read that provider's models",
        () =>
          apiGet<DiscoveredModelsResp>(
            `/llm_providers/${encodeURIComponent(providerId)}/discovered_models`,
          ),
      );
      if (models) showModels(models);
      setAsking(false);
    },
    [askForModels, showModels],
  );

  // Resume: jump straight to step 2 for a provider that already has no
  // profile, probing its models once.
  const [resumed, setResumed] = useState(false);
  useEffect(() => {
    const pid = pendingProvider?.id ?? null;
    if (!resume.data || !pid || resumed) return;
    setResumed(true);
    setSavedProviderId(pid);
    setStep(2);
    void readSaved(pid);
  }, [resume.data, pendingProvider, resumed, readSaved]);

  // The form as a provider config, or null after saying what is missing.
  const draftConfig = (): Record<string, unknown> | null => {
    setError(null);
    const config = buildConfig(type, { url, apiKey, flavor, cliPath });
    if (needsUrl(type) && !config.url) {
      setError({ title: null, detail: "Enter the provider's URL first." });
    } else if (needsKey(type) && !config.api_key) {
      setError({ title: null, detail: "Enter the API key first." });
    } else {
      return config;
    }
    return null;
  };

  const checkModels = async (): Promise<void> => {
    const config = draftConfig();
    if (!config) return;
    setBusy(true);
    const models = await askDraft(config);
    if (models) showModels(models);
    setBusy(false);
  };

  const saveProviderAndContinue = async (): Promise<void> => {
    const config = draftConfig();
    if (!config) return;
    setBusy(true);
    const id = providerIdFor(type);
    try {
      // A runtime that cannot list its models cannot run, so it is asked
      // before it is saved. A model server may serve a name it does not list.
      const listed = program ? await askDraft(config) : null;
      if (program && !listed) return;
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
          config: {
            ...stored.config,
            // A blank CLI path means the program on PATH, also over a stored one.
            ...(program ? { binary_path: program } : {}),
            ...config,
          },
        });
      });
      setSavedProviderId(id);
      // A window typed for the last provider's model says nothing of this one.
      setTypedWindow(null);
      showModels(listed ?? []);
      setStep(2);
      // The saved row is asked, not the form: its stored key is redacted on
      // the wire, so the form cannot send it again.
      if (!listed) await readSaved(id);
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
      const body = {
        id: "default",
        description: "Default profile created by first-run setup.",
        provider_id: savedProviderId,
        model_name: pickedModel,
        context_length: contextLength,
        config: { reasoning: storedReasoning(reasoning) },
      };
      await apiPost("/model_profiles", body).catch(async (err: unknown) => {
        // 409: the name is taken. The profile of an earlier run is replaced. One
        // made by hand stays, and the server names this one.
        if (!(err instanceof ApiError) || err.status !== 409) throw err;
        const path = `/model_profiles/${body.id}`;
        const stored = await apiGet<{ description?: string }>(path);
        if (stored.description === body.description) await apiPut(path, body);
        else await apiPost("/model_profiles", { ...body, id: undefined });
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
              onValueChange={(v) => {
                setType(v as WizardType);
                setCliPath("");
                showModels([]);
              }}
              options={[...WIZARD_TYPES]}
              aria-label="Provider type"
            />
          </FormField>
          {program ? (
            <>
              <p className="text-[13px] text-text-secondary">
                Primer runs the <code className="font-mono">{program}</code>{" "}
                program on the machine it runs on, with the login that program
                already has, so there is no key to enter. Once setup is
                finished, everyone with an account on this primer can use that
                login's plan.
              </p>
              <FormField
                label="CLI path"
                help={`Leave it blank when ${program} is on that machine's PATH.`}
              >
                <Input
                  value={cliPath}
                  onChange={(e) => setCliPath(e.target.value)}
                  placeholder={program}
                />
              </FormField>
            </>
          ) : null}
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
      ) : asking ? (
        <p className="text-[13px] text-text-secondary">
          Asking the provider for its models.
        </p>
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
                : `This provider does not report it. Setup starts from ${FALLBACK_CONTEXT_WINDOW}, so enter the model's real size if that is different.`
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
