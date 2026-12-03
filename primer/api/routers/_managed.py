"""Shared CRUD guards: reject writes that set a managed-by field, and mutations on managed rows."""

from __future__ import annotations

from fastapi import HTTPException, Request


def reject_if_body_sets_field(field_name: str):
    """Return a pre-create hook that rejects bodies which set *field_name*."""

    async def _hook(entity, request: Request) -> None:
        if getattr(entity, field_name, None) is not None:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "managed_field_set",
                    "field": field_name,
                    "message": (
                        f"The {field_name} field is set by the system that "
                        f"manages this row and cannot be set at create."
                    ),
                },
            )

    return _hook


def reject_if_managed_factory(field_name: str, *, for_action: str = "mutate"):
    """Return a pre-update / pre-delete hook that rejects managed rows.

    Parameters
    ----------
    field_name
        The model attribute that, when non-null, marks the row as managed.
    for_action
        Human-readable label used in the error message (e.g. "update" or
        "delete").
    """

    async def _hook(entity, request: Request) -> None:
        managed_value = getattr(entity, field_name, None)
        if managed_value is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "managed_entity",
                    "field": field_name,
                    "value": managed_value,
                    "message": (
                        f"this entity is managed via {field_name}={managed_value!r}; "
                        f"{for_action} via the managing system instead."
                    ),
                },
            )

    return _hook


def on_pre_update_reject_if_managed_factory(field_name: str):
    """Return a pre-update hook (entity, existing, request) that rejects managed rows."""
    _check = reject_if_managed_factory(field_name, for_action="update")

    async def _hook(entity, existing, request: Request) -> None:
        await _check(existing, request)

    return _hook


__all__ = [
    "on_pre_update_reject_if_managed_factory",
    "reject_if_body_sets_field",
    "reject_if_managed_factory",
]
