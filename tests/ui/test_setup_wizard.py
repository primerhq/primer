"""S5 P2: the bootstrap wizard is an embeddable, no-chrome step sequence."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "ui"
SRC = UI / "components" / "setup-wizard.jsx"


def _src() -> str:
    return SRC.read_text(encoding="utf-8")


def test_three_globals_are_exported() -> None:
    src = _src()
    assert "window.SetupWizardSteps = SetupWizardSteps" in src
    assert "window.SetupWizardGate = SetupWizardGate" in src
    assert "window.SetupWaitingScreen = SetupWaitingScreen" in src


def test_r5_globals_are_exported() -> None:
    src = _src()
    assert "window.SetupPredicatesList = SetupPredicatesList" in src
    assert "NV_SetupPage" not in src


def test_step_sequence_has_no_chrome_and_no_navigation() -> None:
    """C5 mount contract: S8 re-hosts SetupWizardSteps verbatim, so it must
    not touch the console shell, routes, or the address bar."""
    src = _src()
    start = src.index("function SetupWizardSteps(")
    end = src.index("function SetupWizardGate(")
    body = src[start:end]
    assert "window.location" not in body
    assert "ROUTES" not in body
    assert "auth-shell" not in body


def test_step_one_probes_the_draft_provider() -> None:
    src = _src()
    assert '"/llm_providers/_discover_models"' in src
    assert '"/llm_providers"' in src


def test_step_two_reuses_the_probe_result_and_creates_a_profile() -> None:
    """M11e: the same _discover_models response is step 2's model list."""
    src = _src()
    assert '"/model_profiles"' in src
    assert "discovered" in src
    assert "context_length" in src


def test_step_two_builds_the_profile_id_with_the_shared_helper() -> None:
    """The profile id goes through PC_profileIdFor (register-common.jsx):
    the raw concatenation built ids with "/" and ":" in them (a model
    name's characters), which the id rule ^[A-Za-z0-9][A-Za-z0-9._-]*$
    rejects and the console's URL paths cannot address."""
    src = _src()
    assert "window.PC_profileIdFor(providerId, model.name)" in src
    assert 'providerId + "--"' not in src


def test_provider_is_created_before_the_profile() -> None:
    src = _src()
    assert src.index('"/llm_providers"') < src.index('"/model_profiles"')


def test_limits_block_is_posted_with_the_provider() -> None:
    assert "max_concurrency" in _src()


def test_wizard_is_loaded_by_the_console() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    assert 'src="components/setup-wizard.jsx"' in html


def test_every_class_the_wizard_introduces_is_defined() -> None:
    """The wizard reuses the auth-shell system; every class it adds on top
    (the original 2-class step sequence, R5's 6-class predicate list)
    must exist in styles.css or something renders unstyled."""
    css = (UI / "styles.css").read_text(encoding="utf-8")
    for rule in (
        ".setup-steps", ".setup-progress", ".auth-field select",
        ".setup-predicates", ".setup-predicate", ".setup-predicate-dot",
        ".setup-predicate-label", ".setup-predicate-detail", ".setup-predicate-fix",
    ):
        assert rule in css, rule


def test_wizard_transpiles_via_the_server_bundler() -> None:
    from primer.api._jsx_bundle import JSXBundler

    b = JSXBundler(
        ui_dir=UI, babel_source=(UI / "vendor" / "babel.min.js").read_text(),
    )
    code = b._transform(_src(), "components/setup-wizard.jsx")
    assert code and "SetupWizardSteps" in code

def test_completion_invokes_the_seed_endpoint() -> None:
    """C3: the wizard explicitly runs the ensure pass once a profile exists."""
    src = _src()
    host = src[src.index("function SetupWizardGate("):src.index("function SetupWaitingScreen(")]
    assert '"/setup/seed"' in host


def test_predicates_list_reads_the_live_state_endpoint() -> None:
    """R5 BUILD: the six-predicate checklist is fed by GET /setup/state
    (live-checked), not GET /auth/status (presence-only, stays cheap for
    its hot unauthenticated-probe role)."""
    src = _src()
    assert '"/setup/state"' in src


def test_predicates_list_renders_ok_and_fix_action_per_row() -> None:
    src = _src()
    start = src.index("function SetupPredicatesList(")
    end = src.index("function SetupWizardGate(", start)
    body = src[start:end]
    assert "state.predicates.map" in body
    assert "p.ok" in body
    assert "p.detail" in body
    assert "Configure provider" in body
    assert "Re-run seed" in body



def test_gate_requires_all_predicates_before_entering() -> None:
    """notes section 5: "Enter Primer" enables only when all six pass."""
    src = _src()
    host = src[src.index("function SetupWizardGate("):src.index("function SetupWaitingScreen(")]
    assert "setup-gate-enter" in host
    assert "disabled={!state || !state.complete}" in host


def test_gate_routes_returning_admins_past_a_finished_provider_step() -> None:
    """A returning admin whose provider/profile already exist (e.g. a
    prior ensure pass failed on the workspace backend) must land on the
    predicate checklist, not be forced through the 2-step form again -
    the routing decision reads state.predicates, not just state.complete."""
    src = _src()
    start = src.index("function SetupWizardGate(")
    end = src.index("function SetupWaitingScreen(")
    body = src[start:end]
    assert "providerMissing" in body
    assert "llm_provider" in body and "model_profile" in body


# ---------------------------------------------------------------------------
# C-001 (console review 2026-10-08): the wizard must be resumable and idempotent.
#
# Step 1 persists the provider row (``llm-<type>``), but the step lived only in React state, and the gate sends the user back into
# the wizard while the model profile is missing. A reload at step 2 therefore restarted at step 1 and every retry failed with a
# 409 on the fixed id, reported as "Could not reach that provider": a dead end on the first run. The step is a fact about the
# SERVER (what is already saved), so the decision is a set of pure helpers, run here for real in V8.
# ---------------------------------------------------------------------------

import json  # noqa: E402

_HELPERS_END = "// ---- end of the resume helpers"


def _helpers():
    from py_mini_racer import MiniRacer

    src = _src()
    start = src.index("function SW_providerId(")
    end = src.index(_HELPERS_END)
    ctx = MiniRacer()
    # SW_loadResume reads every page of each list with the foundation's PR_fetchAllPages (ticket 01a16dfa), so the real api.js loads first.
    ctx.eval("var window = globalThis;")
    ctx.eval((ROOT / "ui" / "foundation" / "api.js").read_text(encoding="utf-8"))
    ctx.eval(src[start:end])
    # The update lays the wizard's fields over the stored row with the providers kit's PC_mergeKeep, a global when the bundle runs.
    common = (ROOT / "ui" / "components" / "providers" / "register-common.jsx").read_text(encoding="utf-8")
    a, b = common.index("function PC_isPlainObject("), common.index("// ---- what the wizard pages share")
    ctx.eval(common[a:b])
    return ctx


def _run(ctx, expression: str):
    """Evaluate ``expression`` (a value or a promise) and hand back its JSON, or {"__rejected": ...}."""
    ctx.eval(
        "var __r = null; (async function () { try { __r = JSON.stringify({ok: await (" + expression + ")}); }"
        " catch (e) { __r = JSON.stringify({rejected: {status: e && e.status, detail: e && e.detail, message: e && e.message}}); } })();"
    )
    return json.loads(ctx.eval("__r"))


_FRESH = "[], []"
_PROVIDER = '{id: "llm-openchat", provider: "openchat", config: {url: "http://llm.example/v1", api_key: "**********"}}'


def test_a_fresh_install_starts_at_step_one() -> None:
    assert _run(_helpers(), "SW_resumePlan([], [])") == {"ok": {"step": 1}}


def test_a_saved_provider_without_a_profile_resumes_at_step_two() -> None:
    """The reload-at-step-2 case: the row is there, the profile is not, so the user is at step 2 whatever React remembers."""
    plan = _run(_helpers(), f"SW_resumePlan([{_PROVIDER}], [])")["ok"]
    assert plan["step"] == 2 and plan["providerId"] == "llm-openchat"


def test_the_provider_without_a_profile_is_the_one_resumed() -> None:
    plan = _run(
        _helpers(),
        'SW_resumePlan([{id: "llm-a", provider: "ollama", config: {}}, {id: "llm-b", provider: "openchat", config: {}}], '
        '[{id: "llm-a--m", provider_id: "llm-a", model_name: "m"}])',
    )["ok"]
    assert plan["step"] == 2 and plan["providerId"] == "llm-b"


def test_a_provider_that_already_has_a_profile_is_edited_at_step_one_prefilled() -> None:
    """The gate re-enters the wizard when the provider does not answer: the user must be able to correct it, not be told it exists."""
    plan = _run(
        _helpers(),
        f'SW_resumePlan([{_PROVIDER}], [{{id: "llm-openchat--m", provider_id: "llm-openchat", model_name: "m"}}])',
    )["ok"]
    assert plan["step"] == 1
    assert plan["prefill"] == {"type": "openchat", "url": "http://llm.example/v1", "providerId": "llm-openchat"}


def test_saving_a_provider_that_already_exists_updates_it_instead_of_failing() -> None:
    ctx = _helpers()
    ctx.eval(
        "var calls = []; function api(method, path, body) { calls.push(method + ' ' + path);"
        " if (method === 'POST') return Promise.reject({status: 409, detail: 'already exists'});"
        " return Promise.resolve({id: body ? body.id : 'llm-openchat'}); }"
    )
    out = _run(ctx, 'SW_saveProvider(api, {id: "llm-openchat", provider: "openchat", config: {url: "http://x"}})')
    assert "ok" in out, out
    # The stored row is read before the update (see the key-preservation tests below): a PUT is a full replace.
    assert json.loads(ctx.eval("JSON.stringify(calls)")) == [
        "POST /llm_providers", "GET /llm_providers/llm-openchat", "PUT /llm_providers/llm-openchat",
    ]


def test_saving_a_provider_does_not_hide_a_real_failure() -> None:
    ctx = _helpers()
    ctx.eval("var calls = []; function api(m, p) { calls.push(m); return Promise.reject({status: 500, detail: 'boom'}); }")
    out = _run(ctx, 'SW_saveProvider(api, {id: "llm-openchat"})')
    assert out["rejected"]["status"] == 500
    assert json.loads(ctx.eval("JSON.stringify(calls)")) == ["POST"], "only a 409 may fall through to the update"


def test_saving_a_profile_that_already_exists_counts_as_saved() -> None:
    """A retried step 2 (the first request landed, the answer was lost) must not fail on its own earlier success."""
    ctx = _helpers()
    ctx.eval("function api(m, p) { return Promise.reject({status: 409}); }")
    assert "ok" in _run(ctx, 'SW_saveProfile(api, {id: "llm-openchat--m"})')


def test_the_resume_plan_comes_from_the_saved_provider_and_its_live_model_list() -> None:
    ctx = _helpers()
    ctx.eval(
        "var calls = []; function api(method, path) { calls.push(method + ' ' + path);"
        f" if (path.indexOf('/llm_providers?') === 0) return Promise.resolve({{items: [{_PROVIDER}]}});"
        " if (path.indexOf('/model_profiles?') === 0) return Promise.resolve({items: []});"
        " if (path === '/llm_providers/llm-openchat/discovered_models') return Promise.resolve({models: [{name: 'm1', context_length: 8000}]});"
        " return Promise.reject({status: 404}); }"
    )
    plan = _run(ctx, "SW_loadResume(api)")["ok"]
    assert plan["step"] == 2 and plan["providerId"] == "llm-openchat"
    assert plan["models"] == [{"name": "m1", "context_length": 8000}]
    # the saved row's secret is redacted on the wire, so the live probe must be the SAVED-provider route, not a replay of the row
    assert not any("_discover_models" in c for c in json.loads(ctx.eval("JSON.stringify(calls)")))


def test_the_resume_with_a_claude_code_string_model_list_names_the_options() -> None:
    """A reload past step 1 for a runtime row re-probes the SAVED provider, which for
    claude_code answers with the CLI's aliases as plain strings: step 2's list still
    names them (not blank options)."""
    ctx = _helpers()
    ctx.eval(
        "function api(method, path) {"
        f" if (path.indexOf('/llm_providers?') === 0) return Promise.resolve({{items: [{_RUNTIME_ROW}]}});"
        " if (path.indexOf('/model_profiles?') === 0) return Promise.resolve({items: []});"
        " if (path === '/llm_providers/llm-claude_code/discovered_models') return Promise.resolve({models: ['sonnet', 'opus', 'haiku']});"
        " return Promise.reject({status: 404}); }"
    )
    plan = _run(ctx, "SW_loadResume(api)")["ok"]
    assert plan["step"] == 2 and plan["providerId"] == "llm-claude_code"
    assert [m["name"] for m in plan["models"]] == ["sonnet", "opus", "haiku"]


def test_a_saved_provider_that_does_not_answer_falls_back_to_step_one_with_a_notice() -> None:
    ctx = _helpers()
    ctx.eval(
        "function api(method, path) {"
        f" if (path.indexOf('/llm_providers?') === 0) return Promise.resolve({{items: [{_PROVIDER}]}});"
        " if (path.indexOf('/model_profiles?') === 0) return Promise.resolve({items: []});"
        " return Promise.reject({status: 502, detail: 'connection refused'}); }"
    )
    plan = _run(ctx, "SW_loadResume(api)")["ok"]
    assert plan["step"] == 1
    assert plan["prefill"]["url"] == "http://llm.example/v1"
    assert "llm-openchat" in plan["notice"] and "connection refused" in plan["notice"]


def test_a_provider_with_a_profile_that_stopped_answering_says_why() -> None:
    """The gate also re-enters the wizard for a provider that has its profile but no longer answers: the operator is told which one and why."""
    ctx = _helpers()
    ctx.eval(
        "function api(method, path) {"
        f" if (path.indexOf('/llm_providers?') === 0) return Promise.resolve({{items: [{_PROVIDER}]}});"
        " if (path.indexOf('/model_profiles?') === 0) return Promise.resolve({items: [{id: 'llm-openchat--m', provider_id: 'llm-openchat', model_name: 'm'}]});"
        " return Promise.reject({status: 502, detail: 'connection refused'}); }"
    )
    plan = _run(ctx, "SW_loadResume(api)")["ok"]
    assert plan["step"] == 1 and plan["prefill"]["providerId"] == "llm-openchat"
    assert "llm-openchat" in plan["notice"] and "connection refused" in plan["notice"]


def test_a_provider_that_answers_again_needs_no_notice() -> None:
    ctx = _helpers()
    ctx.eval(
        "function api(method, path) {"
        f" if (path.indexOf('/llm_providers?') === 0) return Promise.resolve({{items: [{_PROVIDER}]}});"
        " if (path.indexOf('/model_profiles?') === 0) return Promise.resolve({items: [{id: 'llm-openchat--m', provider_id: 'llm-openchat', model_name: 'm'}]});"
        " return Promise.resolve({models: [{name: 'm'}]}); }"
    )
    plan = _run(ctx, "SW_loadResume(api)")["ok"]
    assert plan["step"] == 1 and "notice" not in plan


def test_a_failed_read_of_the_saved_state_never_blocks_the_wizard() -> None:
    ctx = _helpers()
    ctx.eval("function api() { return Promise.reject({status: 0, detail: 'offline'}); }")
    assert _run(ctx, "SW_loadResume(api)")["ok"] == {"step": 1}


def test_the_step_sequence_resumes_from_the_server_on_mount() -> None:
    src = _src()
    body = src[src.index("function SetupWizardSteps("):src.index("function SetupWizardGate(")]
    assert "SW_loadResume(" in body, "the step must be derived from the server, not from React state alone"
    assert "initialStep" in body, "the docs harness still starts a capture at a given step"
    assert "SW_saveProvider(" in body and "SW_saveProfile(" in body, "both steps are idempotent"



def test_the_error_titles_name_the_phase_that_failed() -> None:
    """"Could not reach that provider" was shown for a 409 on the save, which is not what happened."""
    src = _src()
    assert "Could not save the provider" in src
    assert "Could not reach that provider" in src


# --- the stored API key survives a re-entered step 1 (console review 2026-10-08, ticket 01a1187f) ---------------------------------
# PUT is a full replace and a deliberately blanked optional secret CLEARS the stored credential (01a05198, pinned server-side), so
# only a mask-shaped echo is kept. The wizard omits ``api_key`` when its field is blank (the form never shows a stored key), which
# made correcting only the URL of a keyed provider silently wipe the key.


def _save_with_a_stored_row(draft_config: str, stored: str, *, get_fails: bool = False):
    ctx = _helpers()
    ctx.eval(
        "var calls = []; var put = null;"
        " function api(method, path, body) { calls.push(method + ' ' + path);"
        " if (method === 'POST') return Promise.reject({status: 409, detail: 'already exists'});"
        f" if (method === 'GET') return {'Promise.reject({status: 500, detail: \'boom\'})' if get_fails else f'Promise.resolve({stored})'};"
        " put = body; return Promise.resolve(body); }"
    )
    out = _run(ctx, 'SW_saveProvider(api, {id: "llm-openchat", provider: "openchat", config: ' + draft_config + "})")
    return ctx, out


def test_a_blank_key_on_the_update_carries_the_stored_keys_mask_so_the_server_keeps_it() -> None:
    stored = '{id: "llm-openchat", provider: "openchat", config: {url: "http://wrong", api_key: "**********1234"}}'
    ctx, out = _save_with_a_stored_row('{url: "http://right"}', stored)
    assert "ok" in out, out
    put = json.loads(ctx.eval("JSON.stringify(put)"))
    assert put["config"]["url"] == "http://right", "the corrected details are what is saved"
    assert put["config"]["api_key"] == "**********1234", "the stored key's served mask is echoed so the server restores the real key"


def test_a_key_the_operator_typed_wins_over_the_stored_row() -> None:
    stored = '{id: "llm-openchat", provider: "openchat", config: {url: "http://wrong", api_key: "**********1234"}}'
    ctx, out = _save_with_a_stored_row('{url: "http://right", api_key: "sk-new-key"}', stored)
    assert "ok" in out, out
    assert ctx.eval("put.config.api_key") == "sk-new-key"
    # The row is always read now: the update is the stored row with the wizard's fields over it (GU-16).
    assert json.loads(ctx.eval("JSON.stringify(calls)")) == [
        "POST /llm_providers", "GET /llm_providers/llm-openchat", "PUT /llm_providers/llm-openchat",
    ]


def test_an_update_keeps_the_stored_limits_and_config_fields_it_does_not_show() -> None:
    """GU-16: the 409 path used to PUT the wizard's defaults (max_concurrency 4, only url and key) over a tuned row."""
    stored = (
        '{id: "llm-openchat", provider: "openchat", limits: {max_concurrency: 1, request_timeout_seconds: 90}, '
        'config: {url: "http://wrong", api_key: "**********1234", flavor: "lmstudio"}}'
    )
    ctx = _helpers()
    ctx.eval(
        "var put = null; function api(method, path, body) {"
        " if (method === 'POST') return Promise.reject({status: 409, detail: 'already exists'});"
        f" if (method === 'GET') return Promise.resolve({stored});"
        " put = body; return Promise.resolve(body); }"
    )
    out = _run(ctx, 'SW_saveProvider(api, {id: "llm-openchat", provider: "openchat", config: {url: "http://right"}, limits: {max_concurrency: 4}})')
    assert "ok" in out, out
    put = json.loads(ctx.eval("JSON.stringify(put)"))
    assert put["limits"] == {"max_concurrency": 1, "request_timeout_seconds": 90}
    assert put["config"] == {"url": "http://right", "api_key": "**********1234", "flavor": "lmstudio"}


def test_a_provider_stored_without_a_key_stays_without_one() -> None:
    stored = '{id: "llm-openchat", provider: "openchat", config: {url: "http://wrong", api_key: null}}'
    ctx, out = _save_with_a_stored_row('{url: "http://right"}', stored)
    assert "ok" in out, out
    assert not ctx.eval("put.config.api_key"), "nothing stored, nothing to carry (the stored null rides along, still no key)"


def test_an_unreadable_stored_row_stops_the_update_instead_of_risking_the_key() -> None:
    ctx, out = _save_with_a_stored_row('{url: "http://right"}', "null", get_fails=True)
    assert out["rejected"]["status"] == 500, out
    assert ctx.eval("put") is None, "a PUT without knowing what is stored could erase the key"


def test_a_whitespace_only_key_counts_as_blank_and_carries_the_stored_mask() -> None:
    """Declared behaviour: the wizard's key field is trimmed (a stray space is not a credential), so a key of only whitespace is blank
    and the update keeps the stored key instead of replacing it with spaces."""
    stored = '{id: "llm-openchat", provider: "openchat", config: {url: "http://wrong", api_key: "**********1234"}}'
    ctx, out = _save_with_a_stored_row('{url: "http://right", api_key: "   "}', stored)
    assert "ok" in out, out
    assert ctx.eval("put.config.api_key") == "**********1234"


# ---------------------------------------------------------------------------
# The agent-runtime path of step 1: the wizard can seed the install on an agent
# runtime (claude_code, codex). Its step-1 fields are the CLI's own (no url, no
# key), and the model discovery IS the live host check. The pure helpers are run
# for real in V8, fed the backend's own wording.
# ---------------------------------------------------------------------------

_RUNTIME_ROW = '{id: "llm-claude_code", provider: "claude_code", config: {binary_path: "claude"}}'
_RUNTIME_MODELS = "[{name: 'sonnet', context_length: 200000}, {name: 'opus', context_length: 200000}]"
_RUNTIME_FACTS = "{installed: true, version: '2.1.322', logged_in: true, meets_minimum: true, host: 'h'}"


def test_step_one_offers_the_agent_runtime_path() -> None:
    """The provider select offers two paths: the six LLM types and the agent runtimes."""
    src = _src()
    assert '<optgroup label="Agent runtime">' in src
    assert "SW_runtimeTypes().map" in src
    assert "SW_isRuntimeType(" in src
    # The runtime fields replace the url/key fields on the runtime path, and a credential field is never offered for a runtime.
    assert '"setup-cli-path"' in src and '"setup-codex-home"' in src and '"setup-pass-env"' in src
    # The host check is the same draft probe the LLM path uses, read through the runtime gate.
    body = src[src.index("function SetupWizardSteps("): src.index("function SetupPredicatesList(")]
    assert "SW_runtimeDraftConfig(" in body and "SW_runtimeCheck(" in body


def test_the_two_agent_runtimes_are_offered() -> None:
    types = _run(_helpers(), "SW_runtimeTypes()")["ok"]
    assert [t["id"] for t in types] == ["claude_code", "codex"]


def test_is_runtime_type_recognises_only_the_runtimes() -> None:
    ctx = _helpers()
    assert ctx.eval('SW_isRuntimeType("claude_code")') is True
    assert ctx.eval('SW_isRuntimeType("codex")') is True
    assert ctx.eval('SW_isRuntimeType("openchat")') is False
    assert ctx.eval('SW_isRuntimeType("anthropic")') is False


def test_runtime_fields_are_the_clis_own_and_differ_per_type() -> None:
    assert [f["key"] for f in _run(_helpers(), 'SW_runtimeFields("claude_code")')["ok"]] == ["binary_path", "pass_env"]
    assert [f["key"] for f in _run(_helpers(), 'SW_runtimeFields("codex")')["ok"]] == ["binary_path", "codex_home", "pass_env"]


def test_runtime_draft_config_omits_blank_optionals_and_never_a_credential() -> None:
    # A blank binary_path falls back to the CLI's own name; blank optionals are omitted.
    assert _run(_helpers(), 'SW_runtimeDraftConfig("claude_code", {binaryPath: "", passEnv: ""})')["ok"] == {"binary_path": "claude"}
    # A typed CLI path, a Codex home and a pass-through env are all carried; codex_home is Codex-only.
    assert _run(
        _helpers(),
        'SW_runtimeDraftConfig("codex", {binaryPath: "/opt/codex", codexHome: "~/.cx", passEnv: "A, B"})',
    )["ok"] == {"binary_path": "/opt/codex", "codex_home": "~/.cx", "pass_env": "A, B"}
    # claude_code never sends a codex_home, and no config carries a url or an api key.
    out = _run(_helpers(), 'SW_runtimeDraftConfig("claude_code", {codexHome: "~/.cx", passEnv: "X"})')["ok"]
    assert "codex_home" not in out and "url" not in out and "api_key" not in out


def test_runtime_check_passes_on_a_probe_that_lists_models() -> None:
    out = _run(_helpers(), f"SW_runtimeCheck({{models: {_RUNTIME_MODELS}, runtime: {_RUNTIME_FACTS}}}, null)")["ok"]
    assert out["passed"] is True
    assert out["models"] == [{"name": "sonnet", "context_length": 200000}, {"name": "opus", "context_length": 200000}]
    assert out["runtime"]["logged_in"] is True and out["runtime"]["meets_minimum"] is True


def test_runtime_check_accepts_claude_codes_plain_string_answer() -> None:
    """The backend answers claude_code with the CLI's aliases as PLAIN STRINGS
    (routers/providers.py: list(CLAUDE_CODE_ALIASES)): the wizard's list must name
    them, not render blank options (owner's fresh-install report)."""
    out = _run(_helpers(), f"SW_runtimeCheck({{models: [\"sonnet\", \"opus\", \"haiku\"], runtime: {_RUNTIME_FACTS}}}, null)")["ok"]
    assert out["passed"] is True
    assert [m["name"] for m in out["models"]] == ["sonnet", "opus", "haiku"]


def test_runtime_check_fails_on_each_host_check_result() -> None:
    """A 400 is the check failing; its detail already names what is missing in plain words, so that is the reason."""
    for detail, word in (
        ("claude CLI on h: not installed (looked for 'claude')", "not installed"),
        ("claude CLI on h: version 1.0.0 is below the minimum 2.1.322", "below the minimum"),
        ("claude CLI on h: not logged in (run `claude` on that host once)", "not logged in"),
        ("codex CLI on h: not logged in (run `codex login` on that host once)", "not logged in"),
    ):
        out = _run(_helpers(), f"SW_runtimeCheck(null, {{detail: {json.dumps(detail)}}})")["ok"]
        assert out["passed"] is False, detail
        assert word in out["reason"], (detail, out["reason"])


def test_runtime_check_fails_on_an_answer_with_no_models() -> None:
    out = _run(_helpers(), "SW_runtimeCheck({models: []}, null)")["ok"]
    assert out["passed"] is False and "no models" in out["reason"]


def test_the_resume_plan_with_a_runtime_row_resumes_at_step_two() -> None:
    plan = _run(_helpers(), f"SW_resumePlan([{_RUNTIME_ROW}], [])")["ok"]
    assert plan["step"] == 2 and plan["providerId"] == "llm-claude_code"


def test_step_two_models_come_from_the_saved_runtime_probe() -> None:
    """A reload past step 1 for a runtime row lists the CLI's models from the SAVED-provider probe (like the LLM path)."""
    ctx = _helpers()
    probe_answer = f"{{models: {_RUNTIME_MODELS}, runtime: {_RUNTIME_FACTS}}}"
    ctx.eval(
        "var calls = []; function api(method, path) { calls.push(method + ' ' + path);"
        f" if (path.indexOf('/llm_providers?') === 0) return Promise.resolve({{items: [{_RUNTIME_ROW}]}});"
        " if (path.indexOf('/model_profiles?') === 0) return Promise.resolve({items: []});"
        f" if (path === '/llm_providers/llm-claude_code/discovered_models') return Promise.resolve({probe_answer});"
        " return Promise.reject({status: 404}); }"
    )
    plan = _run(ctx, "SW_loadResume(api)")["ok"]
    assert plan["step"] == 2 and plan["providerId"] == "llm-claude_code"
    assert [m["name"] for m in plan["models"]] == ["sonnet", "opus"]
    assert not any("_discover_models" in c for c in json.loads(ctx.eval("JSON.stringify(calls)")))


def test_the_runtime_gate_gates_advance_on_a_failed_check() -> None:
    """Advance to step 2 only on a passing check; a failed check names what is missing and holds the operator on step 1."""
    src = _src()
    body = src[src.index("function SetupWizardSteps("): src.index("function SetupPredicatesList(")]
    # The button is held off while the last check failed, and re-enabled by the re-check.
    assert 'hostCheck.status === "failed"' in body
    assert "setup-runtime-recheck" in body
    # A passing check is what saves the provider and advances; a refusal is what shows the reason.
    assert "The host check did not pass" in body
    assert "_saveAndAdvance(" in body and "_checkAndAdvance(" in body
