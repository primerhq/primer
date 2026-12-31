"""Shared base models + serialization helpers reused across the schema."""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from types import MappingProxyType
from typing import Annotated, Any, ClassVar
from uuid import uuid4

from pydantic import (
    AnyUrl,
    BaseModel,
    Field,
    PlainSerializer,
    SecretStr,
    TypeAdapter,
    ValidationInfo,
    model_validator,
)
from pydantic import ValidationError as PydanticValidationError

from primer.common.origin import origin_of
from primer.common.url_userinfo import MASK, MaskCannotBeRestored, carries_mask, restore_userinfo
from primer.model.except_ import ValidationError
from primer.secret.placeholders import placeholder_name


class Identifiable(BaseModel):
    """Mixin granting a string identifier.

    On create the ``id`` may be omitted: a subclass that sets the
    ``_id_prefix`` ClassVar autogenerates ``<prefix>-<hex>`` (e.g.
    ``agent-3f9a1c8d``); a subclass without a prefix still requires an
    explicit id. After validation ``id`` is always a non-empty string.
    """

    # Subclasses that may autogenerate set this to their id prefix.
    _id_prefix: ClassVar[str | None] = None
    _storage_only_fields: ClassVar[frozenset[str]] = frozenset()

    id: str | None = Field(
        default=None,
        description=(
            "Identifier. Optional on create: when omitted, the server "
            "assigns ``<type-prefix>-<hex>`` (e.g. ``agent-3f9a1c8d``). "
            "Immutable after creation."
        ),
    )

    @model_validator(mode="after")
    def _assign_id(self) -> "Identifiable":
        if not self.id:
            prefix = type(self)._id_prefix
            if prefix is None:
                raise ValueError("id is required for this entity type")
            object.__setattr__(self, "id", f"{prefix}-{uuid4().hex[:12]}")
        return self

    def _dump_storage_only_fields(self) -> dict[str, Any]:
        """Dump the storage-only fields; each must also be ``Field(exclude=True)`` so no ordinary dump or response
        schema can show it.
        """
        out: dict[str, Any] = {}
        for name in self._storage_only_fields:
            field = type(self).model_fields[name]
            out[name] = TypeAdapter(field.annotation).dump_python(
                getattr(self, name), mode="json", context=STORAGE_DUMP_CONTEXT,
            )
        return out


class Describeable(Identifiable):
    """Mixin adding a free-form human-readable description to an :class:`Identifiable`.

    Use this for configuration entries that are surfaced to humans (e.g. in
    UIs, logs, or help text) and benefit from a short prose explanation
    alongside their machine identifier.
    """

    description: str = Field(
        ...,
        description="Free-form human-readable description of the entry.",
    )


# --- Serialization helpers ---


# The dump context for storage writes and identity: a field that masks in JSON mode (``MaskedUserinfoUrl``) gives the
# real value for it.
STORAGE_DUMP_CONTEXT: dict[str, Any] = {"storage": True}

# Set while a non-admin reads a global setting: keys then show no trailing characters and URLs no userinfo. A
# ContextVar, as FastAPI dumps with no context.
SERVING_NON_ADMIN: ContextVar[bool] = ContextVar("primer_serving_non_admin", default=False)

# Storage backends validate a read-back row with this, so a validator newer than stored rows lets them through
# (:func:`reading_a_stored_row`): refusing would 500 every read. Writes and uses of the value stay strict.
# Read-only and fresh per row (:func:`stored_row_context`), so a validator cannot change the next row through it.
STORAGE_LOAD_CONTEXT: Mapping[str, Any] = MappingProxyType({"stored_row": True})


def stored_row_context() -> Mapping[str, Any]:
    """A fresh, read-only :data:`STORAGE_LOAD_CONTEXT` for one row's validation."""
    return MappingProxyType({"stored_row": True})


def reading_a_stored_row(info: ValidationInfo) -> bool:
    """Whether this validation is the read-back of a stored row (:data:`STORAGE_LOAD_CONTEXT`), not a write."""
    context = info.context
    return isinstance(context, Mapping) and context.get("stored_row") is True


def _serve_masked_or_reference(secret: SecretStr) -> str:
    """The served form of a credential: the mask, or the reference itself when the whole value is one ``${secret:NAME}``
    (a name, not a value).
    """
    value = secret.get_secret_value()
    if placeholder_name(value) is not None:
        return value
    return MASK


#: The ``secret_referrer`` field of a provider row whose credentials may name secrets.
SECRET_REFERRER_DESCRIPTION = (
    "The user id of the person who last wrote a ${secret:NAME} reference into this row. "
    "Server-set by the write hook when a new or changed reference is written (a request body cannot "
    "choose it); shown on read. The row's references resolve as this person's live account, loaded at "
    "every build; None on rows written before this change: they resolve as nobody."
)

#: A credential that serves a whole-value reference as itself; storage dumps and update helpers read the live value.
ReferenceAwareSecret = Annotated[
    SecretStr,
    PlainSerializer(_serve_masked_or_reference, return_type=str, when_used="json"),
]


class StoredSecret(str):
    """What :func:`dump_for_storage` puts where a ``SecretStr`` was, so a backend can tell which texts to seal."""


def dump_for_storage(entity: BaseModel) -> dict[str, Any]:
    """JSON-mode dump with every secret (and masked URL password) in clear, for storage only: never serve it.

    Anything that fingerprints or compares rows must use it too, since two URLs differing only by password serve the
    same.
    """
    dumped = entity.model_dump(mode="json", context=STORAGE_DUMP_CONTEXT)
    if isinstance(entity, Identifiable):
        dumped.update(entity._dump_storage_only_fields())
    _unmask_secrets(dumped, entity)
    return dumped


def _unmask_secrets(dumped: Any, entity: Any) -> None:
    """Overwrite the masks in ``dumped`` with ``entity``'s values, through models, lists and dicts."""
    if isinstance(entity, BaseModel):
        if not isinstance(dumped, dict):
            return
        for name in entity.__class__.model_fields:
            value = getattr(entity, name, None)
            if value is None or name not in dumped:
                continue
            if isinstance(value, SecretStr):
                dumped[name] = StoredSecret(value.get_secret_value())
            elif isinstance(value, BaseModel):
                _unmask_secrets(dumped[name], value)
            elif isinstance(value, list):
                _unmask_list(dumped[name], value)
            elif isinstance(value, dict):
                _unmask_dict(dumped[name], value)


def _unmask_list(dumped: Any, items: list[Any]) -> None:
    if not isinstance(dumped, list) or len(dumped) != len(items):
        return
    for i, item in enumerate(items):
        if isinstance(item, SecretStr):
            dumped[i] = StoredSecret(item.get_secret_value())
        elif isinstance(item, BaseModel):
            _unmask_secrets(dumped[i], item)
        elif isinstance(item, dict):
            _unmask_dict(dumped[i], item)
        elif isinstance(item, list):
            _unmask_list(dumped[i], item)


def _unmask_dict(dumped: Any, mapping: dict[Any, Any]) -> None:
    if not isinstance(dumped, dict):
        return
    for k, v in mapping.items():
        if k not in dumped:
            continue
        if isinstance(v, SecretStr):
            dumped[k] = StoredSecret(v.get_secret_value())
        elif isinstance(v, BaseModel):
            _unmask_secrets(dumped[k], v)
        elif isinstance(v, list):
            _unmask_list(dumped[k], v)
        elif isinstance(v, dict):
            _unmask_dict(dumped[k], v)


def _matches_served_mask(incoming_plain: str, existing_plain: str) -> bool:
    """True if ``incoming_plain`` could have been served for ``existing_plain``, as the bare mask or the tail-revealing
    ``ApiKeySecret`` one.

    Both are checked: a long secret on a tail-less field is served bare.
    """
    if incoming_plain == "**********":
        return True
    return len(existing_plain) > 4 and incoming_plain == "**********" + existing_plain[-4:]


# Where a model's credentials are sent: a secret restored from the stored row goes to that origin and no other.
_ORIGIN_URL_FIELDS = ("url", "base_url", "endpoint_url", "apiserver_url", "discovery_url", "git_url", "resource_uri", "token_endpoint")

REENTER_KEY = "re-enter the secret: the stored one is kept only for the same origin (scheme, host and port)"
_NOT_A_SECRET = "this is the mask a GET serves, not a secret: re-enter the secret"


def _origin_of_model(model: BaseModel) -> tuple[Any, ...] | None:
    """Origins (scheme, host, port) of ``model``'s URL fields, or ``hostname`` + ``port``; ``None`` if it names no
    destination.
    """
    fields = model.__class__.model_fields
    parts: list[Any] = []
    for name in _ORIGIN_URL_FIELDS:
        if name in fields:
            value = getattr(model, name, None)
            parts.append((name, None if value is None else origin_of(str(value))))
    if "hostname" in fields:
        host = getattr(model, "hostname", None)
        parts.append(("hostname", None if host is None else (str(host).strip().lower(), getattr(model, "port", None))))
    return tuple(parts) or None


def _moved_origin(entity: BaseModel, existing: BaseModel, moved: bool) -> bool:
    """True when ``entity`` or a model it sits in names another origin than the stored one: an endpoint that appeared or went away counts as another origin."""
    if moved:
        return True
    origin = _origin_of_model(entity)
    return origin is not None and origin != _origin_of_model(existing)


def _restore_secret(name: str, new_value: SecretStr, old_value: Any, moved: bool) -> SecretStr | None:
    """The stored secret if ``new_value`` is its served mask, else ``None``.

    A served mask under a MOVED origin is a 422: restoring it would send the stored credential to whatever host the
    update names.
    """
    if not isinstance(old_value, SecretStr) or not _matches_served_mask(new_value.get_secret_value(), old_value.get_secret_value()):
        return None
    if moved:
        raise ValidationError(f"{name}: {REENTER_KEY}")
    return old_value


def preserve_masked_secrets(entity: Any, existing: Any) -> None:
    """Put stored secrets back where a full-replace PUT carried a served mask; mutates ``entity``, so call before
    ``storage.update``.

    A mask is restored only to the origin it was stored for, else 422; a field that never held a secret keeps a
    mask-shaped string as typed.
    """
    _preserve(entity, existing, False)


def _preserve(entity: Any, existing: Any, moved: bool) -> None:
    if not isinstance(entity, BaseModel):
        return
    if not isinstance(existing, BaseModel) or entity.__class__ is not existing.__class__:
        _refuse_masks(entity, "", True)          # nothing stored of this shape to restore from (the config class changed): a served mask in it, a password or a key, would be stored as the value
        return
    moved = _moved_origin(entity, existing, moved)
    for name in entity.__class__.model_fields:
        new_value = getattr(entity, name, None)
        old_value = getattr(existing, name, None)
        if isinstance(new_value, SecretStr):
            restored = _restore_secret(name, new_value, old_value, moved)
            if restored is not None:
                setattr(entity, name, restored)
        elif isinstance(new_value, AnyUrl):
            restored_url = _restored_url(name, new_value, old_value)
            if restored_url is not None:
                setattr(entity, name, restored_url)
        elif isinstance(new_value, str) and name in _ORIGIN_URL_FIELDS:
            setattr(entity, name, restore_served_masked_url(new_value, old_value if isinstance(old_value, str) else None, name=name))
        elif isinstance(new_value, BaseModel):
            _preserve(new_value, old_value, moved)
        elif isinstance(new_value, list):
            _preserve_list(name, new_value, old_value, moved)
        elif isinstance(new_value, dict):
            _preserve_dict(name, new_value, old_value, moved)


REENTER_URL = "re-enter the password: the stored one is kept only for the same origin (scheme, host and port) and user"


def _restored_url(name: str, new_value: AnyUrl, old_value: Any) -> AnyUrl | None:
    """``new_value`` with the stored password back if it carries the served mask, else ``None``.

    An unrestorable mask (other origin or user, nothing stored, too long once restored) is a 422: never stored, never
    sent to another host.
    """
    if not isinstance(old_value, AnyUrl):
        if carries_mask(str(new_value)):
            raise ValidationError(f"{name}: {REENTER_URL}")
        return None
    try:
        restored = restore_userinfo(str(new_value), str(old_value))
    except MaskCannotBeRestored as exc:
        raise ValidationError(f"{name}: {REENTER_URL} ({exc})") from None
    if restored is None:
        return None
    try:
        return type(new_value)(restored)
    except PydanticValidationError:
        raise ValidationError(f"{name}: the URL with the stored password put back is too long; re-enter the password") from None


def _looks_served(plain: str) -> bool:
    """True when ``plain`` has the shape of a mask a GET serves: the bare ``"**********"`` or the tail form (the mask and the last four characters, the ``ApiKeySecret`` shape)."""
    return plain == MASK or (len(plain) == len(MASK) + 4 and plain.startswith(MASK))


def _refuse_masks(value: Any, name: str, secrets: bool) -> None:
    """Refuse a URL that carries the served mask anywhere in ``value`` (a model, a list or a dict of them), and with ``secrets`` a secret that is one: there is nothing stored to restore it from."""
    if isinstance(value, SecretStr):
        if secrets and _looks_served(value.get_secret_value()):
            raise ValidationError(f"{name or 'secret'}: {_NOT_A_SECRET}")
    elif isinstance(value, AnyUrl):
        if carries_mask(str(value)):
            raise ValidationError(f"{name or 'url'}: {REENTER_URL}")
    elif isinstance(value, str) and name in _ORIGIN_URL_FIELDS:
        if carries_mask(value):
            raise ValidationError(f"{name or 'url'}: {REENTER_URL}")
    elif isinstance(value, BaseModel):
        for field in value.__class__.model_fields:
            _refuse_masks(getattr(value, field, None), field, secrets)
    elif isinstance(value, list):
        for item in value:
            _refuse_masks(item, name, secrets)
    elif isinstance(value, dict):
        for key, item in value.items():
            _refuse_masks(item, str(key), secrets)


def refuse_served_masks(entity: Any) -> None:
    """422 a CREATE body that carries a served mask (copying a ``get_*`` answer into ``create_*``): it would be stored
    as the value.
    """
    _refuse_masks(entity, "", True)


def restore_served_masked_url(incoming: str, stored: str | None, *, name: str = "url") -> str:
    """:func:`preserve_masked_secrets` for one plain-``str`` URL field (the OIDC ``discovery_url``): restore the
    password behind a served mask, or 422.
    """
    if not carries_mask(incoming):
        return incoming
    try:
        restored = restore_userinfo(incoming, stored or "")
    except MaskCannotBeRestored as exc:
        raise ValidationError(f"{name}: {REENTER_URL} ({exc})") from None
    return incoming if restored is None else restored


def _preserve_list(name: str, new_items: list[Any], old_items: Any, moved: bool) -> None:
    if not isinstance(old_items, list) or len(old_items) != len(new_items):
        _refuse_masks(new_items, name, True)          # the items cannot be paired with stored ones: a served mask would be stored as the value
        return
    for i, (new_item, old_item) in enumerate(zip(new_items, old_items)):
        if isinstance(new_item, SecretStr):
            restored = _restore_secret(name, new_item, old_item, moved)
            if restored is not None:
                new_items[i] = restored
        elif isinstance(new_item, AnyUrl):
            restored_url = _restored_url(name, new_item, old_item)
            if restored_url is not None:
                new_items[i] = restored_url
        elif isinstance(new_item, str) and name in _ORIGIN_URL_FIELDS:
            new_items[i] = restore_served_masked_url(new_item, old_item if isinstance(old_item, str) else None, name=name)
        elif isinstance(new_item, BaseModel):
            _preserve(new_item, old_item, moved)
        elif isinstance(new_item, dict):
            _preserve_dict(name, new_item, old_item, moved)
        elif isinstance(new_item, list):
            _preserve_list(name, new_item, old_item, moved)


def _preserve_dict(name: str, new_map: dict[Any, Any], old_map: Any, moved: bool) -> None:
    if not isinstance(old_map, dict):
        _refuse_masks(new_map, name, True)
        return
    for k, new_v in new_map.items():
        if k not in old_map:
            _refuse_masks(new_v, f"{name}.{k}", True)          # a key the stored row does not hold: nothing to restore the mask from
            continue
        old_v = old_map[k]
        label = f"{name}.{k}"
        if isinstance(new_v, SecretStr):
            restored = _restore_secret(label, new_v, old_v, moved)
            if restored is not None:
                new_map[k] = restored
        elif isinstance(new_v, AnyUrl):
            restored_url = _restored_url(label, new_v, old_v)
            if restored_url is not None:
                new_map[k] = restored_url
        elif isinstance(new_v, str) and k in _ORIGIN_URL_FIELDS:
            new_map[k] = restore_served_masked_url(new_v, old_v if isinstance(old_v, str) else None, name=label)
        elif isinstance(new_v, BaseModel):
            _preserve(new_v, old_v, moved)
        elif isinstance(new_v, list):
            _preserve_list(label, new_v, old_v, moved)
        elif isinstance(new_v, dict):
            _preserve_dict(label, new_v, old_v, moved)


__all__ = [
    "REENTER_KEY",
    "REENTER_URL",
    "SERVING_NON_ADMIN",
    "STORAGE_DUMP_CONTEXT",
    "STORAGE_LOAD_CONTEXT",
    "Describeable",
    "Identifiable",
    "ReferenceAwareSecret",
    "StoredSecret",
    "dump_for_storage",
    "preserve_masked_secrets",
    "reading_a_stored_row",
    "stored_row_context",
    "refuse_served_masks",
    "restore_served_masked_url",
]
