"""S5 P3: explicit seeding and the operator/builder reset affordance."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from primer.bootstrap.defaults import (
    RESERVED_EXPLORER_AGENT,
    RESERVED_PLANNER_AGENT,
    RESERVED_TOOL_RUNNER_AGENT,
    RESERVED_BUILDER_AGENT,
    RESERVED_PRIMER_AGENT,
)
from primer.bootstrap.primer_defaults import (
    PRIMER_PROMPT,
    PRIMER_TOOLS,
)
from primer.bootstrap.prime import shipped_prime_agents_md
from primer.model.agent import Agent, SoftCompaction
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta, WorkspaceTemplate

import logging


async def test_seed_is_idempotent_and_reports_the_setup_state(client, app):
    r = await client.post("/v1/setup/seed")
    assert r.status_code == 200
    body = r.json()
    assert body["errors"] == []
    assert "setup_complete" in body and "setup_missing" in body
    again = await client.post("/v1/setup/seed")
    assert again.json()["created"] == []


async def test_seed_errors_are_redacted_before_they_leave_the_server(
    client, monkeypatch,
):
    async def _failed_pass(*args, **kwargs):
        return SimpleNamespace(
            created=[], skipped=[],
            errors=[(
                "default_workspace",
                "ConnectError('https://host/v1?key=AIzaSECRET', Bearer sk-live-token)",
            )],
        )

    monkeypatch.setattr("primer.api.routers.setup.run_ensure_pass", _failed_pass)
    response = await client.post("/v1/setup/seed")
    assert response.status_code == 200, response.text
    [[step, detail]] = response.json()["errors"]
    assert step == "default_workspace"
    assert "AIzaSECRET" not in detail and "sk-live-token" not in detail
    assert detail.count("[REDACTED]") == 2


async def test_reset_agents_restores_prompt_and_grants(client, app):
    agents = app.state.storage_provider.get_storage(Agent)
    operator = await agents.get(RESERVED_PRIMER_AGENT)
    original_profile = operator.model.profile_id
    operator.system_prompt = ["wrecked"]
    operator.tools = []
    operator.description = "wrecked"
    await agents.update(operator)

    r = await client.post("/v1/setup/reset_agents")
    assert r.status_code == 200
    # Phase 1 widened the reset to the whole base roster.
    assert r.json()["reset"] == [
        RESERVED_PRIMER_AGENT,
        RESERVED_BUILDER_AGENT,
        RESERVED_PLANNER_AGENT,
        RESERVED_EXPLORER_AGENT,
        RESERVED_TOOL_RUNNER_AGENT,
    ]

    restored = await agents.get(RESERVED_PRIMER_AGENT)
    assert restored.system_prompt == list(PRIMER_PROMPT)
    assert restored.tools == list(PRIMER_TOOLS)
    assert restored.description != "wrecked"
    assert restored.model.profile_id == original_profile


async def test_reset_agents_touches_nothing_else(client, app):
    agents = app.state.storage_provider.get_storage(Agent)
    from primer.model.agent import AgentModel

    await agents.create(
        Agent(
            id="agent-mine",
            description="mine",
            model=AgentModel(profile_id="prov--m"),
            system_prompt=["mine"],
        )
    )
    await client.post("/v1/setup/reset_agents")
    mine = await agents.get("agent-mine")
    assert mine.system_prompt == ["mine"] and mine.description == "mine"


async def test_reset_restores_the_soft_compaction_setting(client, app):
    """A seeded row without the setting (a pre-change install) gets it back:
    reset means the default agents as shipped."""
    agents = app.state.storage_provider.get_storage(Agent)
    row = await agents.get(RESERVED_PRIMER_AGENT)
    row.soft_compaction = None
    await agents.update(row)

    r = await client.post("/v1/setup/reset_agents")
    assert r.status_code == 200

    restored = await agents.get(RESERVED_PRIMER_AGENT)
    assert restored.soft_compaction == SoftCompaction(trigger_ratio=0.8)


async def test_reset_keeps_the_setting_off_beneath_a_low_hard_trigger(client, app, caplog):
    """At the shipped threshold the setting would be invalid on the row (the
    agent's validator keeps the soft threshold below the hard trigger): reset
    keeps the stored value and says so, naming the agent and both values."""
    agents = app.state.storage_provider.get_storage(Agent)
    row = await agents.get(RESERVED_PRIMER_AGENT)
    row.compaction_trigger_ratio = 0.8
    row.soft_compaction = None
    await agents.update(row)

    with caplog.at_level(logging.INFO):
        r = await client.post("/v1/setup/reset_agents")
    assert r.status_code == 200

    kept = await agents.get(RESERVED_PRIMER_AGENT)
    assert kept.soft_compaction is None
    assert kept.compaction_trigger_ratio == 0.8
    infos = [
        x for x in caplog.records
        if x.levelno == logging.INFO
        and repr(RESERVED_PRIMER_AGENT) in x.getMessage()
        and "soft compaction" in x.getMessage()
    ]
    assert len(infos) == 1
    assert "0.8" in infos[0].getMessage()


async def test_reset_restores_the_shipped_setting_over_a_persons_value(client, app):
    """A person's tuned threshold is a reset away from the shipped one."""
    agents = app.state.storage_provider.get_storage(Agent)
    row = await agents.get(RESERVED_PRIMER_AGENT)
    row.soft_compaction = SoftCompaction(trigger_ratio=0.5)
    await agents.update(row)

    r = await client.post("/v1/setup/reset_agents")
    assert r.status_code == 200

    restored = await agents.get(RESERVED_PRIMER_AGENT)
    assert restored.soft_compaction == SoftCompaction(trigger_ratio=0.8)


async def _log_in_as_a_plain_user(raw_client, app) -> None:
    """There is no non-admin client fixture; this is the construction
    tests/api/test_rbac_router_wiring.py:20-53 uses, verbatim in shape:
    register the first account (which becomes the admin), seed a second
    row with role='user', then log in as it on the same client so the
    cookie is replaced.
    """
    from primer.auth.passwords import hash_password
    from primer.model.user import User

    r = await raw_client.post(
        "/v1/auth/register",
        json={"username": "testuser", "password": "testpassword"},
    )
    assert r.status_code == 200, r.text
    await app.state.storage_provider.get_storage(User).create(
        User(
            id="user-plain",
            username="plain",
            password_hash=await hash_password("pw-plain-pw"),
            created_at=datetime.now(timezone.utc),
            role="user",
        )
    )
    login = await raw_client.post(
        "/v1/auth/login", json={"username": "plain", "password": "pw-plain-pw"},
    )
    assert login.status_code == 200, login.text


async def test_setup_endpoints_are_admin_only(raw_client, app):
    """A role='user' account is rejected on both endpoints."""
    await _log_in_as_a_plain_user(raw_client, app)

    for path in ("/v1/setup/seed", "/v1/setup/reset_agents"):
        resp = await raw_client.post(path)
        assert resp.status_code == 403, (path, resp.text)
        assert resp.json()["extensions"]["error"] == "forbidden_role"


class _LiveWorkspace:
    def __init__(self, workspace_id):
        self.id = workspace_id
        self.runtime_meta = WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token="stub-token")


class _Files:
    """A live workspace handle with an in-memory root: ``file_info`` raises NotFoundError for a missing path, ``write_file`` stores."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    async def file_info(self, path):
        from primer.model.except_ import NotFoundError

        if path not in self.files:
            raise NotFoundError(f"{path!r} not found")
        return path

    async def write_file(self, path, content):
        self.files[path] = content


class _RecordingRegistry:
    """Materialises anything and notes which template and id it was asked for; serves one live handle per id."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str | None]] = []
        self.live: dict[str, _Files] = {}

    async def materialise(self, *, template, overrides=None, workspace_id=None):
        self.seen.append((template.id, workspace_id))
        return _LiveWorkspace(workspace_id)

    async def get_workspace(self, workspace_id):
        return self.live.setdefault(workspace_id, _Files())


async def _template(app, template_id: str, provider_id: str) -> None:
    await app.state.storage_provider.get_storage(WorkspaceTemplate).create(
        WorkspaceTemplate(id=template_id, description=template_id, provider_id=provider_id, backend={"kind": "local"})
    )


async def test_seed_uses_the_configured_default_template(client, app):
    """The route hands the ensure pass the deployment's ``default_workspace_template``.

    It used to pass nothing, so the pass fell back to ``local-default`` whatever the config said, and a Kubernetes
    deployment's re-run seed (the wizard's last step) put its default workspace on the API pod's own disk.
    """
    sp = app.state.storage_provider
    await _template(app, "local-default", "local")
    await _template(app, "cluster-default", "k3s")
    registry = _RecordingRegistry()
    app.state.workspace_registry = registry
    app.state.config.default_workspace_template = "cluster-default"

    r = await client.post("/v1/setup/seed")

    assert r.status_code == 200, r.text
    assert "prime" in r.json()["created"]
    row = await sp.get_storage(Workspace).get("prime")
    assert (row.template_id, row.provider_id, row.name) == ("cluster-default", "k3s", "prime")
    assert registry.seen == [("cluster-default", "prime")]
    assert (await sp.get_system_state()).default_workspace_id == "prime"
    # The same seed writes prime's shipped agents.md into the workspace it created (pivot P2 task 9).
    assert r.json()["errors"] == []
    assert registry.live["prime"].files == {"agents.md": shipped_prime_agents_md()}


async def test_seed_without_a_configured_template_uses_the_reserved_local_one(client, app):
    await _template(app, "local-default", "local")
    registry = _RecordingRegistry()
    app.state.workspace_registry = registry
    r = await client.post("/v1/setup/seed")
    assert r.status_code == 200, r.text
    assert registry.seen == [("local-default", "prime")]


async def test_seed_defers_the_default_workspace_when_the_configured_template_is_absent(client, app):
    """A typo'd template must not silently seed onto local instead: nothing is created and nothing is recorded."""
    await _template(app, "local-default", "local")
    registry = _RecordingRegistry()
    app.state.workspace_registry = registry
    app.state.config.default_workspace_template = "no-such-template"
    r = await client.post("/v1/setup/seed")
    assert r.status_code == 200, r.text
    assert "prime" not in r.json()["created"]
    assert registry.seen == []
    assert "default_workspace" in r.json()["setup_missing"]
    assert (await app.state.storage_provider.get_system_state()).default_workspace_id is None


async def test_seed_adopts_a_legacy_primer_workspace(client, app):
    """An install that predates the record keeps its ``primer`` workspace: the re-run seed adopts it and creates nothing."""
    sp = app.state.storage_provider
    await _template(app, "local-default", "local")
    registry = _RecordingRegistry()
    app.state.workspace_registry = registry
    await sp.get_storage(Workspace).create(Workspace(
        id="primer", name="primer", template_id="local-default", provider_id="local",
        created_at=datetime.now(timezone.utc),
        runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token="t"),
    ))
    r = await client.post("/v1/setup/seed")
    assert r.status_code == 200, r.text
    assert registry.seen == []
    assert (await sp.get_storage(Workspace).get("primer")).name == "prime"
    assert await sp.get_storage(Workspace).get("prime") is None
    assert (await sp.get_system_state()).default_workspace_id == "primer"
    assert "default_workspace" not in r.json()["setup_missing"]
    # The adopted workspace gets prime's agents.md under its own id; no "prime" workspace is touched.
    assert r.json()["errors"] == []
    assert registry.live["primer"].files == {"agents.md": shipped_prime_agents_md()}
    assert "prime" not in registry.live


async def test_reset_agents_iterates_the_factory_mapping(client, app, monkeypatch):
    """Audit G7-11: the reset's roster is SEEDED_AGENT_FACTORIES, not a list of its own."""
    from primer.bootstrap.primer_defaults import (
        SEEDED_AGENT_FACTORIES,
        tool_runner_agent,
    )

    def probe(profile_id: str) -> Agent:
        return tool_runner_agent(profile_id).model_copy(
            update={"id": "probe-agent", "system_prompt": ["probe"]},
        )

    monkeypatch.setitem(SEEDED_AGENT_FACTORIES, "probe-agent", probe)

    r = await client.post("/v1/setup/reset_agents")
    assert r.status_code == 200, r.text
    assert r.json()["reset"] == list(SEEDED_AGENT_FACTORIES)
    probe_row = await app.state.storage_provider.get_storage(Agent).get("probe-agent")
    assert probe_row.system_prompt == ["probe"]


# ---- POST /v1/setup/reset_prime_instructions (pivot P2 task 10) ------------------------------------------------------------------


async def _recorded_prime(app, *, agents_md: bytes | None = b"mine") -> _RecordingRegistry:
    """A recorded ``prime`` row on the stub backend, its agents.md edited by a person."""
    sp = app.state.storage_provider
    await sp.get_storage(Workspace).create(Workspace(
        id="prime", name="prime", template_id="local-default", provider_id="local",
        created_at=datetime.now(timezone.utc),
        runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token="t"),
    ))
    await sp.set_default_workspace_id("prime")
    registry = _RecordingRegistry()
    app.state.workspace_registry = registry
    if agents_md is not None:
        (await registry.get_workspace("prime")).files["agents.md"] = agents_md
    return registry


async def test_reset_prime_instructions_rewrites_agents_md(client, app):
    registry = await _recorded_prime(app)
    r = await client.post("/v1/setup/reset_prime_instructions")
    assert r.status_code == 200, r.text
    assert r.json() == {"workspace_id": "prime", "path": "agents.md", "bytes": len(shipped_prime_agents_md()), "shadows": None}
    assert registry.live["prime"].files == {"agents.md": shipped_prime_agents_md()}


async def test_reset_prime_instructions_says_when_it_shadows_AGENTS_md(client, app):
    registry = await _recorded_prime(app, agents_md=None)
    (await registry.get_workspace("prime")).files["AGENTS.md"] = b"the team's own"
    r = await client.post("/v1/setup/reset_prime_instructions")
    assert r.status_code == 200, r.text
    assert r.json()["shadows"] == "AGENTS.md"
    assert registry.live["prime"].files == {"AGENTS.md": b"the team's own", "agents.md": shipped_prime_agents_md()}


async def test_reset_prime_instructions_is_admin_only(raw_client, app):
    registry = await _recorded_prime(app)
    await _log_in_as_a_plain_user(raw_client, app)
    resp = await raw_client.post("/v1/setup/reset_prime_instructions")
    assert resp.status_code == 403, resp.text
    assert resp.json()["extensions"]["error"] == "forbidden_role"
    assert registry.live["prime"].files == {"agents.md": b"mine"}


async def test_reset_prime_instructions_without_a_default_workspace_is_a_404(client, app):
    assert (await app.state.storage_provider.get_system_state()).default_workspace_id is None
    r = await client.post("/v1/setup/reset_prime_instructions")
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "no default workspace is recorded"


async def test_reset_prime_instructions_that_times_out_is_a_503(client, app, monkeypatch):
    """A backend that does not answer within the bound: 503 (the write, given up on, may still land with the shipped bytes)."""
    import asyncio

    from primer.bootstrap import prime as prime_module

    monkeypatch.setattr(prime_module, "PRIME_AGENTS_MD_CHECK_TIMEOUT_S", 0.05)
    registry = await _recorded_prime(app)

    async def _hung(path, content):
        await asyncio.Event().wait()

    registry.live["prime"].write_file = _hung
    async with asyncio.timeout(5):
        r = await client.post("/v1/setup/reset_prime_instructions")
    assert r.status_code == 503, r.text
    assert "within" in r.json()["detail"]


async def test_reset_prime_instructions_answers_500_for_any_other_failure(client, app):
    """503 is only for a missing workspace registry and the reset's own timeout; a runtime error (a symlink loop) is a 500, through the
    app's catch-all handler (the transport is told not to re-raise it, as a real server would not)."""
    import httpx
    from httpx import ASGITransport

    registry = await _recorded_prime(app)

    async def _loop(path, content):
        raise RuntimeError("Symlink loop from '/ws/prime/agents.md'")

    registry.live["prime"].write_file = _loop
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test", cookies=client.cookies,
    ) as served:
        r = await served.post("/v1/setup/reset_prime_instructions")
    assert r.status_code == 500, r.text
    assert r.headers["content-type"].startswith("application/problem+json")


async def test_reset_prime_instructions_is_in_the_schema_with_its_errors(client, app):
    op = app.openapi()["paths"]["/v1/setup/reset_prime_instructions"]["post"]
    assert op["summary"] == "Rewrite prime's agents.md with the shipped version"
    assert {"200", "400", "404", "409", "500", "503"} <= set(op["responses"])


async def test_on_a_real_workspace_the_seed_keeps_an_edit_and_only_the_reset_restores_it(client, app, tmp_path):
    """The journey on the production shape: the test app's real ``WorkspaceRegistry`` over a local provider. The seed creates prime and
    writes the shipped file; a person edits it; a second seed (a boot) keeps the edit; the reset restores the shipped text."""
    from primer.bootstrap.defaults import RESERVED_LOCAL_WORKSPACE_PROVIDER
    from primer.model.workspace import LocalWorkspaceConfig, WorkspaceProvider, WorkspaceProviderType

    await _template(app, "local-default", RESERVED_LOCAL_WORKSPACE_PROVIDER)
    await app.state.storage_provider.get_storage(WorkspaceProvider).create(WorkspaceProvider(
        id=RESERVED_LOCAL_WORKSPACE_PROVIDER,
        provider=WorkspaceProviderType.LOCAL,
        config=LocalWorkspaceConfig(root_path=str(tmp_path / "ws")),
    ))
    registry = app.state.workspace_registry

    first = await client.post("/v1/setup/seed")
    assert first.status_code == 200 and first.json()["errors"] == [], first.text
    assert "prime" in first.json()["created"]
    ws = await registry.get_workspace("prime")
    assert await ws.read_file("agents.md") == shipped_prime_agents_md()

    await ws.write_file("agents.md", b"edited by a person")
    again = await client.post("/v1/setup/seed")
    assert again.status_code == 200 and again.json()["errors"] == [], again.text
    assert await ws.read_file("agents.md") == b"edited by a person"

    reset = await client.post("/v1/setup/reset_prime_instructions")
    assert reset.status_code == 200, reset.text
    assert await ws.read_file("agents.md") == shipped_prime_agents_md()


async def test_reset_agents_keeps_a_share_that_lands_between_its_read_and_write(client, app):
    """GS-22: the reset patches only its three fields, fenced on access.rev, so a concurrent share is not overwritten."""
    from primer.model.access import Access

    agents = app.state.storage_provider.get_storage(Agent)
    real_get = agents.get
    shared = {"done": False}

    async def get_then_share(agent_id, *a, **kw):
        row = await real_get(agent_id, *a, **kw)
        if agent_id == RESERVED_PRIMER_AGENT and not shared["done"]:
            shared["done"] = True
            await agents.patch_if(
                agent_id,
                {"access": Access(owners=row.access.owners, grants={"u-friend": "read"}, rev=row.access.rev + 1).model_dump(mode="json")},
                where={("access", "rev"): [row.access.rev]},
            )
        return row

    agents.get = get_then_share
    try:
        r = await client.post("/v1/setup/reset_agents")
    finally:
        del agents.get
    assert r.status_code == 200, r.text
    operator = await real_get(RESERVED_PRIMER_AGENT)
    assert operator.access.grants == {"u-friend": "read"}
    assert operator.system_prompt == list(PRIMER_PROMPT)


async def test_live_check_reads_the_default_profiles_provider_by_id(client, app, monkeypatch):
    """GS-25: the provider is one `get`, not a page of the listing, and nothing else is probed."""
    from primer.api.routers import setup as setup_router
    from primer.model.provider import LLMProvider
    from tests._support.model_profiles import seed_profile
    from tests.api.test_model_profiles_router import _seed_provider

    await _seed_provider(client, "live-prov")
    profile_id = await seed_profile(client, "live-prov", "live-model")
    sp = app.state.storage_provider
    calls = {"list": 0, "get": 0, "probed": []}

    class Counting:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        async def list(self, *a, **kw):
            calls["list"] += 1
            return await self._inner.list(*a, **kw)

        async def get(self, *a, **kw):
            calls["get"] += 1
            return await self._inner.get(*a, **kw)

    class Provider:
        def get_storage(self, model):
            inner = sp.get_storage(model)
            return Counting(inner) if model is LLMProvider else inner

    async def probe(*, provider_id, providers):
        calls["probed"].append(provider_id)

    async def default_id(_sp):
        return profile_id

    monkeypatch.setattr(setup_router, "discover_saved_llm_models", probe)
    monkeypatch.setattr(setup_router, "default_profile_id", default_id)
    ok, _ = await setup_router._live_llm_provider_check(Provider())
    assert ok and calls == {"list": 0, "get": 1, "probed": ["live-prov"]}
