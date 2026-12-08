"""The trigger and workspace tool doors refuse a credential field that names a secret the caller may not use (secret-refs review T1, findings 1 and 2).

The REST doors are pinned in ``tests/api/test_secret_reference_write_surfaces.py``; the tool doors answer
``type=validation-error`` with the same text (the field path first, then the field and the name) and store
nothing: ``trigger__create`` and ``trigger__update`` on a webhook ``hmac_secret`` (``config.hmac_secret``),
and ``create_workspace`` on an override ``env`` value (``overrides.env.<key>``). The admin passes (an admin
may use every secret), and the crud trigger twins inherit the check (they re-export the same handlers).
"""

from __future__ import annotations

import json

import pytest
from pydantic import SecretStr

from primer.common.secret_box import SecretBox
from primer.model.access import Access
from primer.model.secret import Secret
from primer.model.trigger import Trigger
from primer.model.workspace import Workspace, WorkspaceTemplate
from primer.secret.store import StoreSecretProvider
from primer.toolset.trigger import build_trigger_toolset_provider
from primer.toolset.workspaces import build_workspaces_toolset
from primer.api.registries.workspace_registry import WorkspaceRegistry
from tests._support.caller import ADMIN_CALLER, caller
from tests.conftest import _FakeStorageProvider
from tests.toolset.test_workspaces import _StubBackend

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")
BOB_REF = "${secret:BOB_KEY}"
MINE_REF = "${secret:MINE_KEY}"


async def _seed_secret(sp) -> None:
    """One private secret per user: ``BOB_KEY`` (user-2) and ``MINE_KEY`` (user-1, the caller("user") id)."""
    for name, owner in [("BOB_KEY", "user-2"), ("MINE_KEY", "user-1")]:
        await sp.get_storage(Secret).create(
            Secret(name=name, description="A planted dummy secret",
                   value=SecretStr(BOX.encrypt("planted-dummy-value")), access=Access(owners=[owner]))
        )


def _trigger_toolset(sp) -> object:
    """The trigger toolset with a real secret provider (finding 1's door), over the fake storage."""
    return build_trigger_toolset_provider(
        storage_provider=sp, claim_engine=None, event_bus=None, secret_provider=StoreSecretProvider(sp, BOX),
    )


def _workspace_toolset(sp, workspace_registry) -> object:
    """The workspaces toolset with a real secret provider (finding 2's door), over the fake storage."""
    return build_workspaces_toolset(
        storage_provider=sp, workspace_registry=workspace_registry, secret_provider=StoreSecretProvider(sp, BOX),
    )


def _refused(result: object) -> dict:
    assert result.is_error, result.output
    body = json.loads(result.output)
    assert body["type"] == "validation-error", body
    return body


# ---- the trigger tool doors (finding 1) ------------------------------------


@pytest.mark.asyncio
async def test_the_trigger_create_tool_refuses_another_users_private_secret_and_stores_nothing() -> None:
    sp = _FakeStorageProvider()
    await _seed_secret(sp)
    toolset = _trigger_toolset(sp)
    result = await toolset.call(
        tool_name="create",
        arguments={"slug": "wh-tool", "name": "Webhook", "config": {"kind": "webhook", "hmac_secret": BOB_REF}},
        ctx=caller("user"),
    )

    message = _refused(result)["message"]
    assert "config.hmac_secret" in message
    assert "BOB_KEY" in message
    from primer.model.storage import FieldRef, Op, Predicate, Value

    ids = await sp.get_storage(Trigger).find_ids(
        Predicate(left=FieldRef(name="slug"), op=Op.EQ, right=Value(value="wh-tool"))
    )
    assert not ids, "nothing was stored"


@pytest.mark.asyncio
async def test_the_trigger_update_tool_refuses_a_reference_the_writer_cannot_use_and_keeps_the_row() -> None:
    sp = _FakeStorageProvider()
    await _seed_secret(sp)
    toolset = _trigger_toolset(sp)

    created = await toolset.call(
        tool_name="create",
        arguments={"slug": "wh-own", "name": "Webhook", "config": {"kind": "webhook", "hmac_secret": MINE_REF}},
        ctx=caller("user"),
    )
    assert not created.is_error, created.output
    trigger_id = json.loads(created.output)["id"]

    swapped = await toolset.call(
        tool_name="update",
        arguments={"id": trigger_id, "config": {"kind": "webhook", "hmac_secret": BOB_REF}},
        ctx=caller("user"),
    )
    message = _refused(swapped)["message"]
    assert "config.hmac_secret" in message
    assert "BOB_KEY" in message

    row = await sp.get_storage(Trigger).get(trigger_id)
    assert row.config.hmac_secret.get_secret_value() == MINE_REF


@pytest.mark.asyncio
async def test_the_trigger_create_tool_lets_an_admin_reference_any_secret() -> None:
    sp = _FakeStorageProvider()
    await _seed_secret(sp)
    toolset = _trigger_toolset(sp)
    result = await toolset.call(
        tool_name="create",
        arguments={"slug": "wh-admin", "name": "Webhook", "config": {"kind": "webhook", "hmac_secret": BOB_REF}},
        ctx=caller("admin"),
    )

    assert not result.is_error, result.output
    row = await sp.get_storage(Trigger).get(json.loads(result.output)["id"])
    assert row.config.hmac_secret.get_secret_value() == BOB_REF


# ---- the trigger tool doors stamp the referrer (review T2, finding 1) ----------


@pytest.mark.asyncio
async def test_a_trigger_saved_by_the_tool_with_a_reference_records_the_tools_person() -> None:
    sp = _FakeStorageProvider()
    await _seed_secret(sp)
    toolset = _trigger_toolset(sp)
    created = await toolset.call(
        tool_name="create",
        arguments={"slug": "wh-stamp", "name": "Webhook", "config": {"kind": "webhook", "hmac_secret": MINE_REF}},
        ctx=caller("user"),
    )
    assert not created.is_error, created.output
    row = await sp.get_storage(Trigger).get(json.loads(created.output)["id"])
    # The same stamp the REST door computes (routers/triggers.py): the reference entering the row records the saver.
    assert row.secret_referrer == "user-1"


@pytest.mark.asyncio
async def test_a_trigger_update_that_keeps_the_reference_keeps_the_recorded_person() -> None:
    sp = _FakeStorageProvider()
    await _seed_secret(sp)
    toolset = _trigger_toolset(sp)
    created = await toolset.call(
        tool_name="create",
        arguments={"slug": "wh-keep", "name": "Webhook", "config": {"kind": "webhook", "hmac_secret": MINE_REF}},
        ctx=caller("user"),
    )
    trigger_id = json.loads(created.output)["id"]

    # A field-only update writes no reference (a None config re-checks nothing): the recorded person stays.
    updated = await toolset.call(
        tool_name="update",
        arguments={"id": trigger_id, "name": "Renamed webhook"},
        ctx=caller("user"),
    )
    assert not updated.is_error, updated.output
    row = await sp.get_storage(Trigger).get(trigger_id)
    assert row.name == "Renamed webhook"
    assert row.secret_referrer == "user-1"


@pytest.mark.asyncio
async def test_a_trigger_update_that_changes_the_reference_records_the_new_writer() -> None:
    sp = _FakeStorageProvider()
    await _seed_secret(sp)
    toolset = _trigger_toolset(sp)
    created = await toolset.call(
        tool_name="create",
        arguments={"slug": "wh-repoint", "name": "Webhook", "config": {"kind": "webhook"}},
        ctx=caller("user"),
    )
    trigger_id = json.loads(created.output)["id"]
    assert (await sp.get_storage(Trigger).get(trigger_id)).secret_referrer is None, "a create with no reference records nobody"

    # The re-point adds a reference the writer may use (MINE_KEY is user-1's own): the new reference records the writer.
    updated = await toolset.call(
        tool_name="update",
        arguments={"id": trigger_id, "config": {"kind": "webhook", "hmac_secret": MINE_REF}},
        ctx=caller("user"),
    )
    assert not updated.is_error, updated.output
    row = await sp.get_storage(Trigger).get(trigger_id)
    assert row.config.hmac_secret.get_secret_value() == MINE_REF
    assert row.secret_referrer == "user-1"


# ---- the create_workspace tool door (finding 2) -----------------------------


@pytest.mark.asyncio
async def test_the_create_workspace_tool_refuses_another_users_private_secret_and_stores_nothing() -> None:
    sp = _FakeStorageProvider()
    workspace_registry = WorkspaceRegistry(sp, factory=_StubBackend)
    await _seed_secret(sp)
    # A template user-1 can read: public, so no owner or grant is needed.
    await sp.get_storage(WorkspaceTemplate).create(
        WorkspaceTemplate(id="tpl-1", description="dev", provider_id="local-1", access=Access(public=True))
    )
    toolset = _workspace_toolset(sp, workspace_registry)
    result = await toolset.call(
        tool_name="create_workspace",
        arguments={"id": "ws-ref", "template_id": "tpl-1", "overrides": {"env": {"API_TOKEN": BOB_REF}}},
        ctx=caller("user"),
    )

    message = _refused(result)["message"]
    assert "overrides.env.API_TOKEN" in message
    assert "BOB_KEY" in message
    assert await sp.get_storage(Workspace).get("ws-ref") is None, "nothing was stored"


@pytest.mark.asyncio
async def test_the_create_workspace_tool_lets_an_admin_reference_any_secret() -> None:
    sp = _FakeStorageProvider()
    workspace_registry = WorkspaceRegistry(sp, factory=_StubBackend)
    await _seed_secret(sp)
    toolset = _workspace_toolset(sp, workspace_registry)

    # The caller's run is in the default workspace: a session outside it may not create a workspace (review of #870, F4).
    await sp.set_default_workspace_id(ADMIN_CALLER.workspace_id)
    await toolset.call(
        tool_name="create_workspace_provider",
        arguments={"entity": {"id": "local-1", "provider": "local", "config": {"kind": "local", "root_path": "/tmp/x"}}},
        ctx=ADMIN_CALLER,
    )
    await toolset.call(
        tool_name="create_workspace_template",
        arguments={"entity": {"id": "tpl-1", "description": "dev", "provider_id": "local-1"}},
        ctx=ADMIN_CALLER,
    )

    result = await toolset.call(
        tool_name="create_workspace",
        arguments={"id": "ws-admin", "template_id": "tpl-1", "overrides": {"env": {"API_TOKEN": BOB_REF}}},
        ctx=ADMIN_CALLER,
    )

    assert not result.is_error, result.output
    row = await sp.get_storage(Workspace).get("ws-admin")
    assert row.overrides.env["API_TOKEN"].get_secret_value() == BOB_REF
