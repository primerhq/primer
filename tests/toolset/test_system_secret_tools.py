"""The system secret tools: write-only values, one name per install (task 1.3, spec 2.1).

The surface is ``list_secrets`` / ``create_secret`` / ``update_secret`` / ``delete_secret``
(a row's value is never a read payload, so there is no ``get_secret`` or ``find_secrets``).
A create or update takes a plaintext value, seals it with the builder's box (ciphertext at
rest), and answers the mask and the fingerprint; a duplicate name is ``type=conflict``; a
body that carries the served mask is ``type=validation-error`` on a create and keeps the
stored value on a replace; the same ownership rules as the REST router apply; and no tool's
result ever carries a value.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from primer.api.registries import ProviderRegistry
from primer.common.secret_box import SecretBox, is_sealed
from primer.model.access import Access
from primer.model.principal import PrincipalRef
from primer.model.secret import MASK, Secret, fingerprint_of
from primer.model.yield_ import ToolContext
from primer.toolset.system import build_system_toolset

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")
PLAINTEXT = "s3cr3t-value-42"
FINGERPRINT = fingerprint_of(PLAINTEXT)

A, B = "u-a", "u-b"
ADMIN = "u-admin"


def _user(uid: str, role: str = "user") -> PrincipalRef:
    return PrincipalRef(type="user", id=uid, display=uid, role=role, source="local", user_id=uid)


def _call(provider: Any, tool: str, arguments: dict[str, Any], ref: PrincipalRef | None) -> Any:
    """One tool call attributed to ``ref`` (``None`` for a call with no identity)."""
    return provider.call(
        tool_name=tool, arguments=arguments,
        ctx=ToolContext(tool_call_id="call-1", session_id="sess-1", workspace_id=None, initiated_by=ref),
    )


def _type(result: Any) -> str:
    assert result.is_error, result.output
    return json.loads(result.output)["type"]


def _message(result: Any) -> str:
    assert result.is_error, result.output
    return json.loads(result.output)["message"]


def _items(result: Any) -> list[dict[str, Any]]:
    assert not result.is_error, result.output
    return json.loads(result.output)["items"]


def _body(result: Any) -> dict[str, Any]:
    assert not result.is_error, result.output
    return json.loads(result.output)


@pytest.fixture
async def sp(fake_storage_provider):
    return fake_storage_provider


@pytest.fixture
def system(sp):
    return build_system_toolset(  # type: ignore[arg-type]
        storage_provider=sp,
        provider_registry=ProviderRegistry(
            sp,  # type: ignore[arg-type]
            llm_factory=lambda p: object(),  # type: ignore[arg-type,return-value]
            embedder_factory=lambda p: object(),  # type: ignore[arg-type,return-value]
            cross_encoder_factory=lambda p: object(),  # type: ignore[arg-type,return-value]
            toolset_factory=lambda p: object(),  # type: ignore[arg-type,return-value]
        ),
        secret_box=BOX,
    )


async def _create(provider, name: str, ref: PrincipalRef | None, value: str = PLAINTEXT) -> dict[str, Any]:
    result = await _call(
        provider,
        "create_secret",
        {"entity": {"id": f"secret-{name}", "name": name, "description": "Deploy key", "value": value}},
        ref,
    )
    return _body(result)


async def _row(provider, secret_id: str, ref: PrincipalRef | None) -> dict[str, Any]:
    # The served row through the same surface the agent uses (list).
    return next(item for item in _items(await _call(provider, "list_secrets", {"limit": 50}, ref)) if item["id"] == secret_id)


class TestSurface:
    async def test_the_surface_is_list_create_update_delete(self, system) -> None:
        tools = {t.id async for t in system.list_tools()}
        assert {"list_secrets", "create_secret", "update_secret", "delete_secret"} <= tools
        # The value is never a read payload: no get or find of the row's own.
        assert "get_secret" not in tools and "find_secrets" not in tools

    async def test_the_tools_are_user_role(self, system) -> None:
        for t in [t async for t in system.list_tools()]:
            if t.id in {"list_secrets", "create_secret", "update_secret", "delete_secret"}:
                assert t.required_role == "user", t


class TestCreate:
    async def test_a_create_seals_the_value_and_serves_the_mask(self, sp, system) -> None:
        body = await _create(system, "deploy_key", _user(A))
        assert body["value"] == MASK
        assert body["fingerprint"] == FINGERPRINT
        assert PLAINTEXT not in json.dumps(body)
        stored = await sp.get_storage(Secret).get(body["id"])
        assert is_sealed(stored.value.get_secret_value())
        assert PLAINTEXT not in stored.value.get_secret_value()

    async def test_a_duplicate_name_is_a_conflict(self, system) -> None:
        await _create(system, "deploy_key", _user(A))
        result = await _call(
            system, "create_secret",
            {"entity": {"id": "secret-other", "name": "deploy_key", "description": "x", "value": "v"}},
            _user(B),
        )
        assert _type(result) == "conflict"
        assert "deploy_key" in _message(result)

    async def test_a_create_carrying_the_served_mask_is_a_validation_error(self, system) -> None:
        result = await _call(
            system, "create_secret",
            {"entity": {"id": "secret-m", "name": "m", "description": "x", "value": MASK}},
            _user(A),
        )
        assert _type(result) == "validation-error"

    async def test_a_create_carrying_a_sealed_value_is_a_validation_error(self, system) -> None:
        result = await _call(
            system, "create_secret",
            {"entity": {"id": "secret-s", "name": "s", "description": "x", "value": BOX.encrypt(PLAINTEXT)}},
            _user(A),
        )
        assert _type(result) == "validation-error"


class TestUpdate:
    async def test_a_replace_carrying_the_mask_keeps_the_stored_value(self, sp, system) -> None:
        created = await _create(system, "deploy_key", _user(A))
        row = await _row(system, created["id"], _user(A))
        result = await _call(
            system, "update_secret",
            {"id": created["id"], "entity": {**row, "value": MASK, "description": "Edited"}},
            _user(A),
        )
        updated = _body(result)
        assert updated["value"] == MASK
        assert updated["fingerprint"] == FINGERPRINT, "the fingerprint is untouched when the value is not re-entered"
        assert updated["description"] == "Edited"

    async def test_a_new_plaintext_is_resealed_and_re_fingerprinted(self, sp, system) -> None:
        created = await _create(system, "deploy_key", _user(A))
        row = await _row(system, created["id"], _user(A))
        new_value = "rotated-value-77"
        result = await _call(system, "update_secret", {"id": created["id"], "entity": {**row, "value": new_value}}, _user(A))
        updated = _body(result)
        assert updated["value"] == MASK
        assert updated["fingerprint"] == fingerprint_of(new_value)
        assert new_value not in result.output

    async def test_an_update_onto_another_rows_name_is_refused(self, sp, system) -> None:
        await _create(system, "alpha_key", _user(A))
        beta = await _create(system, "beta_key", _user(A))
        row = await _row(system, beta["id"], _user(A))
        result = await _call(system, "update_secret", {"id": beta["id"], "entity": {**row, "name": "alpha_key"}}, _user(A))
        assert _type(result) == "conflict"
        # The row is untouched.
        after = await _row(system, beta["id"], _user(A))
        assert after["name"] == "beta_key"


class TestList:
    async def test_the_list_serves_only_metadata(self, sp, system) -> None:
        await _create(system, "deploy_key", _user(A))
        body = _body(await _call(system, "list_secrets", {"limit": 50}, _user(A)))
        assert len(body["items"]) == 1
        item = body["items"][0]
        assert item["value"] == MASK
        assert item["fingerprint"] == FINGERPRINT
        assert PLAINTEXT not in str(body)

    async def test_a_caller_lists_only_what_it_owns_or_is_granted_or_is_public(self, sp, system) -> None:
        await _create(system, "a_key", _user(A))
        # B holds no level on A's private row: it lists nothing.
        body = _body(await _call(system, "list_secrets", {"limit": 50}, _user(B)))
        assert body["items"] == []
        # The admin is unconfined and sees A's row (its metadata only).
        admin = _body(await _call(system, "list_secrets", {"limit": 50}, _user(ADMIN, "admin")))
        assert [item["name"] for item in admin["items"]] == ["a_key"]
        assert admin["items"][0]["value"] == MASK

    async def test_a_grantee_sees_the_granted_row(self, sp, system) -> None:
        created = await _create(system, "shared_key", _user(A))
        storage = sp.get_storage(Secret)
        row = await storage.get(created["id"])
        # A fresh Access re-derives its members; mutating the old one would not.
        row.access = Access(owners=[A], grants={B: "read"})
        await storage.update(row)
        body = _body(await _call(system, "list_secrets", {"limit": 50}, _user(B)))
        assert [item["name"] for item in body["items"]] == ["shared_key"]


class TestDelete:
    async def test_a_delete_removes_the_row(self, sp, system) -> None:
        created = await _create(system, "doomed_key", _user(A))
        result = await _call(system, "delete_secret", {"id": created["id"]}, _user(A))
        _body(result)
        assert await sp.get_storage(Secret).get(created["id"]) is None

    async def test_a_caller_with_no_level_answers_like_a_missing_row(self, sp, system) -> None:
        created = await _create(system, "locked_key", _user(A))
        result = await _call(system, "delete_secret", {"id": created["id"]}, _user(B))
        assert _type(result) == "not-found"
        assert await sp.get_storage(Secret).get(created["id"]) is not None
