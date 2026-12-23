"""Deleting one leftover workspace on a remote machine (spec 5.6, 5.12).

``DELETE /v1/workspace_providers/{id}/machine/leftovers/{workspace_id}``: only an id the machine reports, that primer
has no row for and that the machine did not just make, and only while the machine is online.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from primer.api.registries.workspace_registry import WorkspaceRegistry
from primer.model.user import User
from primer.model.workspace import (
    ContainerTemplateConfig,
    Workspace as WorkspaceRow,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
)
from primer.workspace.factory import RemoteDeps

from tests.api._machines import database, eventually, machine, primer, running
from tests.runner._primer import FakeWorkspaces


@pytest.fixture
async def storage(tmp_path):
    async with database(tmp_path) as provider:
        yield provider


class _Workspaces(FakeWorkspaces):
    """A machine holding two workspaces, one of them made just now."""

    def __init__(self) -> None:
        super().__init__()
        self.workspace_ids = ["ws-left", "ws-new"]

    def recent_ids(self) -> list[str]:
        return ["ws-new"]


@contextlib.asynccontextmanager
async def _primer(storage) -> AsyncIterator[Any]:
    """A primer API with its registry wired to the machines, and an admin signed in: ``(api, admin)``."""
    async with primer(storage) as api:
        registry = WorkspaceRegistry(
            storage,
            remote=RemoteDeps(storage, secret=api.hub.secret, owner_url=lambda: api.url, local_url=api.url),
        )
        api.app.state.workspace_registry = registry
        try:
            async with httpx.AsyncClient(base_url=api.url) as admin:
                made = await admin.post("/v1/auth/register", json={"username": "boss", "password": "boss-password-1"})
                assert made.status_code == 200, made.text
                yield api, admin
        finally:
            await registry.aclose()


@contextlib.asynccontextmanager
async def _online(storage, tmp_path) -> AsyncIterator[Any]:
    async with _primer(storage) as (api, admin):
        key = await machine(storage)
        workspaces = _Workspaces()
        async with running(api, key, tmp_path, workspaces):

            async def reported() -> bool:
                return (await api.row()).report.workspace_ids == ["ws-left", "ws-new"]

            await eventually(reported)
            yield api, admin, workspaces


def _url(workspace_id: str, provider_id: str = "remote-1") -> str:
    return f"/v1/workspace_providers/{provider_id}/machine/leftovers/{workspace_id}"


async def test_a_leftover_is_destroyed_on_the_machine(storage, tmp_path) -> None:
    async with _online(storage, tmp_path) as (_api, admin, workspaces):
        answer = await admin.delete(_url("ws-left"))
        assert answer.status_code == 204, answer.text
        assert "destroyed ws-left" in workspaces.events


async def test_a_workspace_primer_has_a_row_for_is_not_a_leftover(storage, tmp_path) -> None:
    async with _online(storage, tmp_path) as (_api, admin, workspaces):
        template = WorkspaceTemplate(id="t-1", provider_id="remote-1", description="t", backend=ContainerTemplateConfig())
        await storage.get_storage(WorkspaceRow).create(
            WorkspaceRow(
                id="ws-left", provider_id="remote-1", template_id="t-1", template_snapshot=template, phase="running",
                created_at=datetime.now(UTC),
                runtime_meta=WorkspaceRuntimeMeta(url="remote://remote-1/ws-left", token=""),
            )
        )
        answer = await admin.delete(_url("ws-left"))
        assert answer.status_code == 409, answer.text
        assert "destroyed ws-left" not in workspaces.events


@pytest.mark.parametrize(
    ("workspace_id", "status"), [("ws-new", 409), ("ws-other", 404)], ids=["just made", "not reported"]
)
async def test_only_an_old_leftover_the_machine_reports_is_deleted(storage, tmp_path, workspace_id, status) -> None:
    async with _online(storage, tmp_path) as (_api, admin, workspaces):
        answer = await admin.delete(_url(workspace_id))
        assert answer.status_code == status, answer.text
        assert not [event for event in workspaces.events if event.startswith("destroy")]


async def test_an_offline_machine_answers_503(storage) -> None:
    async with _primer(storage) as (_api, admin):
        await machine(storage)
        answer = await admin.delete(_url("ws-left"))
        assert answer.status_code == 503, answer.text
        assert answer.json()["type"].endswith("/errors/machine-offline")


async def test_it_is_for_admins_and_remote_providers_only(storage) -> None:
    from primer.auth.passwords import hash_password

    async with _primer(storage) as (api, admin):
        await machine(storage)
        assert (await admin.delete(_url("ws-left", provider_id="nothing-here"))).status_code == 404
        await storage.get_storage(User).create(
            User(
                id="user-pat", username="pat", password_hash=await hash_password("pat-password-1"),
                created_at=datetime.now(UTC), role="user",
            )
        )
        async with httpx.AsyncClient(base_url=api.url) as pat:
            signed = await pat.post("/v1/auth/login", json={"username": "pat", "password": "pat-password-1"})
            assert signed.status_code == 200, signed.text
            assert (await pat.delete(_url("ws-left"))).status_code == 403
