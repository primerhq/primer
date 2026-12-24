"""Entity kinds whose writes append ``<kind>.created``/``.updated``/``.deleted`` events in the same transaction.

Routers register them at build time; the storage layer asks :func:`kind_for_model` on every write.
"""

from __future__ import annotations

_EVENT_KINDS: dict[str, type] = {}
_KIND_BY_MODEL: dict[type, str] = {}


def register_event_kind(kind: str, model_cls: type) -> None:
    """Register a kind for CRUD events. ``ValueError`` if a different class already holds it; the same class again is fine."""
    existing = _EVENT_KINDS.get(kind)
    if existing is not None and existing is not model_cls:
        raise ValueError(
            f"event kind {kind!r} already registered with {existing!r}"
        )
    _EVENT_KINDS[kind] = model_cls
    _KIND_BY_MODEL[model_cls] = kind


def known_event_kinds() -> dict[str, type]:
    """Return a copy of the registered kinds."""
    return dict(_EVENT_KINDS)


def kind_for_model(model_cls: type) -> str | None:
    """Reverse lookup: the registered kind for ``model_cls``, or None."""
    return _KIND_BY_MODEL.get(model_cls)


def _reset_for_test() -> None:
    """Test-only helper: clear the registry between test cases."""
    _EVENT_KINDS.clear()
    _KIND_BY_MODEL.clear()


__all__ = [
    "register_event_kind",
    "known_event_kinds",
    "kind_for_model",
    "_reset_for_test",
]
