/* global React, Btn, Banner, Icon, PR_fetchAllPages */
// First-run bootstrap wizard (S5 spec section 3).
//
// Two steps and nothing more: one LLM provider, one default model profile.
// Everything else about this install is configured conversationally with the
// operator afterwards.
//
// SetupWizardSteps is the EMBEDDABLE sequence: props only, no shell, no
// routes, no address-bar access, so the S8 studio can host it unchanged.
// SetupWizardGate is the console host that supplies the auth-shell chrome and
// owns the reload. It takes onDone only and renders NO children: AuthGate owns
// the branch that decides between this gate and the app, so nothing may wrap
// the console inside SetupWizardGate. SetupWaitingScreen is what non-admins see
// while an admin finishes setup. SetupWaitingScreen takes onDone (the host's
// reload) and owns the slow re-read of the auth status that its words promise:
// the gate's own read is one-shot, so without it the screen would sit until
// a manual reload (audit G13, finding G13-07).

// How long the waiting screen waits between re-reads of the auth status while
// setup is incomplete: slow on purpose (the admin is mid-setup, not flaky).
const AUTH_SETUP_WAIT_MS = 15000;

// urlHint is the example under Base URL (a type that takes no URL has none); needsKey marks the hosted providers, which cannot be
// used without a key, where a self-hosted server may run without one (admin review ADM-03, ADM-05).
const SETUP_PROVIDER_TYPES = [
  { id: "openchat", label: "OpenAI-compatible (chat completions)", needsUrl: true, urlHint: "https://api.openai.com/v1", needsKey: false },
  { id: "openresponses", label: "OpenAI-compatible (responses)", needsUrl: true, urlHint: "https://api.openai.com/v1", needsKey: false },
  { id: "ollama", label: "Ollama", needsUrl: true, urlHint: "http://localhost:11434", needsKey: false },
  { id: "anthropic", label: "Anthropic", needsUrl: false, urlHint: "", needsKey: true },
  { id: "gemini", label: "Gemini", needsUrl: false, urlHint: "", needsKey: true },
  { id: "openrouter", label: "OpenRouter", needsUrl: false, urlHint: "", needsKey: true },
];

function _setupDraftConfig(type, url, apiKey) {
  const spec = SETUP_PROVIDER_TYPES.find((t) => t.id === type);
  const config = {};
  if (spec && spec.needsUrl && url) config.url = url;
  if (apiKey) config.api_key = apiKey;
  return config;
}

// ---- resume helpers: which step is a fact about the SERVER, not about React state ------------------------------------------------
//
// Step 1 saves the provider row (id "llm-<type>") before step 2 exists, and the setup gate sends the operator back into this wizard
// for as long as the model profile is missing. So a reload, a second tab or an abandoned run all arrive with the provider already
// saved. The helpers below (JSX-free, run for real in tests/ui/test_setup_wizard.py) decide where the wizard starts from what is
// saved, and make both saves idempotent, so the wizard has no state it cannot re-enter (console review 2026-10-08, C-001).

function SW_providerId(type) {
  return "llm-" + type;
}

// What the wizard should show on entry, from the saved providers and model profiles.
//   no provider                          -> step 1
//   a provider with no profile           -> step 2 for that provider (the profile is what is left to do)
//   every provider already has a profile -> step 1 prefilled with the first one: the gate re-entered because it no longer
//                                           answers, and the operator must be able to correct it, not be told it exists
function SW_resumePlan(providers, profiles) {
  var provs = providers || [];
  if (!provs.length) return { step: 1 };
  var covered = {};
  (profiles || []).forEach(function (pr) { covered[pr.provider_id] = true; });
  var pending = provs.filter(function (pv) { return !covered[pv.id]; });
  if (pending.length) return { step: 2, providerId: pending[0].id };
  var first = provs[0];
  return { step: 1, prefill: { type: first.provider, url: (first.config && first.config.url) || "", providerId: first.id } };
}

// The update body for a provider whose row already exists. PUT is a full replace and a deliberately blanked optional secret CLEARS
// the stored credential (only a mask-shaped echo is kept), but this form never shows a stored key, so a blank field means "I did
// not touch it", not "remove it": carry the served mask of the stored key and the server restores the real one. A key the operator
// typed wins; a row with no key stays without one.
function SW_keepStoredKey(body, stored) {
  var draft = body && body.config ? body.config.api_key : undefined;
  var served = stored && stored.config ? stored.config.api_key : null;
  if (typeof draft === "string" && draft.trim() !== "") return body;
  if (!served) return body;
  return Object.assign({}, body, { config: Object.assign({}, body.config, { api_key: served }) });
}

// Create the provider, or update it when the id is already there (a 409 is the row from an earlier run or an earlier step 1).
function SW_saveProvider(apiFetch, body) {
  return apiFetch("POST", "/llm_providers", body, {}).catch(function (err) {
    if (!(err && err.status === 409)) throw err;
    var path = "/llm_providers/" + encodeURIComponent(body.id);
    // Always read the stored row: a PUT is a full replace, so the update is the stored row with what the wizard shows laid over it, and the wizard's
    // own defaults (limits) are NOT sent (GU-16: they put a tuned max_concurrency and every other field back to defaults). A failed read stops
    // the update: a blind PUT could erase the key.
    return apiFetch("GET", path, null, {}).then(function (row) {
      var update = Object.assign({}, body);
      delete update.limits;
      var merged = typeof PC_mergeKeep === "function" ? PC_mergeKeep(row, update) : update;
      return apiFetch("PUT", path, SW_keepStoredKey(merged, row), {});
    });
  });
}

// Create the profile; one that already exists is the retry of a request whose answer was lost, which is success.
function SW_saveProfile(apiFetch, body) {
  return apiFetch("POST", "/model_profiles", body, {}).catch(function (err) {
    if (err && err.status === 409) return { exists: true };
    throw err;
  });
}

// The plan with what step 2 needs. The model list comes from a live probe of the SAVED provider: its secret is redacted on the wire,
// so replaying the stored row to the draft probe could not authenticate. A saved provider that does not answer sends the operator
// to step 1, prefilled, with a notice that says which one and why. The same probe tells the operator why the gate sent them here
// when every provider already has its profile. Never blocks the wizard: any failure reading the state is "start at step 1".
// Every provider and every profile, every page of each (PR_fetchAllPages): a provider past the 200th still finds its profile.
function SW_loadResume(apiFetch) {
  return Promise.all([
    PR_fetchAllPages("/llm_providers", { apiFetch: apiFetch }),
    PR_fetchAllPages("/model_profiles", { apiFetch: apiFetch }),
  ]).then(function (res) {
    var providers = (res[0] && res[0].items) || [];
    var plan = SW_resumePlan(providers, (res[1] && res[1].items) || []);
    if (!plan.providerId && !plan.prefill) return plan;
    var id = plan.providerId || plan.prefill.providerId;
    var row = providers.filter(function (pv) { return pv.id === id; })[0];
    var prefill = plan.prefill || { type: row.provider, url: (row.config && row.config.url) || "", providerId: row.id };
    var edit = " Check its details and connect again to update it.";
    return apiFetch("GET", "/llm_providers/" + encodeURIComponent(id) + "/discovered_models", null, {}).then(
      function (probe) {
        var models = SW_modelList(probe);
        if (plan.step === 2) {
          if (models.length) return { step: 2, providerId: id, models: models };
          return { step: 1, prefill: prefill, notice: "The saved provider " + id + " answered but listed no models." + edit };
        }
        return plan;
      },
      function (err) {
        // The probe error of a saved provider can carry its Base URL's credentials (httpx echoes the URL): clean it like every other failure.
        var why = SW_tidy((err && (err.detail || err.message)) || "") || "no reason given";
        return { step: 1, prefill: prefill, notice: "The saved provider " + id + " did not answer: " + why + "." + edit };
      }
    );
  }).catch(function () { return { step: 1 }; });
}

// ---- what the operator is told when step 1 cannot go on (admin review ADM-02, ADM-03, ADM-05) -----------------------------------------
//
// POST /llm_providers/_discover_models answers EVERY failure with a 400 and a plain-text detail, so only the text tells a draft the
// provider model rejected ("Draft provider failed validation: ..." or "invalid <X> config: ...", pydantic's dump) from the upstream's
// own failure ("<X> probe failed: ...", "<X> discover failed: HTTP n ...", "<X> discover network error: ..."). The class is read from
// that text here, in one place, and tests/ui/test_setup_wizard_failures.py feeds it the REAL backend's wording, so a change there turns
// that file red instead of quietly returning the wizard to one generic title.

function SW_typeSpec(type) {
  return SETUP_PROVIDER_TYPES.filter(function (t) { return t.id === type; })[0] || null;
}

// The example under Base URL for the selected type ("" for a type that takes none).
function SW_urlHint(type) {
  var spec = SW_typeSpec(type);
  return spec && spec.needsUrl ? spec.urlHint : "";
}

// The API key placeholder: a hosted provider cannot be used without one, a self-hosted server may run without.
function SW_keyHint(type) {
  var spec = SW_typeSpec(type);
  return spec && spec.needsKey ? "required for this provider" : "leave blank for unauthenticated servers";
}

// What pressing Connect with a required field empty says, or null. The button is not disabled for it: a disabled button never says why.
function SW_missingField(type, url, apiKey) {
  var spec = SW_typeSpec(type);
  if (!spec) return null;
  if (spec.needsUrl && !String(url || "").trim()) {
    return { field: "url", title: "Enter the server's address", message: "A full URL, for example " + spec.urlHint };
  }
  if (spec.needsKey && !String(apiKey || "").trim()) {
    return { field: "apiKey", title: "Enter the API key", message: "Paste the key from the provider's dashboard." };
  }
  return null;
}

// A backend detail without the links, pydantic's "[type=..., input_value=..., input_type=...]" noise (which also echoes the input) and
// the credentials of any URL in it: a Base URL such as http://user:pass@host/v1 comes back in httpx's error message, and a secret must not
// be printed into a banner. The userinfo runs to the LAST "@" before the first "/", because a password may contain one, and it may contain an
// apostrophe too (RFC 3986 allows it, pydantic's HttpUrl accepts it unencoded and httpx keeps it raw in its error), so the class does not stop at
// one; only a space, a slash or a double quote ends it.
function SW_tidy(text) {
  return String(text || "")
    .replace(/(\b[a-z][a-z0-9+.-]*:\/\/)[^\/\s"]*@/gi, "$1")
    .replace(/([?&](?:key|api_key|apikey|api-key|token|access_token|refresh_token|id_token|client_secret|secret|password)=)[^&#\s'"<>\\]+/gi, "$1[REDACTED]")
    .replace(/(\bBearer\s+)[A-Za-z0-9._~+/=-]+/gi, "$1[REDACTED]")
    .replace(/(\bpassword\s*=\s*)[^\s'";,&]+/gi, "$1[REDACTED]")
    .replace(/\s*For further information visit \S+/g, "")
    .replace(/\s*For more information check: \S+/g, "")
    .replace(/\s*\[type=[^\n]*?input_type=[^\]\n]*\]/g, "")
    .trim();
}

// The text of an error shown on the gate: what the console always showed (the error's message, or the error itself as text), cleaned.
function SW_errorText(err) {
  return SW_tidy(err && err.message ? err.message : String(err));
}

// pydantic's "<loc>\n  <reason>" pairs from a validation dump: [{loc, reason}].
function SW_validationFields(text) {
  var tidy = SW_tidy(text);
  var re = /\n(\S+)\n[ \t]+([^\n]+)/g;
  var out = [];
  var m;
  while ((m = re.exec(tidy))) out.push({ loc: m[1], reason: m[2].trim() });
  return out;
}

// The HTTP status a backend detail reports, or "" when it names none. Each wording is read where the backend puts it, so a status quoted in
// the SERVER'S words (a body, a proxy's page) cannot replace the real one: the hosted providers say "<X> discover failed: HTTP n ..." at the
// START of the message, so that is read first and only there (a hosted-looking phrase quoted mid-text, or a body that ends in "(status code:
// n)", is not theirs); ollama's message ends in "(status code: n)" after the server's words, so that suffix comes next; Gemini's key message
// says "(HTTP n)"; and httpx says "Client error 'n Reason' for url ..." (or Server or Redirect). tests/ui/test_setup_wizard_failures.py feeds
// it each wording.
function SW_httpStatus(raw) {
  var m = /^\w+ discover failed:\s+HTTP\s+(\d{3})\b/.exec(raw)
    || /\(status code:\s*(\d{3})\)\s*$/.exec(raw)
    || /\(HTTP\s+(\d{3})\)/.exec(raw)
    || /\b(?:Client|Server|Redirect) error '(\d{3}) [A-Za-z ]+'/.exec(raw);
  return m ? m[1] : "";
}

// {title, detail, field, message} for a failed probe: the title says what failed; a problem with one input is shown under that input
// (field "url" | "apiKey", with its message) instead of in a banner; anything else keeps its tidied detail in the banner. apiKey is the
// key that was SENT: a 401 or 403 with none is a missing key, not a rejected one.
function SW_probeFailure(err, type, apiKey) {
  var raw = String((err && (err.detail || err.message)) || "").trim();
  if (/^(Draft provider failed validation|invalid [\w ]+ config):/i.test(raw)) {
    var fields = SW_validationFields(raw);
    var urlProblem = fields.filter(function (f) { return /(^|\.)url$/.test(f.loc); })[0];
    var keyProblem = fields.filter(function (f) { return /(^|\.)api_key$/.test(f.loc); })[0];
    if (urlProblem) {
      var missing = /Field required/i.test(urlProblem.reason);
      var example = SW_urlHint(type);
      return {
        field: "url", detail: "",
        title: missing ? "Enter the server's address" : "That address is not valid",
        message: example ? "A full URL, for example " + example : "A full URL, starting with http:// or https://",
      };
    }
    if (keyProblem) {
      return { field: "apiKey", detail: "", title: "Enter the API key", message: "Paste the key from the provider's dashboard." };
    }
    return {
      field: null, message: "", title: "Those settings are not valid",
      detail: fields.length
        ? fields.map(function (f) { return f.loc + ": " + f.reason; }).join("; ")
        : SW_tidy(raw.replace(/^[^:]+:\s*/, "")),
    };
  }
  // The HTTP status comes first: a body that merely CONTAINS "unauthorized" or "forbidden" (a 404 page, a 500 trace) is not a key problem.
  // The words only count when there is no status at all, and only as whole words.
  var code = SW_httpStatus(raw);
  var denied = code === "401" || code === "403" ||
    (!code && /\b(?:unauthori[sz]ed|forbidden)\b|\bkey invalid\b/i.test(raw));
  if (denied) {
    // A server that wants a key, reached without one (the self-hosted types may run without), is a MISSING key, shown under the field.
    if (!String(apiKey || "").trim()) {
      return {
        field: "apiKey", title: "This provider needs an API key", detail: SW_tidy(raw),
        message: "The server refused a request that carried no key. Paste the key it expects.",
      };
    }
    // The server's own words follow the advice: a proxy or WAF that answers 403 is not necessarily talking about the key.
    return { field: null, message: "", title: "The provider rejected the API key", detail: ("Check the key and connect again. " + SW_tidy(raw)).trim() };
  }
  if (code) {
    // The /v1 hint is for a type whose Base URL ends in /v1 (the OpenAI-compatible ones): not Ollama, not a hosted provider with no Base URL.
    var more = code === "404" && /\/v1$/.test(SW_urlHint(type))
      ? " Check the Base URL: an OpenAI-compatible server usually answers at an address ending in /v1."
      : "";
    return { field: null, message: "", title: "The provider answered with an error", detail: SW_tidy(raw) + more };
  }
  return { field: null, message: "", title: "Could not reach that provider", detail: SW_tidy(raw) };
}

// ---- the agent-runtime path of step 1 -------------------------------------------------------------------------------
//
// An agent runtime (claude_code, codex; AGENT_RUNTIME_TYPES in
// primer/model/providers/llm.py) is an LLM provider row that runs the operator's
// own logged-in CLI. It carries no credential, so its step-1 fields are the CLI's
// own (binary_path, codex_home for Codex, pass_env), and the model discovery IS
// the live host check (primer/api/routers/providers.py): the probe answers the
// CLI's aliases / served models only when it is installed, meets the minimum and
// is logged in, and refuses with a plain-word 400 naming what is missing. These
// are JSX-free, run for real in tests/ui, and reuse SW_tidy for the reason text.

// The two runtimes the wizard can seed the install on.
function SW_runtimeTypes() {
  return [
    { id: "claude_code", label: "Claude Code" },
    { id: "codex", label: "Codex" },
  ];
}

function SW_isRuntimeType(type) {
  return SW_runtimeTypes().some((t) => t.id === type);
}

// The runtime's step-1 fields, per type (no URL, no key): binary_path is always
// there (its default is the CLI's own name); codex_home is Codex-only; pass_env
// is optional on both.
function SW_runtimeFields(type) {
  const fields = [{ key: "binary_path", required: true }];
  if (type === "codex") fields.push({ key: "codex_home", required: false });
  fields.push({ key: "pass_env", required: false });
  return fields;
}

// The runtime draft config: binary_path is always sent (a blank falls back to
// the CLI's name); codex_home (Codex only) and pass_env are sent only when
// non-blank. A runtime row carries no credential, so there is no url or key.
function SW_runtimeDraftConfig(type, values) {
  const v = values || {};
  const config = { binary_path: String(v.binaryPath || "").trim() || (type === "codex" ? "codex" : "claude") };
  if (type === "codex") {
    const home = String(v.codexHome || "").trim();
    if (home) config.codex_home = home;
  }
  const passEnv = String(v.passEnv || "").trim();
  if (passEnv) config.pass_env = passEnv;
  return config;
}

// The host check, as a gate on the probe's answer: a 200 with models means the
// CLI is installed, meets the minimum and is logged in, and the answer carries
// the models plus the runtime facts (installed, version, logged_in,
// meets_minimum, host). A refusal is the check failing; its detail already says
// what is missing in plain words (not installed / below the minimum / not logged
// in), so that text, cleaned, is the reason. tests/ui feeds it the real
// backend's wording.
// The discovery answer's model list as {name} objects, each once, in the server's order:
// claude_code answers with the CLI's aliases as PLAIN STRINGS while codex/antigravity and the
// hosted providers answer {name, context_length?} entries - the wizard's dropdown and default
// pick read .name, as the register forms' PC_llmListed does.
function SW_modelList(answer) {
  const seen = new Set();
  const out = [];
  ((answer && answer.models) || []).forEach((m) => {
    const entry = typeof m === "string" ? { name: m } : m;
    const name = entry && entry.name != null ? String(entry.name) : "";
    if (!name || seen.has(name)) return;
    seen.add(name);
    out.push({ ...entry, name });
  });
  return out;
}

function SW_runtimeCheck(answer, error) {
  if (error) {
    return { passed: false, reason: SW_tidy((error && (error.detail || error.message)) || "") || "The host check failed and gave no reason." };
  }
  const models = SW_modelList(answer);
  if (models.length) return { passed: true, models: models, runtime: (answer && answer.runtime) || null };
  return { passed: false, reason: "The runtime answered but listed no models." };
}
// ---- end of the resume helpers

function SetupWizardSteps({ onComplete, initialStep, initialModels }) {
  // initialStep exists for the docs harness, which captures each step as
  // its own image and cannot click through a wizard to reach the second
  // one. Nothing in the console passes it, so the wizard still opens
  // where a first-run operator expects: at the beginning.
  const [step, setStep] = React.useState(initialStep || 1);
  const [type, setType] = React.useState("openchat");
  const [url, setUrl] = React.useState("");
  const [apiKey, setApiKey] = React.useState("");
  const [providerId, setProviderId] = React.useState("");
  // initialModels goes with initialStep: step 2's list is what step 1's
  // probe returned, so a capture that starts at step 2 has an empty
  // dropdown and documents nothing. Console callers pass neither.
  const [discovered, setDiscovered] = React.useState(initialModels || []);
  const [picked, setPicked] = React.useState(
    (initialModels && initialModels[0] && initialModels[0].name) || ""
  );
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState(null);
  // A problem with one input, shown under it: { url: "...", apiKey: "..." } (admin review ADM-02, ADM-05).
  const [fieldErr, setFieldErr] = React.useState({});
  // The docs harness starts a capture at a given step and never reads the server; the console reads what is already saved first.
  const [ready, setReady] = React.useState(!!initialStep);
  const [resumed, setResumed] = React.useState(false);
  // The agent-runtime step-1 fields (no url, no key: the CLI path, Codex's home
  // and the pass-through env), and the last live host check on this path.
  const [runtimeCfg, setRuntimeCfg] = React.useState({ binaryPath: "", codexHome: "", passEnv: "" });
  const [hostCheck, setHostCheck] = React.useState(null); // null | {status:"checking"} | {status:"passed",models,runtime} | {status:"failed",reason}

  React.useEffect(() => {
    if (initialStep) return undefined;
    let cancelled = false;
    SW_loadResume(window.primerApi.apiFetch).then((plan) => {
      if (cancelled) return;
      // Land back on the provider's own path: an agent-runtime row must not resume
      // onto the LLM form (its "Change provider" would show the wrong fields).
      const setTypeFromServer = (t) => {
        if (SETUP_PROVIDER_TYPES.some((x) => x.id === t) || SW_isRuntimeType(t)) setType(t);
      };
      if (plan.step === 2) {
        setTypeFromServer(String(plan.providerId).slice("llm-".length));
        setProviderId(plan.providerId);
        setDiscovered(plan.models);
        setPicked((plan.models && plan.models[0] && plan.models[0].name) || "");
        setStep(2);
        setResumed(true);
      } else if (plan.prefill) {
        setTypeFromServer(plan.prefill.type);
        setUrl(plan.prefill.url || "");
      }
      if (plan.notice) setErr({ title: "The saved provider did not answer", detail: plan.notice });
      setReady(true);
    });
    return () => { cancelled = true; };
  }, []);

  const spec = SETUP_PROVIDER_TYPES.find((t) => t.id === type);

  // Editing a field (or the type) answers a failure that was about a field: the message under it goes, and so does the banner that named it.
  // A banner that is not about a field (the resume notice, an unreachable provider) stays.
  const clearFieldFailure = () => {
    if (Object.keys(fieldErr).length === 0) return;
    setFieldErr({});
    setErr(null);
  };

  // Editing a runtime field makes the last host check stale (a different CLI path, home
  // or env changes what is checked), so the stored result goes and the banner that named
  // it does; the check re-runs on the next press.
  const _updateRuntimeField = (key, value) => {
    setRuntimeCfg((c) => ({ ...c, [key]: value }));
    setHostCheck(null);
    setErr(null);
  };

  // The agent-runtime step 1: the probe IS the live host check (installed, meets the minimum and logged in), the same one the
  // register form runs for the agent_runtime class. A pass lists the CLI's models; a refusal names what is missing in plain words.
  const _saveAndAdvance = async (config, models) => {
    const id = SW_providerId(type);
    setBusy(true);
    try {
      await SW_saveProvider(window.primerApi.apiFetch, { id, provider: type, config, limits: { max_concurrency: 4 } });
    } catch (e3) {
      setBusy(false);
      setErr({ title: "Could not save the provider", detail: SW_tidy(e3 && (e3.detail || e3.message)) });
      return;
    }
    setProviderId(id);
    setDiscovered(models || []);
    setPicked((models && models[0] && models[0].name) || "");
    setStep(2);
    setBusy(false);
  };

  // Run the live host check; on a pass the CLI's models are the step-2 list, so the provider is
  // saved and the wizard advances in the same press. A refusal holds the operator on step 1 and
  // names what is missing; the button is then disabled and a re-check offered.
  const _checkAndAdvance = async (config) => {
    setBusy(true);
    setHostCheck({ status: "checking" });
    let check;
    try {
      const probe = await window.primerApi.apiFetch("POST", "/llm_providers/_discover_models", { provider: type, config }, {});
      check = SW_runtimeCheck(probe, null);
    } catch (e2) {
      check = SW_runtimeCheck(null, e2);
    }
    // busy holds across the save, so the button does not re-enable between the probe and the save; a refusal is the only
    // path that re-enables it here (the re-check is offered on that one).
    if (!check.passed) {
      setBusy(false);
      setHostCheck({ status: "failed", reason: check.reason });
      setErr({ title: "The host check did not pass", detail: check.reason });
      return;
    }
    setHostCheck({ status: "passed", models: check.models, runtime: check.runtime });
    await _saveAndAdvance(config, check.models);
  };

  // Step 1: a successful draft probe IS the proof that the provider works, so the provider row is only persisted once the probe
  // returns models. The save is idempotent (an existing row is updated), and each phase reports under its own title.
  const submitProvider = async (e) => {
    e.preventDefault();
    setErr(null);
    setFieldErr({});
    if (SW_isRuntimeType(type)) {
      const config = SW_runtimeDraftConfig(type, runtimeCfg);
      // A check that already passed for these exact fields (its save failed): retry the save, not the probe.
      if (hostCheck && hostCheck.status === "passed") {
        await _saveAndAdvance(config, hostCheck.models);
        return;
      }
      await _checkAndAdvance(config);
      return;
    }
    // A required field left empty is named here, not by a disabled button and not by a round trip.
    const missing = SW_missingField(type, url, apiKey);
    if (missing) {
      setErr({ title: missing.title });
      setFieldErr({ [missing.field]: missing.message });
      return;
    }
    setBusy(true);
    try {
      const config = _setupDraftConfig(type, url, apiKey);
      let models;
      try {
        const probe = await window.primerApi.apiFetch(
          "POST", "/llm_providers/_discover_models",
          { provider: type, config }, {},
        );
        models = SW_modelList(probe);
      } catch (e2) {
        // The title says what failed (SW_probeFailure reads the backend's text); a bad input is shown under that input.
        const failure = SW_probeFailure(e2, type, apiKey);
        setErr({ title: failure.title, detail: failure.detail });
        if (failure.field) setFieldErr({ [failure.field]: failure.message });
        return;
      }
      if (!models.length) {
        setErr({ title: "No models returned", detail: "The provider answered but listed no models." });
        return;
      }
      const id = SW_providerId(type);
      try {
        await SW_saveProvider(
          window.primerApi.apiFetch,
          { id, provider: type, config, limits: { max_concurrency: 4 } },
        );
      } catch (e3) {
        setErr({ title: "Could not save the provider", detail: SW_tidy(e3 && (e3.detail || e3.message)) });
        return;
      }
      setProviderId(id);
      setDiscovered(models);
      setPicked(models[0].name);
      setStep(2);
    } finally {
      setBusy(false);
    }
  };

  // Step 2: the SAME probe result is the model list; no second discovery call.
  const submitProfile = async (e) => {
    e.preventDefault();
    setErr(null);
    setBusy(true);
    try {
      const model = discovered.find((m) => m.name === picked) || { name: picked };
      // The id is the provider id and the model name through the shared
      // helper (register-common.jsx): a model name carries "/" and ":"
      // (OpenRouter-style), which the id rule rejects, so the raw
      // concatenation built ids the server could not address. An empty
      // result omits the key, and the server makes one.
      const id = window.PC_profileIdFor(providerId, model.name);
      const profileBody = {
        description: "Default profile created by first-run setup.",
        provider_id: providerId,
        model_name: model.name,
        context_length: model.context_length || 32000,
      };
      if (id) profileBody.id = id;
      await SW_saveProfile(window.primerApi.apiFetch, profileBody);
      await onComplete();
    } catch (e2) {
      setErr({ title: "Could not register that model", detail: SW_tidy(e2 && (e2.detail || e2.message)) });
    } finally {
      setBusy(false);
    }
  };

  if (!ready) {
    return (
      <div className="setup-steps">
        <div className="setup-progress mono">Checking this install…</div>
      </div>
    );
  }

  return (
    <div className="setup-steps">
      <div className="setup-progress mono">
        Step {step} of 2{resumed ? " · continuing with the provider you saved (" + providerId + ")" : ""}
      </div>
      {err && (
        <div className="auth-banner">
          <div style={{ flex: 1 }}>
            <div className="title">{err.title}</div>
            {err.detail && <div className="detail">{String(err.detail)}</div>}
          </div>
        </div>
      )}
      {step === 1 && (
        <form className="auth-body" onSubmit={submitProvider} noValidate>
          <div className="auth-field">
            <label htmlFor="setup-type">Provider</label>
            <select
              id="setup-type"
              className="mono"
              value={type}
              onChange={(e) => { setType(e.target.value); clearFieldFailure(); setHostCheck(null); }}
            >
              <optgroup label="LLM provider">
                {SETUP_PROVIDER_TYPES.map((t) => (
                  <option key={t.id} value={t.id}>{t.label}</option>
                ))}
              </optgroup>
              <optgroup label="Agent runtime">
                {SW_runtimeTypes().map((t) => (
                  <option key={t.id} value={t.id}>{t.label}</option>
                ))}
              </optgroup>
            </select>
          </div>
          {SW_isRuntimeType(type) ? (
            <React.Fragment>
              <div className="auth-field">
                <label htmlFor="setup-cli-path">CLI path</label>
                <input
                  id="setup-cli-path"
                  className="mono"
                  value={runtimeCfg.binaryPath}
                  placeholder={type === "codex" ? "codex" : "claude"}
                  autoFocus
                  onChange={(e) => _updateRuntimeField("binaryPath", e.target.value)}
                />
                <div className="field-help">Path or name of the {type === "codex" ? "codex" : "claude"} CLI on each worker host; it runs under that host's own login.</div>
              </div>
              {type === "codex" && (
                <div className="auth-field">
                  <label htmlFor="setup-codex-home">Codex home (optional)</label>
                  <input
                    id="setup-codex-home"
                    className="mono"
                    value={runtimeCfg.codexHome}
                    placeholder="~/.codex"
                    onChange={(e) => _updateRuntimeField("codexHome", e.target.value)}
                  />
                  <div className="field-help">Directory holding Codex's auth.json; defaults to the host's CODEX_HOME or ~/.codex.</div>
                </div>
              )}
              <div className="auth-field">
                <label htmlFor="setup-pass-env">Pass through env (optional)</label>
                <input
                  id="setup-pass-env"
                  className="mono"
                  value={runtimeCfg.passEnv}
                  placeholder="HTTPS_PROXY"
                  onChange={(e) => _updateRuntimeField("passEnv", e.target.value)}
                />
                <div className="field-help">Comma-separated env var names copied to the CLI; a name that looks like a credential is refused.</div>
              </div>
            </React.Fragment>
          ) : (
            <React.Fragment>
              {spec && spec.needsUrl && (
                <div className={"auth-field" + (fieldErr.url ? " has-err" : "")}>
                  <label htmlFor="setup-url">Base URL</label>
                  <input
                    id="setup-url"
                    className="mono"
                    value={url}
                    onChange={(e) => { setUrl(e.target.value); clearFieldFailure(); }}
                    placeholder={SW_urlHint(type)}
                    aria-invalid={!!fieldErr.url}
                    autoFocus
                  />
                  {fieldErr.url && <div className="field-err" data-testid="setup-url-error">{fieldErr.url}</div>}
                </div>
              )}
              <div className={"auth-field" + (fieldErr.apiKey ? " has-err" : "")}>
                <label htmlFor="setup-key">API key</label>
                <input
                  id="setup-key"
                  className="mono"
                  type="password"
                  value={apiKey}
                  onChange={(e) => { setApiKey(e.target.value); clearFieldFailure(); }}
                  placeholder={SW_keyHint(type)}
                  aria-invalid={!!fieldErr.apiKey}
                />
                {fieldErr.apiKey && <div className="field-err" data-testid="setup-key-error">{fieldErr.apiKey}</div>}
              </div>
            </React.Fragment>
          )}
          <button
            type="submit"
            className="auth-submit touch-target"
            disabled={busy || (SW_isRuntimeType(type) && !!hostCheck && hostCheck.status === "failed")}
          >
            {busy
              ? (<><span className="spinner" /><span>{SW_isRuntimeType(type) ? "Checking this host…" : "Checking…"}</span></>)
              : (SW_isRuntimeType(type) ? <span>Check this host and list models</span> : <span>Connect and list models</span>)}
          </button>
          {SW_isRuntimeType(type) && hostCheck && hostCheck.status === "failed" && (
            <Btn
              kind="ghost"
              data-testid="setup-runtime-recheck"
              busy={busy}
              onClick={() => { _checkAndAdvance(SW_runtimeDraftConfig(type, runtimeCfg)); }}
            >
              Re-check this host
            </Btn>
          )}
        </form>
      )}
      {step === 2 && (
        <form className="auth-body" onSubmit={submitProfile} noValidate>
          <div className="auth-field">
            <label htmlFor="setup-model">Default model</label>
            <select
              id="setup-model"
              className="mono"
              value={picked}
              onChange={(e) => setPicked(e.target.value)}
              autoFocus
            >
              {discovered.map((m) => (
                <option key={m.name} value={m.name}>{m.name}</option>
              ))}
            </select>
          </div>
          <button
            type="submit"
            className="auth-submit touch-target"
            disabled={busy || !picked}
          >
            {busy ? (<><span className="spinner" /><span>Finishing…</span></>) : <span>Finish setup</span>}
          </button>
          {/* A wrong type or Base URL is fixable from here: the row is already saved, so step 1 re-probes
              and SW_saveProvider's idempotent update re-saves it (a changed type saves a fresh row). */}
          <button
            type="button"
            className="sh-verb"
            data-testid="setup-change-provider"
            onClick={() => { setStep(1); setErr(null); setFieldErr({}); }}
          >
            Change provider
          </button>
        </form>
      )}
    </div>
  );
}

// ============================================================================
// Six live setup predicates (R5 BUILD: notes section 5 first-boot gate).
// GET /setup/state is the live-checked source (2 of 6 predicates are
// real network/backend probes, not just row presence).
// ============================================================================

function _fetchSetupState() {
  return window.primerApi.apiFetch("GET", "/setup/state", null, {});
}

// SetupPredicatesList — the six-row checklist. Renders in whichever
// visual host the caller wraps it in (the pre-login auth screens vs.
// the console's .tbl pages) — this piece is just the rows + fix
// actions, no chrome of its own, so it composes into both without a
// shared-but-wrong visual language.
function SetupPredicatesList({ state, onConfigureProvider, onRerunSeed, busy, testidPrefix }) {
  const prefix = testidPrefix || "setup-predicate";
  return (
    <ul className="setup-predicates" data-testid={prefix + "-list"}>
      {state.predicates.map((p) => {
        const isProviderRow = p.key === "llm_provider" || p.key === "model_profile";
        return (
          <li key={p.key} className={"setup-predicate" + (p.ok ? " is-ok" : " is-missing")}
            data-testid={prefix + ":" + p.key}>
            <span className={"setup-predicate-dot" + (p.ok ? " ok" : " missing")} aria-hidden="true">
              {p.ok ? "✓" : "✗"}
            </span>
            <span className="setup-predicate-label">{p.label}</span>
            {!p.ok && p.detail && (
              <span className="setup-predicate-detail muted text-sm">{SW_tidy(p.detail)}</span>
            )}
            {!p.ok && (
              <button type="button" className="sh-verb setup-predicate-fix"
                data-testid={prefix + "-fix:" + p.key}
                disabled={busy != null}
                onClick={isProviderRow ? onConfigureProvider : onRerunSeed}>
                {isProviderRow ? "Configure provider" : (busy === "seed" ? "Running…" : "Re-run seed")}
              </button>
            )}
          </li>
        );
      })}
    </ul>
  );
}

// ============================================================================
// SetupWizardGate — the first-boot host. Steps 1-2 (provider + model
// profile, unchanged) hand off to the six-predicate checklist rather
// than finishing immediately: "Enter Primer" only enables once every
// predicate passes (notes section 5), so a partially-seeded install
// (e.g. the ensure pass failed on the workspace backend) surfaces that
// instead of dropping the operator into a broken app.
// ============================================================================

function SetupWizardGate({ onDone }) {
  const [state, setState] = React.useState(null);
  // {title, text}: what failed, in its own words. A failed READ and a failed SEED are different failures and say so.
  const [error, setError] = React.useState(null);
  const [busy, setBusy] = React.useState(null); // "seed" | null
  // null = not yet routed. Decided once, from the first load: a fresh
  // install (no provider/profile) lands on the 2-step form same as
  // before; a RETURNING admin whose provider/profile already exist
  // (e.g. a prior ensure pass failed on the workspace backend) lands
  // straight on the checklist instead of redoing provider setup.
  const [configuring, setConfiguring] = React.useState(null);

  const load = React.useCallback(() => {
    setError(null);
    return _fetchSetupState().then(setState, (err) => (
      setError({ title: "Couldn't load setup state", text: SW_errorText(err) })
    ));
  }, []);
  React.useEffect(() => { load(); }, [load]);
  React.useEffect(() => {
    if (configuring !== null || !state) return;
    const providerMissing = state.predicates.some(
      (p) => (p.key === "llm_provider" || p.key === "model_profile") && !p.ok,
    );
    setConfiguring(providerMissing);
  }, [state, configuring]);

  const rerunSeed = () => {
    setBusy("seed");
    // A failed seed still re-reads the state, so the checklist shows what is true (and its Re-run seed) instead of whatever was read last.
    window.primerApi.apiFetch("POST", "/setup/seed", null, {}).then(
      load, (err) => load().then(() => setError({ title: "Couldn't run the setup seed", text: SW_errorText(err) })),
    ).finally(() => setBusy(null));
  };

  const afterProviderStep = () => {
    setConfiguring(false);
    // The state in hand was read BEFORE the wizard ran and says no provider is configured; drawing it until the post-seed read arrives showed a red
    // failure right after the operator fixed it (console review C-039). No state is "Loading..." and the Enter button is off.
    setState(null);
    // Seeding needs the profile step 2 just created (amendment C3).
    rerunSeed();
  };

  if (configuring) {
    return (
      <div className="auth-shell">
        <div className="auth-wrap">
          <div className="auth-card">
            <div className="auth-h">
              <h1 className="title">Configure this install</h1>
              <div className="sub">
                Pick a model provider and a default model. Everything else you can
                ask the operator for once you are inside.
              </div>
            </div>
            <SetupWizardSteps onComplete={afterProviderStep} />
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="auth-shell">
      <div className="auth-wrap">
        <div className="auth-card">
          <div className="auth-h">
            <h1 className="title">Finish setup</h1>
            <div className="sub">
              Every check below must pass before you can enter Primer.
            </div>
          </div>
          {error && (
            <div className="auth-banner">
              <div style={{ flex: 1 }}>
                <div className="title">{error.title}</div>
                <div className="detail">{error.text}</div>
              </div>
            </div>
          )}
          {!state && !error && <div className="muted" style={{ padding: 20 }}>Loading…</div>}
          {state && (
            <SetupPredicatesList
              state={state}
              busy={busy}
              testidPrefix="setup-gate-predicate"
              onConfigureProvider={() => setConfiguring(true)}
              onRerunSeed={rerunSeed}
            />
          )}
          <button
            type="button"
            className="auth-submit touch-target"
            disabled={!state || !state.complete}
            data-testid="setup-gate-enter"
            onClick={onDone}
            style={{ marginTop: 12 }}
          >
            Enter Primer
          </button>
        </div>
      </div>
    </div>
  );
}

function SetupWaitingScreen({ username, onDone }) {
  // The screen's words promise it works as soon as the admin finishes: the gate's
  // read is one-shot, so the screen owns the wait. A slow re-read of the auth
  // status, and a hand back to the host (onDone, a reload) the moment setup is
  // no longer incomplete. A failed read just re-arms the next ask.
  React.useEffect(() => {
    if (typeof onDone !== "function") return undefined;
    let cancelled = false;
    let timer = null;
    const ask = () => {
      window.primerApi.apiFetch("GET", "/auth/status", null, {}).then(
        (status) => {
          if (cancelled) return;
          if (status && status.authenticated && status.setup_complete !== false) {
            onDone();
            return;
          }
          timer = setTimeout(ask, AUTH_SETUP_WAIT_MS);
        },
        () => {
          if (!cancelled) timer = setTimeout(ask, AUTH_SETUP_WAIT_MS);
        },
      );
    };
    timer = setTimeout(ask, AUTH_SETUP_WAIT_MS);
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [onDone]);
  return (
    <div className="auth-shell">
      <div className="auth-wrap">
        <div className="auth-card">
          <div className="auth-h">
            <h1 className="title">Setup in progress</h1>
            <div className="sub">
              {username ? <>Signed in as <span className="mono">{username}</span>. </> : null}
              An administrator is still configuring this install. This page
              works as soon as they finish.
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

window.SetupWizardSteps = SetupWizardSteps;
window.SetupWizardGate = SetupWizardGate;
window.SetupWaitingScreen = SetupWaitingScreen;
window.SetupPredicatesList = SetupPredicatesList;
