"""A1: an admin can re-point a workspace at another template (the default workspace off reserved local-default).

Spec: docs/spec-and-plan.md, A1. The built-in ``local-default`` template is reserved and immutable, so no
config-only path exists to give the default (``wsprime`` / ``ws-<user id>``) workspace a privileged template.
This suite states the behaviour the new admin route must have:

* (a) an admin re-points a workspace from reserved ``local-default`` to a privileged template; the row reflects
  it (template id, snapshot, provider, the row goes back to ``pending`` for re-materialisation);
* (b) the reserved-id protections stay: reserved templates are still not created/updated/deleted, and a
  workspace may still be re-pointed AT a reserved template (re-pointing does not weaken the protection);
* (c) a non-admin gets ``type=forbidden`` / 403.
"""
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest
from httpx import ASGITransport

from primer.auth.passwords import hash_password
from primer.bootstrap.defaults import (
    RESERVED_LOCAL_WORKSPACE_TEMPLATE,
    RESERVED_WORKSPACE_TEMPLATES,
    RESERVED_WORKSPACE_PROVIDERS,
)
from primer.model.user import User
from primer.model.workspace import Workspace, WorkspaceTemplate


class _Live:
    def __init__(self, workspace_id):
        self.id = workspace_id
        from primer.model.workspace import WorkspaceRuntimeMeta

        self.runtime_meta = WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token="t")


@pytest.fixture
async def seeded(app):
    """The reserved template/provider rows plus a privileged template a workspace can be re-pointed to."""
    from primer.model.workspace import WorkspaceProvider

    sp = app.state.storage_provider
    if await sp.get_storage(WorkspaceTemplate).get(RESERVED_LOCAL_WORKSPACE_TEMPLATE) is None:
        await sp.get_storage(WorkspaceTemplate).create(
            WorkspaceTemplate(**RESERVED_WORKSPACE_TEMPLATES[RESERVED_LOCAL_WORKSPACE_TEMPLATE])
        )
    if await sp.get_storage(WorkspaceProvider).get("local") is None:
        await sp.get_storage(WorkspaceProvider).create(
            WorkspaceProvider(**RESERVED_WORKSPACE_PROVIDERS["local"])
        )
    # A privileged local template (backend.privileged is an admin-only field).
    privileged = WorkspaceTemplate(
        id="tpl-privileged",
        description="Privileged local template for the re-point tests.",
        provider_id="local",
        backend={"kind": "local", "privileged": True},
        access={"public": True},
    )
    await sp.get_storage(WorkspaceTemplate).create(privileged)
    return sp


@pytest.fixture
async def materialise_stub(app, monkeypatch):
    calls: list[str] = []

    async def materialise(*, template, overrides=None, workspace_id=None, person=None):
        calls.append(workspace_id or "auto")
        return _Live(workspace_id or "auto")

    monkeypatch.setattr(app.state.workspace_registry, "materialise", materialise)
    return calls


async def _user_client(app, user_id: str, role: str, password: str = "pw-for-tests-123") -> httpx.AsyncClient:
    await app.state.storage_provider.get_storage(User).create(User(
        id=user_id, username=user_id, password_hash=await hash_password(password),
        created_at=datetime.now(timezone.utc), role=role))
    return httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test"), password


async def _seed_workspace(app, workspace_id: str) -> Workspace:
    sp = app.state.storage_provider
    row = Workspace(
        id=workspace_id,
        template_id=RESERVED_LOCAL_WORKSPACE_TEMPLATE,
        template_snapshot=None,
        provider_id="local",
        created_at=datetime.now(timezone.utc),
        runtime_meta={"url": "ws://127.0.0.1:5959", "token": "t"},
        access={"owner": "admin-1"},
    )
    await sp.get_storage(Workspace).create(row)
    return row


async def test_admin_repoints_workspace_to_privileged_template(app, seeded, materialise_stub):
    """(a) An admin re-points a workspace off reserved local-default onto a privileged template.

    The row reflects the new binding: template id, snapshot, provider, and the phase goes back to pending
    (the live instance is stale under a new template; the platform re-materialises on next use).
    """
    await _seed_workspace(app, "wsprime")
    admin, pw = await _user_client(app, "admin-1", "admin")
    async with admin:
        assert (await admin.post("/v1/auth/login", json={"username": "admin-1", "password": pw})).status_code == 200
        resp = await admin.put(
            "/v1/workspaces/wsprime/template",
            json={"template_id": "tpl-privileged"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["template_id"] == "tpl-privileged"
        snapshot = body.get("template_snapshot") or {}
        assert snapshot.get("id") == "tpl-privileged"
        assert body["phase"] == "pending"
    stored = await app.state.storage_provider.get_storage(Workspace).get("wsprime")
    assert stored is not None
    assert stored.template_id == "tpl-privileged"
    assert stored.template_snapshot is not None and stored.template_snapshot.id == "tpl-privileged"


async def test_reserved_template_row_protections_stay(app, seeded, materialise_stub):
    """(b1) PUT/DELETE of the reserved template still answers 403 even for an admin (reserved ids stay reserved)."""
    admin, pw = await _user_client(app, "admin-1", "admin")
    async with admin:
        assert (await admin.post("/v1/auth/login", json={"username": "admin-1", "password": pw})).status_code == 200
        stored = await app.state.storage_provider.get_storage(WorkspaceTemplate).get(RESERVED_LOCAL_WORKSPACE_TEMPLATE)
        body = stored.model_dump(mode="json")
        body["description"] = "attacker was here"
        put = await admin.put(f"/v1/workspace_templates/{RESERVED_LOCAL_WORKSPACE_TEMPLATE}", json=body)
        assert put.status_code == 403, put.text
        dele = await admin.delete(f"/v1/workspace_templates/{RESERVED_LOCAL_WORKSPACE_TEMPLATE}")
        assert dele.status_code == 403, dele.text
    # And the reserved template itself is untouched.
    stored = await app.state.storage_provider.get_storage(WorkspaceTemplate).get(RESERVED_LOCAL_WORKSPACE_TEMPLATE)
    assert stored is not None and stored.description == "Default minimal local workspace template (auto-bootstrapped)."


async def test_repoint_to_reserved_template_is_allowed_for_admin(app, seeded, materialise_stub):
    """(b2) Re-pointing a workspace AT a reserved template is allowed for an admin: the protection is on the
    template row, not on workspaces that name it."""
    await _seed_workspace(app, "wsprime")
    admin, pw = await _user_client(app, "admin-1", "admin")
    async with admin:
        assert (await admin.post("/v1/auth/login", json={"username": "admin-1", "password": pw})).status_code == 200
        resp = await admin.put(
            "/v1/workspaces/wsprime/template",
            json={"template_id": RESERVED_LOCAL_WORKSPACE_TEMPLATE},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["template_id"] == RESERVED_LOCAL_WORKSPACE_TEMPLATE


async def test_non_admin_gets_forbidden(app, seeded, materialise_stub):
    """(c) A full user (non-admin) gets 403 forbidden_role on the re-point route."""
    await _seed_workspace(app, "user-98244d38d7c8-default")
    user, pw = await _user_client(app, "user-98244d38d7c8", "user")
    async with user:
        assert (await user.post("/v1/auth/login", json={"username": "user-98244d38d7c8", "password": pw})).status_code == 200
        resp = await user.put(
            "/v1/workspaces/user-98244d38d7c8-default/template",
            json={"template_id": "tpl-privileged"},
        )
        assert resp.status_code == 403, resp.text
        # The problem-details envelope keeps the route's dict under ``extensions``.
        ext = resp.json()["extensions"]
        assert ext["error"] == "forbidden_role"
        assert ext["fields"]  # names what was refused
    stored = await app.state.storage_provider.get_storage(Workspace).get("user-98244d38d7c8-default")
    assert stored.template_id == RESERVED_LOCAL_WORKSPACE_TEMPLATE  # unchanged


async def test_repoint_unknown_template_404(app, seeded, materialise_stub):
    await _seed_workspace(app, "wsprime")
    admin, pw = await _user_client(app, "admin-1", "admin")
    async with admin:
        assert (await admin.post("/v1/auth/login", json={"username": "admin-1", "password": pw})).status_code == 200
        resp = await admin.put("/v1/workspaces/wsprime/template", json={"template_id": "tpl-nope"})
        assert resp.status_code == 404, resp.text


async def test_repoint_unknown_workspace_404(app, seeded, materialise_stub):
    admin, pw = await _user_client(app, "admin-1", "admin")
    async with admin:
        assert (await admin.post("/v1/auth/login", json={"username": "admin-1", "password": pw})).status_code == 200
        resp = await admin.put("/v1/workspaces/ws-nope/template", json={"template_id": "tpl-privileged"})
        assert resp.status_code == 404, resp.text