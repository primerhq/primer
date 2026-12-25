"""Field-scoped writes to a :class:`User` row.

A whole-document write after an ``await`` (argon2) would undo what another request committed meanwhile, such as a
sign-out-everywhere. Each writer patches only its own fields, and a write that moves ``session_epoch`` is a
compare-and-set on the epoch read, retried, so two bumps never collapse into one.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from primer.int.storage import Storage
from primer.model.common import dump_for_storage
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.user import User
from primer.storage._patch import raw_generation
from primer.storage.cas import patch_if_checked

_EPOCH_ATTEMPTS = 8


def _stored(user: User, fields: Mapping[str, Any]) -> dict[str, Any]:
    """``fields`` in the JSON form the storage layer writes for them."""
    dumped = dump_for_storage(user.model_copy(update=dict(fields)))
    return {name: dumped[name] for name in fields}


async def stamp_login(storage: Storage[User], user: User, *, at: datetime) -> User | None:
    """Write only ``last_login_at``, if the verified password and the enabled flag still hold. Returns the row (sign the
    cookie with its epoch), else ``None``.
    """
    return await patch_if_checked(
        storage, user.id, _stored(user, {"last_login_at": at}),
        where={
            "password_hash": [raw_generation(user, "password_hash")],
            "disabled": [False],
        },
    )


async def write_user_fields(
    storage: Storage[User],
    user_id: str,
    fields: Mapping[str, Any] | Callable[[User], Mapping[str, Any]],
    *,
    bump_epoch: bool,
    check: Callable[[User], None] | None = None,
    conn: Any | None = None,
) -> User:
    """Write ``fields`` (plus ``session_epoch + 1`` with ``bump_epoch``) and nothing else, guarded on the epoch just
    read and retried on a lost race.

    ``check`` runs on every fresh read and may raise to abandon the write (the verified password changed); a field
    factory derives from that read. ``conn`` keeps it all in the caller's transaction.
    """
    for _ in range(_EPOCH_ATTEMPTS):
        current = await storage.get(user_id, conn=conn)
        if current is None:
            raise NotFoundError(f"User {user_id!r} does not exist")
        if check is not None:
            check(current)
        update = dict(fields(current) if callable(fields) else fields)
        if bump_epoch:
            update["session_epoch"] = current.session_epoch + 1
        if not update:
            return current
        written = await patch_if_checked(
            storage, user_id, _stored(current, update),
            where={"session_epoch": [raw_generation(current, "session_epoch")]},
            conn=conn,
        )
        if written is not None:
            return written
    raise ConflictError(f"User {user_id!r} kept changing; retry the request")


__all__ = ["stamp_login", "write_user_fields"]
