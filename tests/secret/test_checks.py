"""The secret name is unique across the install: the write surfaces refuse a taken name."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from primer.common.entity_checks import EntityCheckError
from primer.common.secret_box import SecretBox, is_sealed
from primer.model.secret import Secret, fingerprint_of, prepare_secret_write
from primer.secret.checks import check_secret_name

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")
PLAINTEXT = "s3cr3t-value-42"


def _secret(name: str = "deploy_key", value: str = PLAINTEXT) -> Secret:
    return Secret(
        name=name,
        description="Deploy key for the CI runner",
        value=SecretStr(BOX.encrypt(value)),
        fingerprint=fingerprint_of(value),
    )


@pytest.mark.asyncio
async def test_a_create_on_a_free_name_passes(fake_storage_provider) -> None:
    await check_secret_name(_secret(), storage_provider=fake_storage_provider)


@pytest.mark.asyncio
async def test_a_name_that_stands_for_a_lost_value_is_refused(fake_storage_provider) -> None:
    with pytest.raises(EntityCheckError) as einfo:
        await check_secret_name(_secret(name="ENTER_AGAIN_0123456789abcdef"), storage_provider=fake_storage_provider)
    assert (einfo.value.kind, einfo.value.field) == ("validation", "name")


@pytest.mark.asyncio
async def test_a_create_on_a_taken_name_is_refused_as_a_conflict(fake_storage_provider) -> None:
    storage = fake_storage_provider.get_storage(Secret)
    holder = await storage.create(_secret())

    with pytest.raises(EntityCheckError) as einfo:
        await check_secret_name(_secret(), storage_provider=fake_storage_provider)

    exc = einfo.value
    assert exc.kind == "conflict"
    assert holder.id in exc.message
    assert exc.field == "name"


@pytest.mark.asyncio
async def test_an_update_that_keeps_its_own_name_does_not_conflict_with_itself(fake_storage_provider) -> None:
    storage = fake_storage_provider.get_storage(Secret)
    row = await storage.create(_secret())

    await check_secret_name(_secret(), storage_provider=fake_storage_provider, ignore_id=row.id)


@pytest.mark.asyncio
async def test_an_update_onto_another_rows_name_is_refused(fake_storage_provider) -> None:
    storage = fake_storage_provider.get_storage(Secret)
    other = await storage.create(_secret(name="other_key"))
    row = await storage.create(_secret(name="mine"))

    edit = _secret(name="other_key")
    with pytest.raises(EntityCheckError) as einfo:
        await check_secret_name(edit, storage_provider=fake_storage_provider, ignore_id=row.id)
    assert einfo.value.kind == "conflict"
    assert other.id in einfo.value.message
