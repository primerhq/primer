"""The write-time check for ``${secret:NAME}`` in credential fields.

Every write surface (REST pre-write hooks and system tools) runs :func:`check_secret_references` before storing, so a
misspelt or unusable name is refused at save. Every placeholder counts, mixed with literal text or not. The refusal
(``secret_not_usable``) names the field and the secret, never a value. A pass returns the reference map, so a hook can
tell new references from unchanged ones.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, SecretStr

from primer.common.entity_checks import EntityCheckError
from primer.model.except_ import ConfigError, SecretNotUsableError
from primer.secret.placeholders import find_placeholders

if TYPE_CHECKING:
    from primer.access.person import Person
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage_provider import StorageProvider

#: The stable machine name of a refused reference: the EntityCheckError's ``code`` and the suffix of
#: the RFC 7807 type the REST hooks answer (``/errors/secret-not-usable``).
CODE = "secret_not_usable"

__all__ = [
    "CODE",
    "check_secret_references",
    "reference_fields",
    "referrer_identity",
    "referrer_to_record",
    "secret_not_usable_error",
    "secret_referrer_after_write",
]


def reference_fields(row: BaseModel) -> dict[str, list[str]]:
    """Each ``SecretStr`` field's dotted path (nested and dict keys included) to the secret names in it, walking exactly
    what ``resolve_row`` resolves.
    """
    fields: dict[str, list[str]] = {}
    _walk(row, "", fields)
    return fields


async def check_secret_references(
    row: BaseModel,
    *,
    person: "Person",
    provider: "SecretProvider | None",
) -> dict[str, list[str]]:
    """Refuse a write that names a secret the WRITER may not use; else return :func:`reference_fields`.

    A name with no row passes only if a ``PRIMER_SECRET_`` variable is set; a row needs a level on it; admins pass for
    any, and a page for none. Raises ``EntityCheckError`` naming the field and secret, never a value. ``provider=None``
    checks nothing, as nothing would resolve.
    """
    fields = reference_fields(row)
    if provider is None:
        return fields
    for path, names in fields.items():
        for name in names:
            if person.artifact_id is not None or await provider.get_secret(name, identity=person) is None:
                raise EntityCheckError(
                    "validation",
                    f"secret {name!r} is not usable by the writer",
                    code=CODE,
                    field=path,
                )
    return fields


def secret_not_usable_error(exc: EntityCheckError) -> SecretNotUsableError:
    """The REST twin of a refused reference: a 422 ``secret_not_usable`` with the same text the tool answers."""
    return SecretNotUsableError(exc.tool_message())


def secret_referrer_after_write(
    incoming: BaseModel, stored: "BaseModel | None", writer_id: str | None,
) -> str | None:
    """The row's ``secret_referrer`` after a write: a new or changed reference records the writer.

    Unchanged or merely dropped references keep the recorded person; a principal with no user id records nobody, keeping
    the stamp; a create with no reference records nobody.
    """
    if writer_id is None:
        return getattr(stored, "secret_referrer", None) if stored is not None else None
    incoming_pairs = _pairs(reference_fields(incoming))
    if stored is None:
        return writer_id if incoming_pairs else None
    if incoming_pairs <= _pairs(reference_fields(stored)):
        return getattr(stored, "secret_referrer", None)
    return writer_id


async def referrer_identity(
    row: BaseModel, storage_provider: "StorageProvider | None", *, site: str,
) -> "Person | None":
    """Who a build resolves ``row``'s references as: the LIVE user row of ``secret_referrer``, so their current role
    counts.

    A deleted or disabled referrer is a ``ConfigError`` (fail closed). ``None`` without a referrer, a reference or
    storage, and the build resolves as nobody.
    """
    from primer.access.person import Person
    from primer.model.user import User

    referrer = getattr(row, "secret_referrer", None)
    if storage_provider is None or not referrer:
        return None
    names: list[str] = []
    for field_names in reference_fields(row).values():
        for name in field_names:
            if name not in names:
                names.append(name)
    if not names:
        return None
    user = await storage_provider.get_storage(User).get(referrer)
    if user is None:
        raise ConfigError(
            f"{site}: the row's referrer {referrer!r} no longer exists; "
            f"the references ({_join(names)}) fail closed"
        )
    if user.disabled:
        raise ConfigError(
            f"{site}: the row's referrer {referrer!r} is disabled; "
            f"the references ({_join(names)}) fail closed"
        )
    return Person(user_id=referrer, role=user.role)


async def referrer_to_record(
    row: BaseModel, person: "Person", storage_provider: "StorageProvider", provider: "SecretProvider | None",
) -> str | None:
    """The id to record on ``row`` so its secrets resolve for the acting ``person``; ``None`` leaves it as it is.

    A live recorded person who may use every one is kept; otherwise ``person`` is checked (``EntityCheckError``) and
    recorded. Admin-only kinds only: it lends the actor's access to a row that a plain user would own.
    """
    if provider is None or person.user_id is None or not reference_fields(row):
        return None
    try:
        recorded = await referrer_identity(row, storage_provider, site="the recorded referrer")
        if recorded is not None:
            await check_secret_references(row, person=recorded, provider=provider)
            return None
    except (ConfigError, EntityCheckError):
        pass  # deleted, disabled or no longer allowed: the acting person replaces them
    await check_secret_references(row, person=person, provider=provider)
    return person.user_id


def _pairs(fields: dict[str, list[str]]) -> frozenset[tuple[str, str]]:
    """The ``(dotted field, secret name)`` pairs of a reference map."""
    return frozenset((path, name) for path, names in fields.items() for name in names)


def _join(names: list[str]) -> str:
    return ", ".join(f"{name!r}" for name in names)


def _walk(model: BaseModel, path: str, fields: dict[str, list[str]]) -> None:
    """One model's fields of :func:`reference_fields`; nested models recurse with the dotted path so far."""
    if getattr(type(model), "secrets_read_at_use", False):
        return
    # The CLASS's fields: ``model_fields`` on an instance is deprecated since Pydantic 2.11.
    for field_name in type(model).model_fields:
        value = getattr(model, field_name, None)
        field_path = f"{path}.{field_name}" if path else field_name
        if isinstance(value, SecretStr):
            names = find_placeholders(value.get_secret_value())
            if names:
                fields[field_path] = names
        elif isinstance(value, BaseModel):
            _walk(value, field_path, fields)
        elif isinstance(value, dict) and value and all(isinstance(v, SecretStr) for v in value.values()):
            for key, entry in value.items():
                names = find_placeholders(entry.get_secret_value())
                if names:
                    fields[f"{field_path}.{key}"] = names
