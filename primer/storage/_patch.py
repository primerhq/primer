"""The backend-independent half of :meth:`primer.int.Storage.patch_if`: spec validation, :func:`raw_generation`, the
canonical rewrite and the two SQL compilers (pure: text and parameters, no connection).

``patch_if`` writes only the caller's fields, in one statement, and only if ``where`` still matches. The full semantics
(nested paths, canonical storage, refusals) are in ``docs/dev/architecture/storage.md``.
"""

from __future__ import annotations

import json
import types
import typing
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from pydantic import SecretStr
from pydantic_core import to_jsonable_python

from primer.model.common import dump_for_storage
from primer.storage.secret_fields import holds_secret

if TYPE_CHECKING:
    from primer.storage.sealing import Sealer

#: Deepest path ``set_paths`` accepts. The deepest real one is
#: ``("parked_state", "resume_event_payloads", dispatch_key)``, depth 3.
MAX_PATH_DEPTH = 4

_FORBIDDEN_IN_KEY = ('"', "\\")

#: Each distinct parent is repeated three times in the compiled expression (statement size, and SQLite's bind count,
#: grow as 3^parents), so the caps keep a bad spec from building a huge statement.
MAX_DISTINCT_PARENTS = 4
MAX_PATCH_KEYS = 32
MAX_LEAVES = 16

#: A ``where`` key: a top-level field name, or a path (a tuple, like a ``set_paths`` key) to a nested leaf.
WhereKey = str | tuple[str, ...]

#: Scalar types a ``where`` clause may name. ``bool`` is listed before ``int`` wherever order matters,
#: because ``True`` is an ``int`` in Python and must stay a JSON boolean.
_WHERE_SCALARS = (str, int, float, bool, type(None))


def raw_generation(entity: Any, field: str) -> Any:
    """The CANONICAL stored value of ``field`` (the ``dump_for_storage`` form), to use in a ``where``.

    Never build the value yourself: ``dt.isoformat()`` differs from pydantic's ``Z`` form and would be refused for ever.
    So is a document written non-canonically by something else, which :func:`primer.storage.cas.patch_if_checked`
    reports.
    """
    dumped = dump_for_storage(entity)
    if field not in dumped:
        raise PatchSpecError(f"{type(entity).__name__} has no stored field {field!r}")
    return dumped[field]


_MISSING = object()


class PatchSpecError(ValueError):
    """The ``patch_if`` call itself is wrong. Backends re-raise it (and a pydantic ``ValidationError``) as themselves;
    any other ``ValueError`` raised under a write is a backend failure.
    """


class PatchValueError(PatchSpecError):
    """A ``PatchSpecError`` about a supplied VALUE (one strict JSON cannot hold, or invalid Unicode), so a caller
    writing values it was handed can tell it from a malformed spec of its own.
    """


def json_equal(a: Any, b: Any) -> bool:
    """JSON-typed equality, the rule ``where`` uses: ``True`` is not ``1`` and not ``"true"``, ``1`` equals ``1.0``,
    objects and arrays compare element by element."""
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, str) and isinstance(b, str):  # a StoredSecret compares as its text
        return a == b
    return type(a) is type(b) and a == b


def json_identical(a: Any, b: Any) -> bool:
    """Stricter than :func:`json_equal`: also tells ``5`` from ``5.0``. Decides whether a stored value must be
    rewritten to the canonical dump (the spelling matters to text comparisons; ``where`` compares by value)."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(json_identical(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(json_identical(x, y) for x, y in zip(a, b))
    if isinstance(a, str) and isinstance(b, str):  # a StoredSecret compares as its text
        return a == b
    return type(a) is type(b) and a == b


def _accepts_none(annotation: Any) -> bool:
    """Whether an annotation MAY hold ``None``. Unrecognised forms count as nullable: the unsafe error is a stale guard
    on the default matching a newer stored null.
    """
    if annotation is None or annotation is Any or annotation is type(None) or annotation is object:
        return True
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        return _accepts_none(typing.get_args(annotation)[0])
    if origin is typing.Union or origin is types.UnionType:
        return any(_accepts_none(arg) for arg in typing.get_args(annotation))
    if origin is typing.Literal:
        return None in typing.get_args(annotation)
    if origin is not None:
        return not isinstance(origin, type)     # list[int], dict[str, X]: a real class; anything else: unknown
    return not isinstance(annotation, type)     # int, str, an Enum, a BaseModel: a class; anything else: unknown


def _default_as_stored(model_cls: Any, field: str) -> Any:
    """The JSON form of ``field``'s default on ``model_cls``, or ``_MISSING`` (required, unknown, or a factory
    that needs validated data)."""
    info = getattr(model_cls, "model_fields", {}).get(field)
    # A nullable field is left alone: there ``None`` already means a stored null, and a stale default could overwrite a
    # newer one. A factory default is never called and a secret default is never serialised.
    if info is None or info.is_required() or info.default_factory is not None or _accepts_none(info.annotation):
        return _MISSING
    default = info.default
    if isinstance(default, SecretStr):
        return _MISSING
    return to_jsonable_python(default)


def normalise_where(model_cls: Any, where: Mapping[WhereKey, Sequence[Any]]) -> dict[WhereKey, list[Any]]:
    """``where`` with each guard that names a field's DEFAULT also matching the absent key, which is how the model reads
    a row older than the field. Paths, unknown fields, fields without a default and guards allowing ``None`` are left
    alone. A guard that compares a secret is refused: the stored value is sealed and no two seals are alike.
    """
    out: dict[WhereKey, list[Any]] = {}
    for field, allowed in where.items():
        values = list(allowed)
        path = field if isinstance(field, str) else ".".join(field)
        if any(v is not None for v in values) and hasattr(model_cls, "model_fields") and holds_secret(model_cls, path):
            raise PatchSpecError(
                f"where[{field!r}] compares a secret of {model_cls.__name__}, "
                "which is stored sealed: guard another field"
            )
        default = _default_as_stored(model_cls, field)
        if (
            default is not _MISSING
            and not any(v is None for v in values)
            and any(json_equal(v, default) for v in values)
        ):
            values.append(None)
        out[field] = values
    return out


def check_known_fields(
    model_cls: Any, patch: Mapping[str, Any], set_paths: Mapping[tuple[str, ...], Any],
) -> None:
    """Reject a patch or path root that is not a model field (unless extras are allowed): a typo would otherwise write a
    key nothing reads and report success.
    """
    config = getattr(model_cls, "model_config", {})
    if config.get("extra") == "allow":
        return
    known = set(getattr(model_cls, "model_fields", {}))
    unknown = sorted({*patch, *(path[0] for path in set_paths)} - known)
    if unknown:
        raise PatchSpecError(f"{model_cls.__name__} has no field {unknown[0]!r} (patch_if writes known fields only)")


def canonical_fixup(
    entity: Any,
    stored: Mapping[str, Any],
    patch: Mapping[str, Any],
    set_paths: Mapping[tuple[str, ...], Any],
    *,
    canonical: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The patched top-level fields whose stored form differs from the model's canonical dump, to write back in the same
    transaction (empty when already canonical).

    Raises :class:`PatchSpecError`, rolling the write back, for a leaf the model does not carry or a canonical value
    strict JSON cannot hold.
    """
    canonical = dump_for_storage(entity) if canonical is None else canonical
    for path in set_paths:
        # A leaf the model does not carry would be reported written and then dropped by the rewrite: refuse it.
        node: Any = canonical
        for part in path:
            if not isinstance(node, dict) or part not in node:
                raise PatchSpecError(
                    f"set_paths {path!r} is not part of {type(entity).__name__} (the model drops it); patch_if writes "
                    "fields the model carries"
                )
            node = node[part]
    roots = {*patch, *(path[0] for path in set_paths)}
    fixup = {
        key: canonical[key]
        for key in sorted(roots)
        if key in canonical and not json_identical(stored.get(key), canonical[key])
    }
    for key, value in fixup.items():
        check_canonical_json(type(entity).__name__, key, value)
    return fixup


def sealed_fixup(
    sealer: Sealer,
    table: str,
    row_id: str,
    entity: Any,
    raw: dict,
    patch: Mapping[str, Any],
    set_paths: Mapping[tuple[str, ...], Any],
) -> dict[str, Any]:
    """What ``patch_if`` writes back over ``raw``, the row its UPDATE returned: :func:`canonical_fixup` against the
    opened document, plus every field where ``raw`` still holds a secret unsealed, all of it sealed.
    """
    model = type(entity)
    canonical = dump_for_storage(entity)
    opened = sealer.open_row(model, table, row_id, raw)
    fixup = canonical_fixup(entity, opened, patch, set_paths, canonical=canonical)
    fixup.update({name: canonical[name] for name in sealer.left_plain(model, canonical, raw)})
    return sealer.seal_patch(model, table, row_id, fixup, {})[0]


def check_canonical_json(model_name: str, key: str, value: Any) -> None:
    """Refuse a canonical value strict JSON cannot hold (``"nan"`` in a float field is a NaN once validated), so the
    write rolls back. Shared with the test fake. The message names the field, never the value.
    """
    try:
        _check_json(value, key)
    except PatchValueError:
        raise PatchValueError(
            f"{model_name}.{key} is not representable as strict JSON once the model has validated the patch "
            "(a non-finite float, a surrogate code point in a string or a key, or a value or key type JSON cannot "
            "encode); patch_if writes values the model can store"
        ) from None


def _check_key(key: Any, what: str) -> None:
    if not isinstance(key, str) or key == "":
        raise PatchSpecError(f"{what} must be a non-empty string, got {key!r}")
    _check_encodable(key, what)
    if any(ch in key for ch in _FORBIDDEN_IN_KEY) or any(ord(ch) < 0x20 for ch in key):
        raise PatchSpecError(
            f"{what} {key!r} contains a quote, a backslash or a control character, which "
            "patch_if rejects on every backend so SQLite and Postgres stay identical"
        )


def _check_encodable(text: str, what: str) -> None:
    """Reject a string that cannot be UTF-8 encoded (a surrogate): ``json.dumps`` escapes it and the backend then fails
    or stores it. The error names the field, never the value.
    """
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise PatchValueError(
            f"{what} holds a string that is not valid Unicode (a surrogate code point), which no backend can store"
        ) from None


def _check_json(value: Any, what: str) -> None:
    try:
        # ensure_ascii=False keeps a surrogate code point (anywhere in the value, keys included) in the text so the encode check sees it.
        text = json.dumps(value, allow_nan=False, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise PatchValueError(f"{what} is not JSON-ready: {exc}") from exc
    _check_encodable(text, what)


def _where_key(key: Any) -> WhereKey:
    """A validated ``where`` key: a field name, or a path held to the rules of a ``set_paths`` path (a one-element path is the field)."""
    if isinstance(key, tuple):
        if not key or len(key) > MAX_PATH_DEPTH:
            raise PatchSpecError(f"a where path must be a non-empty tuple at most {MAX_PATH_DEPTH} deep, got {key!r}")
        for part in key:
            _check_key(part, "where path element")
        field: WhereKey = key[0] if len(key) == 1 else key
    else:
        _check_key(key, "where field")
        field = key
    if key == "id" or (isinstance(key, tuple) and key[0] == "id"):
        raise PatchSpecError(
            "where cannot name 'id': the id is a column, not part of the stored document"
        )
    return field


def validate_where(where: Mapping[WhereKey, Sequence[Any]]) -> dict[WhereKey, list[Any]]:
    """Validate and copy ``where`` guards alone, by the rules of ``patch_if``, before any SQL."""
    if not where:
        raise PatchSpecError("a guarded mutation needs a non-empty where")
    where_d: dict[WhereKey, list[Any]] = {}
    for key, allowed in where.items():
        field = _where_key(key)
        if field in where_d:
            raise PatchSpecError(f"where names {field!r} twice (a one-element path is the field itself)")
        if isinstance(allowed, (str, bytes)) or not isinstance(allowed, Sequence):
            raise PatchSpecError(
                f"where[{field!r}] must be a LIST of allowed values, got {type(allowed).__name__} "
                "(a bare string would be read as a list of its characters and never match)"
            )
        values = list(allowed)
        if not values:
            raise PatchSpecError(f"where[{field!r}] is empty, which can never match")
        for v in values:
            if not isinstance(v, _WHERE_SCALARS):
                raise PatchSpecError(
                    f"where[{field!r}] holds {type(v).__name__}; use a JSON scalar "
                    "(raw_generation gives the canonical value of a field)"
                )
            _check_json(v, f"where[{field!r}]")
        where_d[field] = values
    return where_d


def validate_patch(
    patch: Mapping[str, Any] | None,
    set_paths: Mapping[tuple[str, ...], Any] | None,
    where: Mapping[WhereKey, Sequence[Any]],
) -> tuple[dict[str, Any], dict[tuple[str, ...], Any], dict[WhereKey, list[Any]]]:
    """Validate a spec's SHAPE before any I/O, so every backend and the test fake refuse the same calls; returns copies.

    It needs a ``patch`` or ``set_paths`` and a ``where``, within the caps. Keys are non-empty strings without quotes,
    backslashes, control characters or surrogates, and never ``id``; paths are bounded, and none is a prefix of another
    or rooted at a patch key; values are strict JSON. Model fields are :func:`check_known_fields`' job, and survival
    through the model is :func:`canonical_fixup`'s. Raises :class:`PatchSpecError`.
    """
    patch_d = dict(patch or {})
    paths_d = dict(set_paths or {})

    if not patch_d and not paths_d:
        raise PatchSpecError("patch_if needs a non-empty patch or set_paths")
    if len(patch_d) > MAX_PATCH_KEYS or len(paths_d) > MAX_LEAVES:
        raise PatchSpecError(
            f"patch_if takes at most {MAX_PATCH_KEYS} patch keys and {MAX_LEAVES} set_paths leaves"
        )
    if not where:
        raise PatchSpecError(
            "patch_if needs a non-empty where: an unguarded field-scoped write is Storage.update's job, "
            "and an empty guard would hide a caller that forgot its generation"
        )
    for key, value in patch_d.items():
        _check_key(key, "patch key")
        if key == "id":
            raise PatchSpecError("patch_if cannot change the id")
        _check_json(value, f"patch[{key!r}]")

    for path, value in paths_d.items():
        if not isinstance(path, tuple) or not path:
            raise PatchSpecError(f"set_paths key must be a non-empty tuple, got {path!r}")
        if len(path) > MAX_PATH_DEPTH:
            raise PatchSpecError(
                f"set_paths path {path!r} is deeper than {MAX_PATH_DEPTH}; "
                "patch_if is for shallow field-scoped writes"
            )
        for part in path:
            _check_key(part, "set_paths element")
        if path[0] == "id":
            raise PatchSpecError("patch_if cannot change the id")
        if path[0] in patch_d:
            raise PatchSpecError(
                f"{path[0]!r} is in both patch and set_paths; write it one way or the other"
            )
        _check_json(value, f"set_paths[{path!r}]")
    ordered = sorted(paths_d)
    for a, b in zip(ordered, ordered[1:]):
        if b[: len(a)] == a:
            raise PatchSpecError(f"set_paths {a!r} is a prefix of {b!r}; the write order would decide")
    if len(parent_paths(paths_d)) > MAX_DISTINCT_PARENTS:
        raise PatchSpecError(
            f"set_paths touches more than {MAX_DISTINCT_PARENTS} distinct parent objects; "
            "the compiled statement grows as 3^parents"
        )

    return patch_d, paths_d, validate_where(where)


def _value_at(doc: Mapping[str, Any], key: WhereKey) -> Any:
    """What a ``where`` key names in ``doc``: the field, or the leaf a path names (``None`` when absent, under an absent or non-object parent too)."""
    if not isinstance(key, tuple):
        return doc.get(key)
    node: Any = doc
    for part in key:
        if not isinstance(node, Mapping) or part not in node:
            return None
        node = node[part]
    return node


def document_matches(doc: Mapping[str, Any], where: Mapping[WhereKey, Sequence[Any]]) -> bool:
    """Whether a stored document satisfies a ``where``, in Python: only a cross-check of the database's verdict, which
    stays the authority on whether a write applies.
    """
    return all(
        any(json_equal(_value_at(doc, field), v) for v in allowed)
        for field, allowed in where.items()
    )


def parent_paths(set_paths: Mapping[tuple[str, ...], Any]) -> list[tuple[str, ...]]:
    """Every distinct proper prefix of every path, shallowest first (the ensure order)."""
    parents: set[tuple[str, ...]] = set()
    for path in set_paths:
        for depth in range(1, len(path)):
            parents.add(path[:depth])
    return sorted(parents, key=lambda p: (len(p), p))


def compile_postgres(
    patch: Mapping[str, Any],
    set_paths: Mapping[tuple[str, ...], Any],
    where: Mapping[WhereKey, Sequence[Any]],
    *,
    first_param: int,
) -> tuple[str, str, list[Any]]:
    """Return ``(set_expression, where_sql, params)``, placeholders from ``$first_param`` (``$1`` is the id). The new
    document is one expression over the row's own ``data``, so there is no read-modify-write.
    """
    params: list[Any] = []

    def ph(value: Any, cast: str) -> str:
        params.append(value)
        return f"${first_param + len(params) - 1}::{cast}"

    acc = "data"
    if patch:
        acc = f"(data || {ph(json.dumps(dict(patch), allow_nan=False), 'jsonb')})"
    for parent in parent_paths(set_paths):
        p = ph(list(parent), "text[]")
        acc = (
            f"(CASE WHEN jsonb_typeof({acc} #> {p}) = 'object' THEN {acc} "
            f"ELSE jsonb_set({acc}, {p}, '{{}}'::jsonb, true) END)"
        )
    for path in sorted(set_paths):
        acc = (
            f"jsonb_set({acc}, {ph(list(path), 'text[]')}, "
            f"{ph(json.dumps(set_paths[path], allow_nan=False), 'jsonb')}, true)"
        )

    clauses: list[str] = []
    for field, allowed in where.items():
        # A path is read one text key at a time: ``->`` with a text key on an array is NULL, so a path never indexes into one (as on SQLite).
        target = "(data" + "".join(f" -> {ph(part, 'text')}" for part in (field if isinstance(field, tuple) else (field,))) + ")"
        parts: list[str] = []
        non_null = [v for v in allowed if v is not None]
        if non_null:
            arr = ph(json.dumps(non_null, allow_nan=False), "jsonb")
            # A filter on the row, never ``IN (SELECT ...)``: the planner makes that a semi-join, and the re-check after
            # a row lock then refuses a row another writer moved to ANOTHER allowed value. ``= ANY(ARRAY(...))``
            # re-checks the whole list.
            parts.append(f"{target} = ANY(ARRAY(SELECT jsonb_array_elements({arr})))")
        if any(v is None for v in allowed):
            parts.append(f"({target} IS NULL OR {target} = 'null'::jsonb)")
        clauses.append("(" + " OR ".join(parts) + ")")
    return acc, " AND ".join(clauses), params


def _sqlite_path(path: Sequence[str]) -> str:
    return "$" + "".join(f'."{part}"' for part in path)


def compile_sqlite(
    patch: Mapping[str, Any],
    set_paths: Mapping[tuple[str, ...], Any],
    where: Mapping[WhereKey, Sequence[Any]],
) -> tuple[str, list[Any], str, list[Any]]:
    """Return ``(set_expression, set_params, where_sql, where_params)``; the caller binds ``set_params + [id] +
    where_params``, in SQL text order. An ensure step repeats the accumulator, and its parameters, three times, hence
    the parent cap in ``validate_patch``.
    """
    acc = "data"
    acc_params: list[Any] = []
    for key in patch:
        acc = f"json_set({acc}, ?, json(?))"
        acc_params = acc_params + [_sqlite_path((key,)), json.dumps(patch[key], allow_nan=False)]
    for parent in parent_paths(set_paths):
        path = _sqlite_path(parent)
        acc_text = acc
        acc = (
            f"(CASE WHEN json_type({acc_text}, ?) = 'object' THEN {acc_text} "
            f"ELSE json_set({acc_text}, ?, json('{{}}')) END)"
        )
        # Textual order: json_type(ACC, ?) -> THEN ACC -> ELSE json_set(ACC, ?, ...).
        acc_params = [*acc_params, path, *acc_params, *acc_params, path]
    for leaf in sorted(set_paths):
        acc = f"json_set({acc}, ?, json(?))"
        acc_params = acc_params + [_sqlite_path(leaf), json.dumps(set_paths[leaf], allow_nan=False)]

    where_params: list[Any] = []
    clauses: list[str] = []
    for field, allowed in where.items():
        path = _sqlite_path(field if isinstance(field, tuple) else (field,))
        parts: list[str] = []
        for v in allowed:
            if v is None:
                parts.append("(json_type(data, ?) IS NULL OR json_type(data, ?) = 'null')")
                where_params += [path, path]
            elif isinstance(v, bool):
                parts.append("json_type(data, ?) = ?")
                where_params += [path, "true" if v else "false"]
            elif isinstance(v, (int, float)):
                # One numeric rule on every backend: 1 equals 1.0 (jsonb numeric equality), but a
                # number never equals a string or a boolean.
                parts.append(
                    "(json_type(data, ?) IN ('integer', 'real') AND json_extract(data, ?) = ?)"
                )
                where_params += [path, path, v]
            else:
                parts.append("(json_type(data, ?) = 'text' AND json_extract(data, ?) = ?)")
                where_params += [path, path, v]
        clauses.append("(" + " OR ".join(parts) + ")")
    return acc, acc_params, " AND ".join(clauses), where_params
