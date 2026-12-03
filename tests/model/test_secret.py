"""The Secret resource: a named, user-managed secret, sealed at rest (design 2026-12-03, section 2.1)."""

import pytest
from pydantic import SecretStr, ValidationError

from primer.common.secret_box import SecretBox, is_sealed
from primer.model.access import Access
from primer.model.common import dump_for_storage
from primer.model.secret import MASK, Secret, fingerprint_of

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")
PLAINTEXT = "s3cr3t-value-42"


def _sealed(value: str = PLAINTEXT) -> SecretStr:
    return SecretStr(BOX.encrypt(value))


def _secret(**overrides) -> Secret:
    fields = {
        "name": "deploy_key",
        "description": "Deploy key for the CI runner",
        "value": _sealed(),
    }
    fields.update(overrides)
    return Secret(**fields)


def test_the_value_is_stored_sealed() -> None:
    doc = _secret()
    assert is_sealed(doc.value.get_secret_value())
    stored = dump_for_storage(doc)
    assert is_sealed(stored["value"])
    assert PLAINTEXT not in stored["value"]
    assert stored["value"] != PLAINTEXT


def test_a_plaintext_value_is_refused() -> None:
    with pytest.raises(ValidationError):
        _secret(value=SecretStr(PLAINTEXT))


def test_the_id_is_generated_with_the_secret_prefix() -> None:
    doc = _secret()
    assert doc.id is not None
    assert doc.id.startswith("secret-")
    assert len(doc.id) > len("secret-")


def test_an_explicit_id_is_kept() -> None:
    doc = _secret(id="secret-abc123")
    assert doc.id == "secret-abc123"


@pytest.mark.parametrize(
    "name",
    [
        "A",
        "_lead",
        "deploy_key",
        "K9",
        "a" + "b" * 63,
    ],
)
def test_names_matching_the_charset_are_accepted(name: str) -> None:
    doc = _secret(name=name)
    assert doc.name == name


@pytest.mark.parametrize(
    "name",
    [
        "9lead",
        "-lead",
        "bad-name",
        "bad name",
        "a" + "b" * 64,
        "",
    ],
)
def test_names_outside_the_charset_are_refused(name: str) -> None:
    with pytest.raises(ValidationError):
        _secret(name=name)


def test_access_defaults_to_private() -> None:
    doc = _secret()
    assert doc.access == Access()
    assert doc.access.owners == []
    assert doc.access.public is False


def test_timestamps_default_and_last_used_starts_unset() -> None:
    doc = _secret()
    assert doc.created_at is not None
    assert doc.updated_at is not None
    assert doc.last_used_at is None


def test_the_mask_and_fingerprint_serve_in_place_of_the_value() -> None:
    # Spec 2.1: reads serve the mask and the first 8 hex chars of SHA-256.
    assert MASK == "***"
    assert fingerprint_of(PLAINTEXT) == "e5bf47ca"
    assert fingerprint_of("rotated-value-77") != fingerprint_of(PLAINTEXT)
    assert len(fingerprint_of("anything else")) == 8


@pytest.mark.asyncio
async def test_create_update_delete_roundtrip(fake_storage_provider) -> None:
    storage = fake_storage_provider.get_storage(Secret)
    doc = await storage.create(_secret())
    got = await storage.get(doc.id)
    assert got is not None
    assert got.name == "deploy_key"
    assert got.value.get_secret_value() == doc.value.get_secret_value()

    replacement = _sealed("rotated-value-77")
    updated = await storage.update(got.model_copy(update={"value": replacement}))
    assert updated.value.get_secret_value() == replacement.get_secret_value()

    await storage.delete(doc.id)
    assert await storage.get(doc.id) is None


@pytest.mark.asyncio
async def test_the_stored_document_holds_ciphertext_only(fake_storage_provider) -> None:
    storage = fake_storage_provider.get_storage(Secret)
    doc = await storage.create(_secret())
    raw = storage._raw_doc(doc.id, doc)
    assert is_sealed(raw["value"])
    assert PLAINTEXT not in str(raw)
