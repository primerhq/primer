"""The write-time check for ``${secret:NAME}`` placeholders in credential fields (spec 5.2).

Every write surface of every row kind in spec 2 (the REST pre-write hooks and the system tools) runs
:func:`check_secret_references` before it stores, so a misspelt name or a secret the writer may not
use is refused at save (422 ``secret_not_usable`` at REST, ``type=validation-error`` from the tools),
not at the first build. The check covers EVERY placeholder in a ``SecretStr`` field, not only a field
whose whole value is exactly one placeholder (spec 5.1): a mixed literal-and-placeholder is refused
just like a reference, so no name the writer may not use is ever stored.

The refusal is one :class:`~primer.common.entity_checks.EntityCheckError` (kind ``validation``, code
:data:`CODE`) whose ``field`` is the dotted path of the offending field and whose message names the
secret - never a value - and both surfaces answer it: the REST hooks re-raise
:func:`secret_not_usable_error` (a 422 whose RFC 7807 type is ``/errors/secret-not-usable``) and the
tools map the same error to ``type=validation-error`` with the same text (the field path first).

On a pass, the check returns the reference map it checked - the dotted ``SecretStr`` field path to
the names its value names - so a write hook that knows the row it replaces can tell the NEW or
CHANGED references from the unchanged ones (the ``secret_referrer`` stamp, Task 2): the map of the
incoming row and of the stored one diff exactly where a reference entered or moved.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, SecretStr

from primer.common.entity_checks import EntityCheckError
from primer.model.except_ import SecretNotUsableError
from primer.secret.placeholders import find_placeholders

if TYPE_CHECKING:
    from primer.access.person import Person
    from primer.int.secret_provider import SecretProvider

#: The stable machine name of a refused reference: the EntityCheckError's ``code`` and the suffix of
#: the RFC 7807 type the REST hooks answer (``/errors/secret-not-usable``).
CODE = "secret_not_usable"

__all__ = ["CODE", "check_secret_references", "reference_fields", "secret_not_usable_error"]


def reference_fields(row: BaseModel) -> dict[str, list[str]]:
    """The reference map of ``row``: every ``SecretStr`` field's dotted path to the secret names its
    value names (first-appearance order), in field order.

    Walks exactly the fields :func:`primer.secret.placeholders.resolve_row` resolves at build time -
    the model's own ``SecretStr`` fields, the ``SecretStr`` fields of its nested models, and its
    ``dict[str, SecretStr]`` fields (the dict key appended to the path) - so a stored row and its
    reference map agree on what a build resolves. A row without placeholders maps to nothing.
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
    """Refuse a write that names a secret the writer may not use (spec 5.2).

    Checks every placeholder of :func:`reference_fields` with the WRITER's identity: a name with no
    store row and no process environment secret is refused, a row the writer holds no level on is
    refused, a name with no row but a ``PRIMER_SECRET_`` variable passes (the environment belongs to
    the operator), and admins pass for any secret. The refusal raises
    :class:`~primer.common.entity_checks.EntityCheckError` (kind ``validation``, code :data:`CODE`)
    naming the dotted field path and the secret, never a value. On a pass the reference map is
    returned (see the module docstring), so the caller can diff it against the row it replaces.

    ``provider`` of ``None`` (an unwired install or a standalone builder) answers nothing: the row
    would resolve no placeholder there either (``resolve_row`` returns it as is), so there is no
    name to check.
    """
    fields = reference_fields(row)
    if provider is None:
        return fields
    for path, names in fields.items():
        for name in names:
            if await provider.get_secret(name, identity=person) is None:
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


def _walk(model: BaseModel, path: str, fields: dict[str, list[str]]) -> None:
    """One model's fields of :func:`reference_fields`; nested models recurse with the dotted path so far."""
    for field_name in model.model_fields:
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
