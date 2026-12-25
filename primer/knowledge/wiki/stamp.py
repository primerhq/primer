"""The wiki version stamp: which build may replace the stored wiki. A higher app version writes, a lower one never does;
at the same app version a build writes unless its hash is the stored one or one the stamp replaced (``superseded``, the
last 20).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Literal

from primer.model.except_ import ConflictError, NotFoundError
from primer.model.wiki import WIKI_STAMP_ID, WikiStamp

SUPERSEDED_KEEP = 20

Decision = Literal["write", "same", "older", "superseded"]

_CLAIM_ATTEMPTS = 3
"""Reads a claim makes before giving up: one more only when a peer's create or a delete moved the row."""

_LEADING_DIGITS = re.compile(r"\d+")


def version_key(app_version: str) -> tuple[int, ...]:
    """The release part of a version (before ``+``) as integers: each ``.`` segment's leading digits, ``0`` when none.
    """
    return tuple(
        int(match.group()) if (match := _LEADING_DIGITS.match(segment)) else 0
        for segment in app_version.split("+", 1)[0].split(".")
    )


def _compare(left: tuple[int, ...], right: tuple[int, ...]) -> int:
    """-1, 0 or 1; the shorter key is padded with zeros, so ``0.6`` and ``0.6.0`` are the same version."""
    width = max(len(left), len(right))
    left += (0,) * (width - len(left))
    right += (0,) * (width - len(right))
    return (left > right) - (left < right)


def decide(stored: WikiStamp | None, *, app_version: str, content_hash: str, source_hash: str | None = None) -> Decision:
    """May a build with this app version and content hash write the wiki over the stored stamp? A hash the stamp
    replaced (``superseded``) is refused, EXCEPT when the stored stamp carries this build's own app version string and
    source hash.
    """
    if stored is None:
        return "write"
    order = _compare(version_key(app_version), version_key(stored.app_version))
    if order > 0:
        return "write"
    if order < 0:
        return "older"
    if content_hash == stored.content_hash:
        return "same"
    if content_hash in stored.superseded:
        same_build = source_hash is not None and stored.source_hash == source_hash and stored.app_version == app_version
        return "write" if same_build else "superseded"
    return "write"


async def read_stamp(storage_provider) -> WikiStamp | None:
    """The stored stamp, or ``None`` when no build has claimed the wiki yet."""
    return await storage_provider.get_storage(WikiStamp).get(WIKI_STAMP_ID)


def _replaced_by(stored: WikiStamp, content_hash: str) -> list[str]:
    """The ``superseded`` list after ``content_hash`` replaces ``stored``: the old hash first, never the new one."""
    replaced = [] if stored.content_hash == content_hash else [stored.content_hash]
    older = [h for h in stored.superseded if h not in (stored.content_hash, content_hash)]
    return [*replaced, *older][:SUPERSEDED_KEEP]


async def claim(storage_provider, *, app_version: str, content_hash: str, source_hash: str | None = None) -> bool:
    """Make this build the stored one. True when it did; False when it may not or lost the race. One ``patch_if`` of the
    four fields, guarded on the hash AND the app version that were read.
    """
    stamps = storage_provider.get_storage(WikiStamp)
    for _ in range(_CLAIM_ATTEMPTS):
        stored = await stamps.get(WIKI_STAMP_ID)
        if decide(stored, app_version=app_version, content_hash=content_hash, source_hash=source_hash) != "write":
            return False
        superseded = [] if stored is None else _replaced_by(stored, content_hash)
        new = WikiStamp(
            id=WIKI_STAMP_ID,
            app_version=app_version,
            content_hash=content_hash,
            superseded=superseded,
            source_hash=source_hash,
            written_at=datetime.now(UTC),
        )
        if stored is None:
            try:
                await stamps.create(new)
            except ConflictError:
                continue
            return True
        patch = new.model_dump(mode="json", include={"app_version", "content_hash", "superseded", "source_hash", "written_at"})
        try:
            written = await stamps.patch_if(
                WIKI_STAMP_ID, patch,
                where={"content_hash": [stored.content_hash], "app_version": [stored.app_version]},
            )
        except NotFoundError:
            continue
        return written is not None
    return False


async def still_mine(storage_provider, content_hash: str) -> bool:
    """Is the stored stamp this build's? False once a newer claim replaced it (or when there is none)."""
    stored = await read_stamp(storage_provider)
    return stored is not None and stored.content_hash == content_hash


__all__ = [
    "SUPERSEDED_KEEP",
    "Decision",
    "claim",
    "decide",
    "read_stamp",
    "still_mine",
    "version_key",
]
