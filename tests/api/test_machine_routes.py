"""The admin machine routes of a remote workspace provider.

``POST /v1/workspace_providers/{id}/join_token`` (a token once, the key gone, the connection dropped),
``GET .../machine`` (status, report, leftovers) and ``DELETE .../machine`` (key and token gone). Every route is
admin only and answers 404 for a provider that is not remote.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from httpx import ASGITransport

from primer.model.runner import RunnerMachine, RunnerReport
from primer.model.workspace import (
    LocalWorkspaceConfig,
    RemoteWorkspaceConfig,
    Workspace as WorkspaceRow,
    WorkspaceProvider,
    WorkspaceProviderType,
)
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.workspace.remote.proof import join_token_hash
from tests.api.conftest import app, fake_provider_registry  # noqa: F401

JOIN_TOKEN_SECONDS = 3600
JOIN_TOKEN_CHARS = 43  # secrets.token_urlsafe(32) is 43 characters


def _remote(provider_id: str, name: str = "office-pc") -> WorkspaceProvider:
    return WorkspaceProvider(
        id=provider_id,
        provider=WorkspaceProviderType.REMOTE,
        config=RemoteWorkspaceConfig(machine_name=name),
    )


def _report(workspace_ids: list[str] | None = None, recent: list[str] | None = None) -> RunnerReport:
    return RunnerReport(
        runner_version="0.1.0", os="darwin", arch="arm64",
        kinds=[{"kind": "container", "available": True, "reason": None}],
        workspace_ids=workspace_ids or [],
        recent_workspace_ids=recent or [],
    )


def _machine(provider_id: str, **overrides) -> RunnerMachine:
    return RunnerMachine(id=provider_id, **overrides)


@pytest.fixture
async def admin(app) -> httpx.AsyncClient:  # noqa: F811
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/v1/auth/register", json={"username": "machineadmin", "password": "machineadminpass1"})
        assert r.status_code == 200, r.text
        yield c


@pytest.fixture
async def user(app, admin) -> httpx.AsyncClient:  # noqa: F811
    from primer.auth.passwords import hash_password
    from primer.model.user import User

    await app.state.storage_provider.get_storage(User).create(
        User(
            id="user-machineuser", username="machineuser",
            password_hash=await hash_password("machineuserpass1"),
            created_at=datetime.now(timezone.utc), role="user",
        )
    )
    c = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    r = await c.post("/v1/auth/login", json={"username": "machineuser", "password": "machineuserpass1"})
    assert r.status_code == 200, r.text
    yield c
    await c.aclose()


async def _seed(app, *rows: WorkspaceProvider) -> None:  # noqa: F811
    for row in rows:
        await app.state.storage_provider.get_storage(WorkspaceProvider).create(row)


def _token(body: dict) -> str:
    assert set(body) == {"token", "expires_at"}, body
    token = body["token"]
    assert isinstance(token, str) and len(token) == JOIN_TOKEN_CHARS, token
    expires = datetime.fromisoformat(body["expires_at"])
    assert expires.tzinfo is not None
    # One hour from now: generous, because the check is a clock difference.
    assert abs((expires - datetime.now(timezone.utc)).total_seconds() - JOIN_TOKEN_SECONDS) < 120
    return token


# ---------------------------------------------------------------------------
# POST .../join_token
# ---------------------------------------------------------------------------


async def test_a_join_token_is_shown_once_and_stored_only_as_a_hash(app, admin) -> None:  # noqa: F811
    await _seed(app, _remote("remote-1"))
    r = await admin.post("/v1/workspace_providers/remote-1/join_token")
    assert r.status_code == 200, r.text
    _token(r.json())
    machine = await app.state.storage_provider.get_storage(RunnerMachine).get("remote-1")
    assert machine is not None
    assert machine.join_token_hash is not None
    assert machine.public_key is None
    # The hash is a SHA-256 hex of the token, and the token itself is nowhere on the row.
    import hashlib
    assert machine.join_token_hash == hashlib.sha256(r.json()["token"].encode()).hexdigest()
    assert r.json()["token"] not in machine.model_dump_json()


async def test_a_second_join_token_replaces_the_first(app, admin) -> None:  # noqa: F811
    await _seed(app, _remote("remote-1"))
    first = (await admin.post("/v1/workspace_providers/remote-1/join_token")).json()
    second = (await admin.post("/v1/workspace_providers/remote-1/join_token")).json()
    assert second["token"] != first["token"]
    machine = await app.state.storage_provider.get_storage(RunnerMachine).get("remote-1")
    import hashlib
    assert machine.join_token_hash == hashlib.sha256(second["token"].encode()).hexdigest()


async def test_a_new_token_removes_the_key_and_drops_the_connection(app, admin) -> None:  # noqa: F811
    await _seed(app, _remote("remote-1"))
    await app.state.storage_provider.get_storage(RunnerMachine).create(
        _machine("remote-1", public_key="machine-key", connection_id="conn-1", last_seen_at=datetime.now(timezone.utc))
    )
    hub = _HubStub()
    app.state.machine_hub = hub
    try:
        r = await admin.post("/v1/workspace_providers/remote-1/join_token")
        assert r.status_code == 200, r.text
        machine = await app.state.storage_provider.get_storage(RunnerMachine).get("remote-1")
        assert machine.public_key is None
        assert machine.connection_id is None
        assert hub.dropped == [("remote-1", 4410)]
    finally:
        del app.state.machine_hub


async def test_the_join_token_never_reaches_the_log(app, admin, caplog) -> None:  # noqa: F811
    await _seed(app, _remote("remote-1"))
    r = await admin.post("/v1/workspace_providers/remote-1/join_token")
    token = r.json()["token"]
    await admin.get("/v1/workspace_providers/remote-1/machine")
    logs = caplog.text
    assert token not in logs


async def test_a_join_token_is_never_returned_before_it_is_stored(app, admin) -> None:  # noqa: F811
    """The write is fenced on the token hash just read. When a concurrent write keeps losing the race, the route
    refuses (409) rather than returning a token that was never stored."""
    await _seed(app, _remote("remote-1"))
    storage = app.state.storage_provider.get_storage(RunnerMachine)
    await storage.create(_machine("remote-1", join_token_hash="original"))
    real = storage.patch_if
    calls = {"n": 0}

    async def clobbering(id, patch=None, **kwargs):
        # Every guarded write is refused (the guard never matches): the race is never won.
        calls["n"] += 1
        return None

    storage.patch_if = clobbering
    try:
        r = await admin.post("/v1/workspace_providers/remote-1/join_token")
        assert r.status_code == 409, r.text
        assert calls["n"] > 1, "the write was retried, not given up on after one attempt"
    finally:
        storage.patch_if = real


async def test_a_delete_wins_over_a_join_that_completes_between_its_read_and_write(app, admin) -> None:  # noqa: F811
    """A join finishes between DELETE's read and its guarded write. The disconnect must win (the row has no key
    afterwards), not answer 204 while leaving the new key in the row."""
    await _seed(app, _remote("remote-1"))
    storage = app.state.storage_provider.get_storage(RunnerMachine)
    await storage.create(_machine("remote-1", join_token_hash="old-hash", public_key="old-key", connection_id="c"))
    real_get = storage.get
    real_patch = storage.patch_if
    fired = {"n": 0}

    async def racing_get(id, **kwargs):
        row = await real_get(id, **kwargs)
        fired["n"] += 1
        if fired["n"] == 1 and row is not None:
            # A join completes right after DELETE read the row: a new key and token are in place.
            await real_patch(
                id,
                {"public_key": "new-key", "join_token_hash": "new-hash", "connection_id": "c2"},
                where={"join_token_hash": ["old-hash"]},
            )
        return row

    storage.get = racing_get
    hub = _HubStub()
    app.state.machine_hub = hub
    try:
        r = await admin.delete("/v1/workspace_providers/remote-1/machine")
        assert r.status_code in (204, 409), r.text
        machine = await real_get("remote-1")
        assert machine is not None
        assert machine.public_key is None, "the disconnect won: the key that joined in between is gone"
        if r.status_code == 204:
            assert hub.dropped == [("remote-1", 4410)], "the connection is dropped only after the write went through"
        else:
            assert hub.dropped == [], "a refused disconnect drops nothing"
    finally:
        storage.get = real_get
        del app.state.machine_hub


async def test_a_post_wins_over_a_key_that_joins_between_its_read_and_write(app, admin) -> None:  # noqa: F811
    """The same race for POST: a key joins between the route's read and its guarded write. Afterwards the row has
    no key, and the stored hash belongs to the token that was returned."""
    await _seed(app, _remote("remote-1"))
    storage = app.state.storage_provider.get_storage(RunnerMachine)
    await storage.create(_machine("remote-1", join_token_hash="old-hash"))
    real_get = storage.get
    real_patch = storage.patch_if
    fired = {"n": 0}

    async def racing_get(id, **kwargs):
        row = await real_get(id, **kwargs)
        fired["n"] += 1
        if fired["n"] == 1 and row is not None:
            await real_patch(id, {"public_key": "sneaked-key", "connection_id": "c2"},
                             where={"join_token_hash": ["old-hash"]})
        return row

    storage.get = racing_get
    try:
        r = await admin.post("/v1/workspace_providers/remote-1/join_token")
        assert r.status_code in (200, 409), r.text
        machine = await real_get("remote-1")
        assert machine is not None
        if r.status_code == 200:
            token = r.json()["token"]
            assert machine.public_key is None, "the new token's write cleared the key that joined in between"
            assert machine.join_token_hash == join_token_hash(token), (
                "the stored hash belongs to the token that was returned"
            )
    finally:
        storage.get = real_get


async def test_a_delete_with_the_guard_always_lost_answers_409(app, admin) -> None:  # noqa: F811
    """DELETE's guarded write is fenced on the token hash just read. When the guard keeps being lost, the route
    answers 409, like POST, and drops no connection."""
    await _seed(app, _remote("remote-1"))
    storage = app.state.storage_provider.get_storage(RunnerMachine)
    await storage.create(_machine("remote-1", join_token_hash="hash", public_key="key", connection_id="c"))
    real_patch = storage.patch_if
    calls = {"n": 0}

    async def clobbering(id, patch=None, **kwargs):
        calls["n"] += 1
        return None

    storage.patch_if = clobbering
    hub = _HubStub()
    app.state.machine_hub = hub
    try:
        r = await admin.delete("/v1/workspace_providers/remote-1/machine")
        assert r.status_code == 409, r.text
        assert calls["n"] > 1, "the write was retried, not given up on after one attempt"
        assert hub.dropped == [], "a refused disconnect drops nothing"
    finally:
        storage.patch_if = real_patch
        del app.state.machine_hub


# ---------------------------------------------------------------------------
# GET .../machine
# ---------------------------------------------------------------------------


async def test_a_machine_that_never_joined_is_never_joined(app, admin) -> None:  # noqa: F811
    await _seed(app, _remote("remote-1"))
    r = await admin.get("/v1/workspace_providers/remote-1/machine")
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "never_joined", "machine_name": "office-pc", "last_seen_at": None, "report": None, "post_quantum_key": None, "leftovers": []}


async def test_a_machine_with_a_token_but_no_key_is_never_joined(app, admin) -> None:  # noqa: F811
    """A join token was issued (a row exists) but the machine never joined: still ``never_joined``, so the
    console's join dialog does not wait on a word that will never come."""
    await _seed(app, _remote("remote-1"))
    await app.state.storage_provider.get_storage(RunnerMachine).create(
        _machine("remote-1", join_token_hash="hash", join_token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    )
    r = await admin.get("/v1/workspace_providers/remote-1/machine")
    assert r.json()["status"] == "never_joined"


async def test_a_machine_that_lost_its_key_is_offline_not_never_joined(app, admin) -> None:  # noqa: F811
    """A machine that joined once (it has a last_seen_at) and lost its key is ``offline``, never "never joined"."""
    await _seed(app, _remote("remote-1"))
    await app.state.storage_provider.get_storage(RunnerMachine).create(
        _machine("remote-1", public_key=None, last_seen_at=datetime.now(timezone.utc) - timedelta(minutes=5))
    )
    r = await admin.get("/v1/workspace_providers/remote-1/machine")
    assert r.json()["status"] == "offline"


async def test_an_online_machine_shows_its_report(app, admin) -> None:  # noqa: F811
    await _seed(app, _remote("remote-1", "laptop"))
    await app.state.storage_provider.get_storage(RunnerMachine).create(
        _machine(
            "remote-1", public_key="k", connection_id="c", owner_url="http://x",
            last_seen_at=datetime.now(timezone.utc), report=_report(["ws-1"], recent=["ws-1"]),
        )
    )
    r = await admin.get("/v1/workspace_providers/remote-1/machine")
    body = r.json()
    assert body["status"] == "online"
    assert body["machine_name"] == "laptop"
    assert body["report"]["runner_version"] == "0.1.0"
    assert body["leftovers"] == []


@pytest.mark.parametrize(("public_key", "answer"), [(None, None), ("an older key", False), ("ml-dsa-65:k", True)])
async def test_the_kind_of_the_key_is_told_and_never_the_key(app, admin, public_key, answer) -> None:  # noqa: F811
    await _seed(app, _remote("remote-1"))
    await app.state.storage_provider.get_storage(RunnerMachine).create(_machine("remote-1", public_key=public_key))
    r = await admin.get("/v1/workspace_providers/remote-1/machine")
    assert r.json()["post_quantum_key"] is answer
    assert public_key is None or public_key not in r.text


async def test_an_offline_machine_is_offline(app, admin) -> None:  # noqa: F811
    await _seed(app, _remote("remote-1"))
    await app.state.storage_provider.get_storage(RunnerMachine).create(
        _machine("remote-1", public_key="k", connection_id="c", last_seen_at=datetime.now(timezone.utc) - timedelta(minutes=5))
    )
    r = await admin.get("/v1/workspace_providers/remote-1/machine")
    assert r.json()["status"] == "offline"


async def test_the_machine_body_never_carries_a_secret(app, admin) -> None:  # noqa: F811
    await _seed(app, _remote("remote-1"))
    await app.state.storage_provider.get_storage(RunnerMachine).create(
        _machine(
            "remote-1", join_token_hash="stored-hash", public_key="stored-key", owner_url="http://owner", connection_id="c"
        )
    )
    r = await admin.get("/v1/workspace_providers/remote-1/machine")
    assert r.status_code == 200, r.text
    assert not [value for value in ("stored-hash", "stored-key", "http://owner") if value in r.text]
    assert not {"join_token_hash", "public_key", "owner_url", "connection_id"} & r.json().keys()


async def test_leftovers_are_report_ids_without_a_workspace_row_on_this_provider(app, admin) -> None:  # noqa: F811
    await _seed(app, _remote("remote-1"))
    await app.state.storage_provider.get_storage(RunnerMachine).create(
        _machine(
            "remote-1", connection_id="c", last_seen_at=datetime.now(timezone.utc),
            report=_report(["ws-1", "ws-2"], recent=[]),
        )
    )
    # ws-1 has a row on THIS provider; ws-2 has none and the machine says it is not recent.
    await app.state.storage_provider.get_storage(WorkspaceRow).create(_workspace("ws-1", "remote-1"))
    r = await admin.get("/v1/workspace_providers/remote-1/machine")
    assert r.json()["leftovers"] == ["ws-2"]


async def test_a_recent_leftover_is_hidden_by_the_machines_own_clock(app, admin) -> None:  # noqa: F811
    """A leftover the machine says it made in the last 10 minutes is not shown: a create still running has no
    row yet, and the machine's own clock is the only honest signal of its age (no primer-side state)."""
    await _seed(app, _remote("remote-1"))
    await app.state.storage_provider.get_storage(RunnerMachine).create(
        _machine(
            "remote-1", connection_id="c", last_seen_at=datetime.now(timezone.utc),
            report=_report(["ws-1"], recent=["ws-1"]),
        )
    )
    r = await admin.get("/v1/workspace_providers/remote-1/machine")
    assert r.json()["leftovers"] == [], "a recent leftover is hidden by the machine's own clock"
    # The same id, once the machine stops calling it recent (older than 10 minutes), is a leftover.
    await app.state.storage_provider.get_storage(RunnerMachine).patch_if(
        "remote-1", {"report": _report(["ws-1"], recent=[]).model_dump(mode="json")},
        where={"connection_id": ["c"]},
    )
    r = await admin.get("/v1/workspace_providers/remote-1/machine")
    assert r.json()["leftovers"] == ["ws-1"]


# ---------------------------------------------------------------------------
# DELETE .../machine
# ---------------------------------------------------------------------------


async def test_a_delete_clears_the_key_and_token_and_keeps_the_row(app, admin) -> None:  # noqa: F811
    """A delete removes the key and token and drops the connection, but the ROW stays (its last seen and report
    are not lost, so a disconnected machine does not read as one that never joined)."""
    await _seed(app, _remote("remote-1"))
    await app.state.storage_provider.get_storage(RunnerMachine).create(
        _machine(
            "remote-1", join_token_hash="hash", public_key="key", connection_id="c",
            last_seen_at=datetime.now(timezone.utc), report=_report([], recent=[]),
        )
    )
    hub = _HubStub()
    app.state.machine_hub = hub
    try:
        r = await admin.delete("/v1/workspace_providers/remote-1/machine")
        assert r.status_code == 204, r.text
        machine = await app.state.storage_provider.get_storage(RunnerMachine).get("remote-1")
        assert machine is not None, "the row stays: only deleting the provider deletes it"
        assert machine.join_token_hash is None
        assert machine.join_token_expires_at is None
        assert machine.public_key is None
        assert machine.connection_id is None
        assert machine.last_seen_at is not None, "the last seen is kept"
        assert machine.report is not None, "the report is kept"
        assert hub.dropped == [("remote-1", 4410)]
    finally:
        del app.state.machine_hub


# ---------------------------------------------------------------------------
# access and the 404 rules
# ---------------------------------------------------------------------------


async def test_every_machine_route_is_admin_only(app, user) -> None:  # noqa: F811
    await _seed(app, _remote("remote-1"))
    assert (await user.post("/v1/workspace_providers/remote-1/join_token")).status_code == 403
    assert (await user.get("/v1/workspace_providers/remote-1/machine")).status_code == 403
    assert (await user.delete("/v1/workspace_providers/remote-1/machine")).status_code == 403


async def test_a_non_remote_provider_answers_404_on_every_route(app, admin) -> None:  # noqa: F811
    await _seed(app, WorkspaceProvider(id="local-1", provider=WorkspaceProviderType.LOCAL, config=LocalWorkspaceConfig(root_path="/srv")))
    assert (await admin.post("/v1/workspace_providers/local-1/join_token")).status_code == 404
    assert (await admin.get("/v1/workspace_providers/local-1/machine")).status_code == 404
    assert (await admin.delete("/v1/workspace_providers/local-1/machine")).status_code == 404


async def test_a_missing_provider_answers_404_on_every_route(app, admin) -> None:  # noqa: F811
    assert (await admin.post("/v1/workspace_providers/nope/join_token")).status_code == 404
    assert (await admin.get("/v1/workspace_providers/nope/machine")).status_code == 404
    assert (await admin.delete("/v1/workspace_providers/nope/machine")).status_code == 404


# ---------------------------------------------------------------------------
# the provider delete hook
# ---------------------------------------------------------------------------


async def test_deleting_a_remote_provider_removes_its_machine_row_and_drops_the_connection(app, admin) -> None:  # noqa: F811
    await _seed(app, _remote("remote-1"))
    await app.state.storage_provider.get_storage(RunnerMachine).create(_machine("remote-1", public_key="k", connection_id="c"))
    hub = _HubStub()
    app.state.machine_hub = hub
    try:
        r = await admin.delete("/v1/workspace_providers/remote-1")
        assert r.status_code == 204, r.text
        assert await app.state.storage_provider.get_storage(RunnerMachine).get("remote-1") is None
        assert hub.dropped == [("remote-1", 4410)]
    finally:
        del app.state.machine_hub


async def test_deleting_a_non_remote_provider_still_works_and_touches_no_machine(app, admin) -> None:  # noqa: F811
    await _seed(app, WorkspaceProvider(id="local-1", provider=WorkspaceProviderType.LOCAL, config=LocalWorkspaceConfig(root_path="/srv")))
    hub = _HubStub()
    app.state.machine_hub = hub
    try:
        r = await admin.delete("/v1/workspace_providers/local-1")
        assert r.status_code == 204, r.text
        assert hub.dropped == []
    finally:
        del app.state.machine_hub


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


class _HubStub:
    """Stands in for the hub of the link: records the drops, drops nothing."""

    def __init__(self) -> None:
        self.dropped: list[tuple[str, int]] = []

    async def drop(self, provider_id: str, code: int) -> None:
        self.dropped.append((provider_id, code))


def _workspace(workspace_id: str, provider_id: str) -> WorkspaceRow:
    from pydantic import SecretStr

    from primer.model.access import Access
    from primer.model.workspace import WorkspaceRuntimeMeta

    return WorkspaceRow(
        id=workspace_id, template_id="t", provider_id=provider_id, access=Access(public=True),
        created_at=datetime.now(timezone.utc),
        runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:1/", token=SecretStr("t")),
    )


def test_the_test_row_shape_is_valid() -> None:
    """The leftover test seeds a WorkspaceRow directly; a model change that breaks it must fail here."""
    row = _workspace("ws-1", "remote-1")
    assert row.id == "ws-1"
    assert row.provider_id == "remote-1"


async def test_the_session_pause_and_resume_fields_are_reachable_on_the_row() -> None:
    """Guard: the resume path reads these three fields; a rename must fail here, not at runtime."""
    session = WorkspaceSession(
        id="s", workspace_id="w", binding=AgentSessionBinding(agent_id="a"),
        status=SessionStatus.PAUSED, pause_requested=False, workspace_refusal="machine offline",
        created_at=datetime.now(timezone.utc),
    )
    assert session.status == SessionStatus.PAUSED
    assert session.pause_requested is False
    assert session.workspace_refusal == "machine offline"