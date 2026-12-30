"""The write-time check: a credential field may only name a secret its writer can use.

The shared helper the REST pre-write hooks and the system tools run before a write of any row kind
with credentials. Every placeholder in every ``SecretStr`` field (a whole-value reference and a mixed
literal-and-placeholder alike) is resolved with the WRITER's identity: a name with no store row and no
process environment secret is refused, a row the writer holds no level on is refused, a name with no row
but a ``PRIMER_SECRET_`` variable passes (the environment belongs to the operator), and admins pass for
any secret. A refusal is one :class:`~primer.common.entity_checks.EntityCheckError` (kind ``validation``,
code ``secret_not_usable``) naming the dotted field path and the secret - never a value - so the REST
hooks answer 422 ``secret_not_usable`` and the tools ``type=validation-error`` with the same text.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, SecretStr

import pytest

from primer.access.person import Person
from primer.common.entity_checks import EntityCheckError
from primer.common.secret_box import SecretBox
from primer.model.access import Access
from primer.model.provider import Toolset
from primer.model.secret import Secret
from primer.secret.references import CODE, check_secret_references
from primer.secret.store import StoreSecretProvider

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")

OWNER = Person(user_id="u-1", role="user")
STRANGER = Person(user_id="u-2", role="user")
ADMIN = Person(user_id="u-3", role="admin")


async def _seed(sp, *, name: str = "OPEN_KEY", owners: list[str] | None = None) -> Secret:
    """One stored secret owned by ``owners`` (private: no grant, not public)."""
    doc = Secret(
        name=name,
        description="A planted dummy secret",
        value=SecretStr(BOX.encrypt("planted-dummy-value")),
        access=Access(owners=owners or ["u-1"]),
    )
    await sp.get_storage(Secret).create(doc)
    return doc


def _provider(sp) -> StoreSecretProvider:
    return StoreSecretProvider(sp, BOX)


class _Inner(BaseModel):
    key: SecretStr


class _Row(BaseModel):
    flat: SecretStr
    inner: _Inner
    headers: dict[str, SecretStr] = Field(default_factory=dict)


def _row(flat: str = "${secret:OPEN_KEY}", inner: str = "${secret:OPEN_KEY}", **headers: str) -> _Row:
    return _Row(flat=SecretStr(flat), inner=_Inner(key=SecretStr(inner)), headers={k: SecretStr(v) for k, v in headers.items()})


async def _refused(exc: Exception) -> EntityCheckError:
    assert isinstance(exc, EntityCheckError)
    assert exc.kind == "validation"
    assert exc.code == CODE
    assert exc.field
    return exc


@pytest.mark.asyncio
async def test_a_name_with_no_row_and_no_env_is_refused_at_the_flat_path(fake_storage_provider) -> None:
    with pytest.raises(EntityCheckError) as einfo:
        await check_secret_references(_row(), person=OWNER, provider=_provider(fake_storage_provider))

    exc = await _refused(einfo.value)
    assert exc.field == "flat"
    assert "NO_SUCH_NAME" not in exc.message
    assert "OPEN_KEY" in exc.message
    # The tool answers the same text, the field path first.
    assert exc.tool_message() == f"flat: {exc.message}"
    assert exc.tool_error_type == "validation-error"


@pytest.mark.asyncio
async def test_a_secret_the_writer_may_not_read_is_refused_at_the_nested_path(fake_storage_provider) -> None:
    await _seed(fake_storage_provider)
    row = _row(flat="a literal", inner="${secret:OPEN_KEY}")

    with pytest.raises(EntityCheckError) as einfo:
        await check_secret_references(row, person=STRANGER, provider=_provider(fake_storage_provider))

    exc = await _refused(einfo.value)
    assert exc.field == "inner.key"
    assert "OPEN_KEY" in exc.message


async def test_a_page_names_no_secret_also_when_an_admin_looks_at_it(fake_storage_provider) -> None:
    await _seed(fake_storage_provider)
    viewer = Person(user_id="u-3", role="admin", artifact_id="page-1")
    with pytest.raises(EntityCheckError, match="OPEN_KEY"):
        await check_secret_references(_row(), person=viewer, provider=_provider(fake_storage_provider))
    assert await check_secret_references(_row("a", "b"), person=viewer, provider=_provider(fake_storage_provider)) == {}


@pytest.mark.asyncio
async def test_a_dict_entry_is_refused_at_its_entry_path(fake_storage_provider) -> None:
    await _seed(fake_storage_provider)
    row = _row(flat="a literal", inner="a literal", Authorization="${secret:OPEN_KEY}")

    with pytest.raises(EntityCheckError) as einfo:
        await check_secret_references(row, person=STRANGER, provider=_provider(fake_storage_provider))

    assert (await _refused(einfo.value)).field == "headers.Authorization"


@pytest.mark.asyncio
async def test_a_mixed_literal_and_placeholder_is_checked_like_any_other_text(fake_storage_provider) -> None:
    row = _row(flat="prefix ${secret:MISSING_NAME} suffix", inner="a literal")

    with pytest.raises(EntityCheckError) as einfo:
        await check_secret_references(row, person=OWNER, provider=_provider(fake_storage_provider))

    exc = await _refused(einfo.value)
    assert "MISSING_NAME" in exc.message


@pytest.mark.asyncio
async def test_the_writers_own_secret_passes_and_returns_the_reference_map(fake_storage_provider) -> None:
    await _seed(fake_storage_provider)
    # The pass returns the reference map it checked (dotted field path to the names its value names,
    # in field order): what the referrer stamp diffs against the row being replaced.
    assert await check_secret_references(_row(), person=OWNER, provider=_provider(fake_storage_provider)) == {
        "flat": ["OPEN_KEY"],
        "inner.key": ["OPEN_KEY"],
    }


@pytest.mark.asyncio
async def test_a_shared_secret_passes(fake_storage_provider) -> None:
    await fake_storage_provider.get_storage(Secret).create(
        Secret(name="SHARED_KEY", description="d", value=SecretStr(BOX.encrypt("planted-dummy-value")),
               access=Access(grants={"u-1": "read"}))
    )
    await check_secret_references(_row(flat="${secret:SHARED_KEY}", inner="a literal"), person=OWNER, provider=_provider(fake_storage_provider))


@pytest.mark.asyncio
async def test_an_admin_passes_for_any_secret(fake_storage_provider) -> None:
    await _seed(fake_storage_provider, owners=["u-2"])
    await check_secret_references(_row(), person=ADMIN, provider=_provider(fake_storage_provider))


@pytest.mark.asyncio
async def test_an_env_only_name_passes(fake_storage_provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIMER_SECRET_ENV_ONLY", "an-env-value")
    await check_secret_references(
        _row(flat="${secret:env_only}", inner="a literal"), person=STRANGER, provider=_provider(fake_storage_provider)
    )


@pytest.mark.asyncio
async def test_without_a_provider_the_check_is_a_noop(fake_storage_provider) -> None:
    # An unwired install (or a standalone builder) has no secret backend, and resolve_row resolves
    # nothing there: the write check is the mirror image and answers nothing either.
    await check_secret_references(_row(), person=OWNER, provider=None)


@pytest.mark.asyncio
async def test_a_row_without_placeholders_passes(fake_storage_provider) -> None:
    # No placeholder anywhere maps to nothing: the reference map the referrer stamp diffs on is empty.
    assert await check_secret_references(
        _row(flat="a literal", inner="another literal"), person=STRANGER, provider=_provider(fake_storage_provider)
    ) == {}


@pytest.mark.asyncio
async def test_a_real_row_kind_walks_its_config_and_headers(fake_storage_provider) -> None:
    """The walk covers the stored row kinds, not only the synthetic one: a toolset's MCP headers."""
    await _seed(fake_storage_provider)
    row = Toolset.model_validate(
        {"id": "kb", "provider": "mcp",
         "config": {"transport": "http", "config": {"url": "http://example.com/mcp",
                                                    "headers": {"Authorization": "${secret:OPEN_KEY}"}}}}
    )
    with pytest.raises(EntityCheckError) as einfo:
        await check_secret_references(row, person=STRANGER, provider=_provider(fake_storage_provider))
    assert (await _refused(einfo.value)).field == "config.config.headers.Authorization"
