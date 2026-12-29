"""System tools for object-store probes and active-store operations."""

from primer.mcp.safety import is_exposable
from primer.model.artifact import ArtifactLocation
from primer.model.provider import ObjectStoreProvider
from primer.model.providers.object_store import (
    ACTIVE_OBJECT_STORE_CONFIG_ID,
    ActiveObjectStoreConfig,
)
from tests.toolset.test_system_crud_guards import _call, world  # noqa: F401


async def test_the_test_tool_reports_ok_for_the_database_store(world) -> None:
    sp, toolset, _ = world
    await sp.get_storage(ObjectStoreProvider).create(
        ObjectStoreProvider(id="db-t", provider="db", config={}),
    )

    is_error, answer = await _call(
        toolset, "test_object_store_provider", id="db-t",
    )

    assert not is_error
    assert answer == {"ok": True}


async def test_the_test_tool_of_an_unknown_id_is_not_found(world) -> None:
    _, toolset, _ = world

    is_error, answer = await _call(
        toolset, "test_object_store_provider", id="missing",
    )

    assert is_error
    assert answer["type"] == "not-found"


async def test_the_artifact_tools_are_exposable_over_mcp(world) -> None:
    _, toolset, _ = world
    tools = {tool.id: tool async for tool in toolset.list_tools()}

    for tool_id in (
        "test_object_store_provider",
        "get_active_object_store",
        "set_active_object_store",
    ):
        tool = tools[tool_id]
        assert toolset.required_role(tool.id) == "admin"
        assert is_exposable(tool, provider=toolset) == (True, None)

    assert tools["test_object_store_provider"].interruptible is False
    assert tools["set_active_object_store"].interruptible is False
    assert tools["get_active_object_store"].interruptible is True


async def test_set_then_get_the_active_store(world) -> None:
    sp, toolset, _ = world
    await sp.get_storage(ObjectStoreProvider).create(
        ObjectStoreProvider(id="db-2", provider="db", config={}),
    )

    set_error, selected = await _call(toolset, "set_active_object_store", provider_id="db-2")
    get_error, current = await _call(toolset, "get_active_object_store")

    assert not set_error and not get_error
    assert selected == current == {"provider_id": "db-2", "provider": "db", "chosen": True}


async def test_chosen_is_false_until_an_admin_selects_a_store(world) -> None:
    """A directly stored not-chosen active row reads chosen False; selecting the store flips it to True."""
    sp, toolset, _ = world
    await sp.get_storage(ObjectStoreProvider).create(
        ObjectStoreProvider(id="db-2", provider="db", config={}),
    )
    await sp.get_storage(ActiveObjectStoreConfig).create(
        ActiveObjectStoreConfig(id=ACTIVE_OBJECT_STORE_CONFIG_ID, provider_id="db-2", chosen=False),
    )

    get_error, current = await _call(toolset, "get_active_object_store")
    assert not get_error
    assert current == {"provider_id": "db-2", "provider": "db", "chosen": False}

    set_error, selected = await _call(toolset, "set_active_object_store", provider_id="db-2")
    assert not set_error
    assert selected == {"provider_id": "db-2", "provider": "db", "chosen": True}


async def test_setting_an_unknown_store_is_a_validation_error(world) -> None:
    _, toolset, _ = world
    is_error, answer = await _call(toolset, "set_active_object_store", provider_id="missing")
    assert is_error
    assert answer["type"] == "validation-error"
    assert answer["message"].startswith("provider_id: ")


async def test_the_active_store_cannot_be_deleted_by_a_tool(world) -> None:
    sp, toolset, _ = world
    await sp.get_storage(ObjectStoreProvider).create(
        ObjectStoreProvider(id="db-2", provider="db", config={}),
    )
    assert not (await _call(toolset, "set_active_object_store", provider_id="db-2"))[0]

    is_error, answer = await _call(toolset, "delete_object_store_provider", id="db-2")

    assert is_error
    assert answer["type"] == "conflict"


async def test_a_tool_cannot_delete_or_move_a_store_that_holds_artifacts(world, tmp_path) -> None:
    sp, toolset, _ = world
    row = ObjectStoreProvider(
        id="fs-held",
        provider="filesystem",
        config={"root": str(tmp_path / "a")},
    )
    await sp.get_storage(ObjectStoreProvider).create(row)
    await sp.get_storage(ArtifactLocation).create(
        ArtifactLocation(id="artifact-held", provider_id="fs-held"),
    )

    delete_error, delete_answer = await _call(
        toolset,
        "delete_object_store_provider",
        id="fs-held",
    )
    moved = row.model_dump(mode="json")
    moved["config"]["root"] = str(tmp_path / "b")
    update_error, update_answer = await _call(
        toolset,
        "update_object_store_provider",
        id="fs-held",
        entity=moved,
    )

    assert delete_error and delete_answer["type"] == "conflict"
    assert "1 artifact(s)" in delete_answer["message"]
    assert update_error and update_answer["type"] == "conflict"
    assert update_answer["message"].startswith("config.root: ")


async def test_the_delete_descriptor_names_its_two_refusals(world) -> None:
    """The agent reads both refusals of an object-store delete before it acts: the store is the active one (select another first), and
    the store still holds files (it can go once they are gone). Each is a ``type=conflict``, as the two tests above show."""
    _, toolset, _ = world
    tools = {tool.id: tool async for tool in toolset.list_tools()}

    description = tools["delete_object_store_provider"].description

    assert "conflict" in description, description
    assert "active object store" in description and "set_active_object_store" in description, description
    assert "still holds files" in description, description
    assert "active object store" not in tools["delete_channel_provider"].description


async def test_a_store_deleted_while_the_tool_checks_it_is_a_conflict(world, monkeypatch) -> None:
    """Through the tool: ``type=conflict`` naming the field, and the selection is unchanged."""
    from primer.object_store.probe import ObjectStoreProbeResult

    sp, toolset, _ = world
    await sp.get_storage(ObjectStoreProvider).create(ObjectStoreProvider(id="db-2", provider="db", config={}))

    async def deleted_meanwhile(row, *, storage_provider):
        await storage_provider.get_storage(ObjectStoreProvider).delete(row.id)
        return ObjectStoreProbeResult(ok=True)

    monkeypatch.setattr("primer.object_store.active.probe_object_store_provider", deleted_meanwhile)
    is_error, answer = await _call(toolset, "set_active_object_store", provider_id="db-2")

    assert is_error and answer["type"] == "conflict"
    assert answer["message"].startswith("provider_id: object store 'db-2' was deleted while it was being checked")
    _, current = await _call(toolset, "get_active_object_store")
    assert current["provider_id"] == "artifact-storage-default"


# ---- a create or an update through a tool prepares a filesystem root -----------------------------


async def test_a_tool_create_on_an_unusable_root_names_config_root(world, tmp_path) -> None:
    sp, toolset, _ = world
    (tmp_path / "f").write_text("x")

    is_error, answer = await _call(
        toolset,
        "create_object_store_provider",
        entity={"id": "fs-bad", "provider": "filesystem", "config": {"root": str(tmp_path / "f")}},
    )

    assert is_error and answer["type"] == "validation-error", answer
    assert answer["message"].startswith("config.root: ") and "is not a directory" in answer["message"], answer
    assert await sp.get_storage(ObjectStoreProvider).get("fs-bad") is None, "nothing is stored"


async def test_a_tool_create_on_a_root_with_a_nul_character_names_config_root(world, tmp_path) -> None:
    """The NUL reached ``os.mkdir`` and the tool raised a bare ``ValueError``."""
    sp, toolset, _ = world

    is_error, answer = await _call(
        toolset,
        "create_object_store_provider",
        entity={"id": "fs-nul", "provider": "filesystem", "config": {"root": str(tmp_path / "x\x00y")}},
    )

    assert is_error and answer["type"] == "validation-error", answer
    assert answer["message"].startswith("config.root: ") and "must not contain a NUL character" in answer["message"], answer
    assert await sp.get_storage(ObjectStoreProvider).get("fs-nul") is None


async def test_a_tool_create_and_update_prepare_the_root(world, tmp_path) -> None:
    from primer.object_store.filesystem import ROOT_MARKER

    sp, toolset, _ = world
    body = {"id": "fs-1", "provider": "filesystem", "config": {"root": str(tmp_path / "a")}}

    created_error, _ = await _call(toolset, "create_object_store_provider", entity=body)
    assert not created_error and (tmp_path / "a" / ROOT_MARKER).is_file()

    moved_error, _ = await _call(
        toolset, "update_object_store_provider", id="fs-1", entity={**body, "config": {"root": str(tmp_path / "b")}},
    )
    assert not moved_error and (tmp_path / "b" / ROOT_MARKER).is_file()

    (tmp_path / "f").write_text("x")
    refused_error, refused = await _call(
        toolset, "update_object_store_provider", id="fs-1", entity={**body, "config": {"root": str(tmp_path / "f")}},
    )
    assert refused_error and refused["type"] == "validation-error" and refused["message"].startswith("config.root: "), refused
    assert (await sp.get_storage(ObjectStoreProvider).get("fs-1")).config.root == str(tmp_path / "b"), "the row is unchanged"


async def test_a_tool_resave_with_the_root_unchanged_only_checks_it(world, tmp_path) -> None:
    """Through the tool: an unchanged re-save on a process without the volume is refused and writes no marker."""
    import os

    sp, toolset, _ = world
    body = {"id": "fs-pod", "provider": "filesystem", "config": {"root": str(tmp_path / "vol")}}
    created_error, _ = await _call(toolset, "create_object_store_provider", entity=body)
    assert not created_error
    os.rename(tmp_path / "vol", tmp_path / "vol-real")
    (tmp_path / "vol").mkdir()

    is_error, answer = await _call(toolset, "update_object_store_provider", id="fs-pod", entity=body)

    assert is_error and answer["type"] == "validation-error" and answer["message"].startswith("config.root: "), answer
    assert "the shared object store volume is not mounted here" in answer["message"]
    assert list((tmp_path / "vol").iterdir()) == []


async def test_a_tool_move_the_holds_check_refuses_prepares_nothing(world, tmp_path) -> None:
    """The preparation runs LAST in the tool's pre-update, as in the REST hook."""
    sp, toolset, _ = world
    await sp.get_storage(ObjectStoreProvider).create(
        ObjectStoreProvider(id="fs-held", provider="filesystem", config={"root": str(tmp_path / "a")}),
    )
    await sp.get_storage(ArtifactLocation).create(ArtifactLocation(id="artifact-" + "1" * 32, provider_id="fs-held"))

    is_error, answer = await _call(
        toolset,
        "update_object_store_provider",
        id="fs-held",
        entity={"id": "fs-held", "provider": "filesystem", "config": {"root": str(tmp_path / "c")}},
    )

    assert is_error and answer["type"] == "conflict", answer
    assert not (tmp_path / "c").exists()


# ---- an S3 store's keys: both or neither, never served ----------------------------------------------

HALF_KEY = "AKIAHALFPAIRTOOL01"
HALF_SECRET = "half-pair-tool-secret-01"


async def test_a_tool_create_with_one_key_is_refused_naming_the_other(world) -> None:
    sp, toolset, _ = world

    is_error, answer = await _call(
        toolset,
        "create_object_store_provider",
        entity={"id": "s3-half", "provider": "s3", "config": {"bucket": "b", "access_key": HALF_KEY}},
    )

    assert is_error and answer["type"] == "validation-error", answer
    assert answer["message"] == "config.secret_key: set both access_key and secret_key, or neither to use the server's own credentials"
    assert HALF_KEY not in str(answer)
    assert await sp.get_storage(ObjectStoreProvider).get("s3-half") is None, "nothing is stored"


async def test_a_tool_update_that_blanks_one_key_is_refused_and_keeps_both(world) -> None:
    """The update handler restores the served masks first, then the pair is judged (the same order as the REST route)."""
    sp, toolset, _ = world
    body = {"id": "s3-tool", "provider": "s3", "config": {"bucket": "b", "access_key": HALF_KEY, "secret_key": HALF_SECRET}}
    created_error, _ = await _call(toolset, "create_object_store_provider", entity=body)
    assert not created_error
    read_error, served = await _call(toolset, "get_object_store_provider", id="s3-tool")
    assert not read_error
    assert HALF_KEY not in str(served) and HALF_SECRET not in str(served), "the keys are served masked"
    served["config"]["access_key"] = ""

    is_error, answer = await _call(toolset, "update_object_store_provider", id="s3-tool", entity=served)

    assert is_error and answer["type"] == "validation-error", answer
    assert answer["message"].startswith("config.access_key: set both access_key and secret_key, or neither")
    stored = (await sp.get_storage(ObjectStoreProvider).get("s3-tool")).config
    assert (stored.access_key.get_secret_value(), stored.secret_key.get_secret_value()) == (HALF_KEY, HALF_SECRET)
