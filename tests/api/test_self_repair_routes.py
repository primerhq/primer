"""Self-repair REST routes (spec 5.5 and 5.9, plan Task 6): the remote-action preference, the applied patches and the status, all admin only.

The preference singleton is seeded the way the lifespan seeds it (``_bootstrap_self_repair``); the patch routes drive a real
:class:`PatchStore` rooted at a temporary package directory, swapped onto ``app.state`` the way the lifespan constructs it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from primer.api._app_bootstrap import _bootstrap_self_repair
from primer.diagnostics import restart
from primer.diagnostics.patches import PatchStore, Verification
from primer.diagnostics.restart import RestartTicket

PREFERENCE = "/v1/self_repair/preference"
PATCHES = "/v1/self_repair/patches"
STATUS = "/v1/self_repair/status"

DIFF = (
    "--- a/mod.py\n"
    "+++ b/mod.py\n"
    "@@ -1,2 +1,2 @@\n"
    " x = 1\n"
    "-y = 2\n"
    "+y = 22\n"
)
VERIFICATION = Verification(workspace_id="ws", command="pytest", result="ok")

#: Every route of the subsystem, for the non-admin matrix.
ROUTES = [
    ("get", PREFERENCE, None),
    ("put", PREFERENCE, {"remote_action": "issue"}),
    ("get", PATCHES, None),
    ("post", f"{PATCHES}/nope/revert", None),
    ("get", STATUS, None),
]


@pytest.fixture
async def seeded(app):
    """The preference singleton, the way the lifespan materialises it."""
    await _bootstrap_self_repair(app.state.storage_provider)
    return app


@pytest.fixture
def store(app, tmp_path: Path) -> PatchStore:
    """A real patch store rooted at a temporary package, wired like the lifespan does."""
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "mod.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    patch_store = PatchStore(root, tmp_path / "patches")
    app.state.self_repair_patch_store = patch_store
    return patch_store


@pytest.mark.asyncio
async def test_the_preference_defaults_to_ask_on_a_fresh_install(seeded, client) -> None:
    r = await client.get(PREFERENCE)

    assert r.status_code == 200, r.text
    assert r.json() == {"remote_action": "ask"}


@pytest.mark.asyncio
async def test_the_preference_survives_a_reread(seeded, client) -> None:
    put = await client.put(PREFERENCE, json={"remote_action": "issue"})

    assert put.status_code == 200, put.text
    assert put.json() == {"remote_action": "issue"}
    got = await client.get(PREFERENCE)
    assert got.status_code == 200, got.text
    assert got.json() == {"remote_action": "issue"}


@pytest.mark.asyncio
async def test_an_invalid_remote_action_is_422_and_changes_nothing(seeded, client) -> None:
    r = await client.put(PREFERENCE, json={"remote_action": "yolo"})

    assert r.status_code == 422, r.text
    got = await client.get(PREFERENCE)
    assert got.status_code == 200, got.text
    assert got.json() == {"remote_action": "ask"}


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "restricted"])
@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=["get-preference", "put-preference", "get-patches", "revert", "status"])
async def test_a_non_admin_is_refused_on_every_route(
    app, raw_client, store, role: str, method: str, path: str, body: dict | None
) -> None:
    """System configuration is admin only: the router mounts with the admin gate, like every provider router."""
    from tests.api.test_require_user_admin import _login, _seed

    await _seed(app, uid=f"u-{role}", username=role, role=role)
    await _login(raw_client, role)

    r = await raw_client.request(method, path, json=body)

    assert r.status_code == 403, r.text
    assert r.json()["extensions"]["error"] == "forbidden_role"


@pytest.mark.asyncio
async def test_an_anonymous_caller_is_refused(raw_client, store) -> None:
    r = await raw_client.get(PREFERENCE)

    assert r.status_code == 401, r.text
    assert r.json()["extensions"]["error"] == "auth_required"


@pytest.mark.asyncio
async def test_revert_of_an_unknown_patch_id_is_404(client, store) -> None:
    r = await client.post(f"{PATCHES}/nope/revert")

    assert r.status_code == 404, r.text
    assert r.json()["extensions"]["error"] == "unknown_patch_id"


@pytest.mark.asyncio
async def test_revert_of_a_changed_file_is_409_naming_the_file(client, store, tmp_path: Path) -> None:
    root = tmp_path / "pkg"
    record = store.apply(DIFF, VERIFICATION, "sess-1")
    (root / "mod.py").write_text("x = 1\ny = 999\n", encoding="utf-8")

    r = await client.post(f"{PATCHES}/{record.id}/revert")

    assert r.status_code == 409, r.text
    problem = r.json()
    assert problem["extensions"]["error"] == "patch_conflict"
    assert problem["extensions"]["changed"] == ["mod.py"]
    assert "mod.py" in problem["detail"]
    assert (root / "mod.py").read_text(encoding="utf-8") == "x = 1\ny = 999\n"


@pytest.mark.asyncio
async def test_revert_of_a_live_patch_succeeds_and_lists_as_reverted(
    client, store, tmp_path: Path
) -> None:
    root = tmp_path / "pkg"
    record = store.apply(DIFF, VERIFICATION, "sess-1")

    r = await client.post(f"{PATCHES}/{record.id}/revert")

    assert r.status_code == 200, r.text
    assert r.json()["patch"]["state"] == "reverted"
    assert (root / "mod.py").read_text(encoding="utf-8") == "x = 1\ny = 2\n"
    listed = await client.get(PATCHES)
    assert listed.status_code == 200, listed.text
    assert [row["id"] for row in listed.json()["patches"]] == [record.id]
    assert listed.json()["patches"][0]["state"] == "reverted"


@pytest.mark.asyncio
async def test_revert_of_a_reverted_patch_is_409_not_live(client, store) -> None:
    record = store.apply(DIFF, VERIFICATION, "sess-1")
    await client.post(f"{PATCHES}/{record.id}/revert")

    r = await client.post(f"{PATCHES}/{record.id}/revert")

    assert r.status_code == 409, r.text
    assert r.json()["extensions"]["error"] == "patch_not_live"
    assert "not live" in r.json()["detail"]


@pytest.mark.asyncio
async def test_stored_agent_text_leaves_the_routes_masked(
    client, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manifest's verification and the restart reason are free-form agent text: masked on the way out (review A, Minor 1)."""
    token = "secret-token-0123456789"
    record = store.apply(
        DIFF,
        Verification(
            workspace_id="ws",
            command=f"pytest --key=Bearer {token}",
            result=f"1 passed, key was Bearer {token}",
        ),
        "sess-1",
    )
    monkeypatch.setattr(
        restart,
        "_last",
        RestartTicket(requested_at=datetime.now(UTC), reason=f"patch {record.id} Bearer {token}", pid=42),
    )

    listed = await client.get(PATCHES)
    assert listed.status_code == 200, listed.text
    assert token not in listed.text, "the manifest's verification must leave masked"
    verification = listed.json()["patches"][0]["verification"]
    assert "[REDACTED]" in verification["command"], verification
    assert "[REDACTED]" in verification["result"], verification
    assert verification["workspace_id"] == "ws"

    reverted = await client.post(f"{PATCHES}/{record.id}/revert")
    assert reverted.status_code == 200, reverted.text
    assert token not in reverted.text, "the revert's record must leave masked"

    status = await client.get(STATUS)
    assert status.status_code == 200, status.text
    assert token not in status.text, "the restart reason must leave masked"
    assert "[REDACTED]" in status.json()["last_restart"]["reason"]


@pytest.mark.asyncio
async def test_get_patches_carries_the_verification_and_the_session_link(
    client, store
) -> None:
    record = store.apply(DIFF, VERIFICATION, "sess-1")

    r = await client.get(PATCHES)

    assert r.status_code == 200, r.text
    row = r.json()["patches"][0]
    assert row["id"] == record.id
    assert row["state"] == "live"
    assert row["session_id"] == "sess-1"
    assert row["verification"] == {"workspace_id": "ws", "command": "pytest", "result": "ok"}


@pytest.mark.asyncio
async def test_status_reports_the_installation_and_the_last_restart(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = await client.get(STATUS)

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["last_restart"] is None
    assert body["installation"]["upstream_repo"] == "primerhq/primer"
    assert "data_dir" in body["installation"]
    assert "storage_kind" in body["installation"]

    ticket = RestartTicket(requested_at=datetime.now(UTC), reason="a patch", pid=42)
    monkeypatch.setattr(restart, "_last", ticket)

    r2 = await client.get(STATUS)

    assert r2.status_code == 200, r2.text
    assert r2.json()["last_restart"] == {
        "requested_at": ticket.requested_at.isoformat().replace("+00:00", "Z"),
        "reason": "a patch",
        "pid": 42,
    }
