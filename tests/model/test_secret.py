"""The Secret resource: a named, user-managed secret, sealed at rest (design 2026-12-03, section 2.1)."""

import pytest
from pydantic import SecretStr, ValidationError

from primer.common.entity_checks import EntityCheckError
from primer.common.secret_box import SecretBox, is_sealed
from primer.model.access import Access
from primer.model.common import dump_for_storage
from primer.model.secret import MASK, Secret, fingerprint_of, prepare_secret_write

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


def test_a_plaintext_value_is_accepted_and_sealed_by_the_write_surface() -> None:
    # The model accepts plaintext: the write surfaces (the REST and the
    # system-tool pre-write hooks) seal it before storage, so the database
    # holds ciphertext only and a read serves the mask and the fingerprint.
    doc = _secret(value=SecretStr(PLAINTEXT))
    assert doc.value.get_secret_value() == PLAINTEXT
    prepare_secret_write(doc, None, box=BOX)
    assert is_sealed(doc.value.get_secret_value())
    assert doc.fingerprint == fingerprint_of(PLAINTEXT)


def test_an_update_carrying_the_served_mask_keeps_the_stored_value() -> None:
    # A full-replace body built from a read carries the mask: the stored
    # value and its fingerprint come back, nothing is re-sealed.
    stored = _secret(fingerprint=fingerprint_of(PLAINTEXT))
    edit = _secret(value=SecretStr(MASK), fingerprint=stored.fingerprint)
    prepare_secret_write(edit, stored, box=BOX)
    assert edit.value == stored.value
    assert edit.fingerprint == stored.fingerprint


def test_a_create_carrying_the_served_mask_is_refused() -> None:
    # A create has nothing stored to restore the mask from.
    with pytest.raises(EntityCheckError) as einfo:
        prepare_secret_write(_secret(value=SecretStr(MASK)), None, box=BOX)
    assert einfo.value.kind == "validation" and einfo.value.field == "value"


def test_a_sealed_value_is_refused_on_a_write() -> None:
    # The platform seals and stamps the fingerprint from the plaintext it
    # sealed; a value that arrives already sealed is refused on both paths.
    sealed = BOX.encrypt(PLAINTEXT)
    with pytest.raises(EntityCheckError) as einfo:
        prepare_secret_write(_secret(value=SecretStr(sealed)), None, box=BOX)
    assert einfo.value.kind == "validation" and einfo.value.field == "value"
    with pytest.raises(EntityCheckError):
        prepare_secret_write(_secret(value=SecretStr(sealed)), _secret(), box=BOX)


def test_a_plaintext_write_without_a_box_is_refused() -> None:
    with pytest.raises(EntityCheckError) as einfo:
        prepare_secret_write(_secret(value=SecretStr(PLAINTEXT)), None, box=None)
    assert einfo.value.kind == "validation"


def test_a_read_serves_the_mask_never_the_value() -> None:
    doc = _secret()
    served = doc.model_dump(mode="json")
    assert served["value"] == MASK
    assert doc.value.get_secret_value() not in str(served)  # the ciphertext is not served either
    assert isinstance(doc.model_dump()["value"], SecretStr)  # python mode keeps the SecretStr


def test_the_fingerprint_is_the_first_8_hex_of_the_sha256() -> None:
    doc = _secret(fingerprint=fingerprint_of(PLAINTEXT))
    assert doc.fingerprint == "e5bf47ca"


@pytest.mark.parametrize("fp", [None, "e5bf47ca"])
def test_a_fingerprint_of_8_hex_chars_is_accepted(fp) -> None:
    doc = _secret(fingerprint=fp)
    assert doc.fingerprint == fp


@pytest.mark.parametrize("fp", ["xyz", "e5bf47", "E5BF47CA", "e5bf47ca1"])
def test_a_fingerprint_outside_the_8_hex_shape_is_refused(fp: str) -> None:
    with pytest.raises(ValidationError):
        _secret(fingerprint=fp)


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
