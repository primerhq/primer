"""First-boot wizard, agent-runtime path: the install can be seeded on a Claude Code or Codex runtime.

The step-1 provider select offers a second path (the two agent runtimes). Its fields are the CLI's own
(no Base URL, no API key) and the model discovery IS the live host check: a pass lists the CLI's models
and advances in the same press, a refusal (not installed / below the minimum / not logged in) names what
is missing in plain words and holds the operator on step 1 with a re-check.

A real-DOM journey. The shared ui_e2e install is already set up, so the setup API is played by a small
in-test fake behind ``page.route`` (only the endpoints the wizard reads are answered); everything else
goes to the real server, exactly as in the LLM-path journey.
"""

from __future__ import annotations

import json
from urllib.parse import urlparse

from tests.ui_e2e._shell_helpers import open_setup_wizard

_RUNTIME_MODELS = [
    {"name": "sonnet", "context_length": 200000},
    {"name": "opus", "context_length": 200000},
    {"name": "haiku", "context_length": 200000},
]
_RUNTIME_FACTS = {"installed": True, "version": "2.1.322", "logged_in": True, "meets_minimum": True, "host": "e2e-host"}
_NOT_LOGGED_IN = "claude CLI on e2e-host: not logged in (run `claude` on that host once)"


class _FakeRuntimeSetupApi:
    """The slice of the setup API the runtime path uses, with the real probe's conflict and refusal semantics."""

    def __init__(self, host_ok: bool = True) -> None:
        self.host_ok = host_ok
        self.providers: list[dict] = []
        self.profiles: list[dict] = []
        self.seeded = False
        self.calls: list[str] = []

    @property
    def complete(self) -> bool:
        return bool(self.providers and self.profiles and self.seeded)

    def _predicates(self) -> list[dict]:
        provider_ok = bool(self.providers) and self.host_ok
        return [
            {"key": "llm_provider", "label": "LLM provider responds", "ok": provider_ok,
             "detail": None if provider_ok else "no LLM provider configured" if not self.providers else "not logged in"},
            {"key": "model_profile", "label": "Model profile registered", "ok": bool(self.profiles), "detail": None},
            {"key": "default_workspace", "label": "Default workspace reachable", "ok": True, "detail": None},
            {"key": "operator_agent", "label": "Operator agent seeded", "ok": self.seeded, "detail": None},
            {"key": "builder_agent", "label": "Builder agent seeded", "ok": self.seeded, "detail": None},
            {"key": "system_collection", "label": "System collection exists", "ok": True, "detail": None},
        ]

    def handle(self, route) -> None:
        request = route.request
        path = urlparse(request.url).path
        method = request.method
        body = request.post_data_json if request.post_data else None

        def reply(status: int, payload) -> None:
            route.fulfill(status=status, content_type="application/json", body=json.dumps(payload))

        if path == "/v1/auth/status":
            missing = [p["key"] for p in self._predicates() if not p["ok"]]
            return reply(200, {"has_user": True, "authenticated": True, "username": "e2e", "role": "admin",
                               "must_change_password": False, "setup_complete": self.complete, "setup_missing": missing})
        if path == "/v1/setup/state":
            return reply(200, {"complete": self.complete, "predicates": self._predicates()})
        if path == "/v1/setup/seed" and method == "POST":
            self.calls.append("POST /setup/seed")
            self.seeded = True
            return reply(200, {})
        if path == "/v1/llm_providers/_discover_models" and method == "POST":
            self.calls.append("POST /llm_providers/_discover_models")
            if not self.host_ok:
                return reply(400, {"type": "/errors/bad-request", "title": "Bad Request", "status": 400, "detail": _NOT_LOGGED_IN})
            return reply(200, {"models": _RUNTIME_MODELS, "runtime": _RUNTIME_FACTS})
        if path == "/v1/llm_providers" and method == "GET":
            return reply(200, {"items": self.providers, "total": len(self.providers)})
        if path == "/v1/llm_providers" and method == "POST":
            self.calls.append("POST /llm_providers")
            if any(p["id"] == body["id"] for p in self.providers):
                return reply(409, {"type": "/errors/conflict", "title": "Conflict", "status": 409, "detail": "already exists"})
            self.providers.append(body)
            return reply(201, body)
        if path == "/v1/model_profiles" and method == "GET":
            return reply(200, {"items": self.profiles, "total": len(self.profiles)})
        if path == "/v1/model_profiles" and method == "POST":
            self.calls.append("POST /model_profiles")
            self.profiles.append(body)
            return reply(201, body)
        return route.fallback()


def _step_text(page) -> str:
    return page.locator(".setup-progress").inner_text().strip()


def test_the_runtime_path_checks_the_host_then_finishes(page, console_url: str) -> None:
    api = _FakeRuntimeSetupApi(host_ok=True)
    page.route("**/v1/**", api.handle)
    open_setup_wizard(page, console_url)
    assert "step 1 of 2" in _step_text(page).lower()

    # Pick the agent-runtime path: the LLM url/key fields are replaced by the CLI's own fields.
    page.locator("#setup-type").select_option("claude_code")
    page.locator("#setup-cli-path").wait_for(state="visible")
    assert page.locator("#setup-url").count() == 0, "a runtime offers no Base URL field"
    assert page.locator("#setup-key").count() == 0, "a runtime offers no API key field"

    # The check is the probe; a pass lists the CLI's aliases and advances in the same press.
    page.get_by_role("button", name="Check this host and list models").click()
    page.locator("#setup-model").wait_for(state="visible", timeout=10_000)
    assert "step 2 of 2" in _step_text(page).lower()
    options = page.locator("#setup-model option").all_inner_texts()
    assert options == [m["name"] for m in _RUNTIME_MODELS], "step 2 lists the CLI's own models"

    # The saved row is the runtime's: the CLI's config, and no credential of any kind.
    assert [p["id"] for p in api.providers] == ["llm-claude_code"]
    assert api.providers[0]["provider"] == "claude_code"
    assert "api_key" not in (api.providers[0].get("config") or {})
    assert "url" not in (api.providers[0].get("config") or {})

    page.get_by_role("button", name="Finish setup").click()
    page.get_by_test_id("setup-gate-enter").wait_for(state="visible", timeout=15_000)
    assert [p["model_name"] for p in api.profiles] == ["sonnet"]
    assert "POST /llm_providers" in api.calls and api.calls.count("POST /llm_providers") == 1, "the provider was saved once"


def test_the_runtime_path_gates_on_a_failed_host_check(page, console_url: str) -> None:
    """A refused host check (not logged in) names what is missing in plain words and holds the operator on step 1."""
    api = _FakeRuntimeSetupApi(host_ok=False)
    page.route("**/v1/**", api.handle)
    open_setup_wizard(page, console_url)
    page.locator("#setup-type").select_option("claude_code")
    page.locator("#setup-cli-path").wait_for(state="visible")

    page.get_by_role("button", name="Check this host and list models").click()
    banner = page.locator(".auth-banner").inner_text()
    assert "not logged in" in banner, "the host check's plain-words reason is shown"
    assert "step 1 of 2" in _step_text(page).lower(), "a failed check does not advance to step 2"
    assert page.locator("#setup-model").count() == 0, "no model list until the check passes"
    # The connect button is held off, and a re-check is offered.
    assert page.get_by_role("button", name="Check this host and list models").is_disabled()
    assert page.get_by_test_id("setup-runtime-recheck").count() == 1


def test_a_runtime_row_that_stopped_passing_rechecks_from_the_failed_gate(page, console_url: str) -> None:
    """The re-check re-runs the probe; once the host passes it advances with the CLI's models (the same button flow as a fresh check)."""
    api = _FakeRuntimeSetupApi(host_ok=False)
    page.route("**/v1/**", api.handle)
    open_setup_wizard(page, console_url)
    page.locator("#setup-type").select_option("claude_code")
    page.get_by_role("button", name="Check this host and list models").click()
    assert page.get_by_role("button", name="Check this host and list models").is_disabled()

    # The operator logs the CLI in; the re-check now passes and advances.
    api.host_ok = True
    page.get_by_test_id("setup-runtime-recheck").click()
    page.locator("#setup-model").wait_for(state="visible", timeout=10_000)
    assert "step 2 of 2" in _step_text(page).lower()
    assert [p["id"] for p in api.providers] == ["llm-claude_code"]
