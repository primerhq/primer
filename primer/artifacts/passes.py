"""The pass a page's calls carry: who is looking, at which page, and which permission they gave.

The shell gets it with the viewer's session and the page never sees it. It is good for ten minutes, and what it names is read again on every
request, so taking the permission back works at once.
"""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from itsdangerous import BadData

from primer.access.person import Person
from primer.artifacts.access import may_see
from primer.artifacts.needs import more_than
from primer.common.signing import timed_serializer
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.page_artifact import ArtifactPermission, Need, PageArtifact, PageVersion, page_version_id
from primer.model.principal import Principal
from primer.model.user import User

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider

PASS_PREFIX = "primer_pass_"
PASS_TTL_S = 600
#: The viewer of a permission given while sign-in is switched off.
NO_SIGN_IN = "system"
_SALT = "primer-artifact-pass"
_MAX_TOKEN_CHARS = 2048


@dataclass(frozen=True)
class Pass:
    """What a pass says. No viewer: sign-in was switched off when it was made."""

    page_id: str
    version: int | None
    viewer: str | None
    given_at: str
    #: The viewer's session epoch, so signing out everywhere ends the pass too.
    epoch: int = 0


@dataclass(frozen=True)
class Holder:
    """Who a good pass stands for, and what they allowed. No user row: sign-in is switched off."""

    person: Person
    user: User | None
    claim: Pass
    items: list[Need]
    #: What the version on the screen asks for. The viewer may have allowed an older one more, and that is not this one's.
    needs: list[Need]

    @property
    def page_id(self) -> str:
        """The page that calls."""
        return self.claim.page_id

    def principal(self) -> Principal:
        """The viewer, as the actor of what the page does."""
        return Principal(
            type="user" if self.user is not None else "system",
            id=self.user.id if self.user is not None else NO_SIGN_IN,
            display=self.user.username if self.user is not None else NO_SIGN_IN,
            role=self.user.role if self.user is not None else None,
            source="internal",
            user_id=self.person.user_id,
            artifact_id=self.page_id,
        )


def mint_pass(secret: str, claim: Pass) -> str:
    """The token a page's calls carry for the permission ``claim`` names."""
    payload = {"p": claim.page_id, "n": claim.version, "u": claim.viewer, "g": claim.given_at, "e": claim.epoch}
    return PASS_PREFIX + timed_serializer(secret, _SALT).dumps(payload)


def read_pass(secret: str, token: str) -> Pass | None:
    """What a pass this install signed less than ten minutes ago says, else ``None``."""
    if not token.startswith(PASS_PREFIX) or len(token) > _MAX_TOKEN_CHARS:
        return None
    try:
        payload = timed_serializer(secret, _SALT).loads(token[len(PASS_PREFIX):], max_age=PASS_TTL_S)
    except (BadData, ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or set(payload) != {"p", "n", "u", "g", "e"}:     # from an older release
        return None
    return Pass(page_id=payload["p"], version=payload["n"], viewer=payload["u"], given_at=payload["g"], epoch=payload["e"])


def permission_id(page_id: str, viewer: str | None) -> str:
    """The id of the one permission of one person on one page: stable, so a second allowing writes over the first."""
    return "perm-" + hashlib.sha256(f"{page_id}\n{viewer or NO_SIGN_IN}".encode()).hexdigest()[:32]


async def permission_of(sp: StorageProvider, page_id: str, viewer: str | None) -> ArtifactPermission | None:
    """The permission of that person on that page, or ``None``: it was taken back or never given."""
    return await sp.get_storage(ArtifactPermission).get(permission_id(page_id, viewer))


async def allow(sp: StorageProvider, page_id: str, needs: Sequence[Need], viewer: str | None) -> ArtifactPermission:
    """The person allows the page ``needs``, on top of what they allowed it before."""
    permissions = sp.get_storage(ArtifactPermission)
    row = await permission_of(sp, page_id, viewer)
    before = row.items if row is not None else []
    new = more_than(needs, before)
    if row is not None and not new:
        return row      # as it is, so the passes of other open tabs stay good
    written = ArtifactPermission(
        id=permission_id(page_id, viewer),
        artifact_id=page_id,
        viewer=viewer or NO_SIGN_IN,
        items=[*before, *new],
        given_at=datetime.now(UTC),
    )
    if row is not None:
        return await permissions.update(written)
    try:
        return await permissions.create(written)
    except ConflictError:    # another tab was first
        return await permissions.update(written)


async def take_back(sp: StorageProvider, page_id: str, viewer: str | None) -> None:
    """The person allows nothing on the page any more; their passes stop being good at once."""
    with contextlib.suppress(NotFoundError):
        await sp.get_storage(ArtifactPermission).delete(permission_id(page_id, viewer))


_needs_of_versions: dict[str, list[Need]] = {}


async def _needs(sp: StorageProvider, page: PageArtifact, number: int | None) -> list[Need] | None:
    """What that version asks for, or ``None`` when it is gone. A version never changes, and its row, which names every file, would be
    read on each call of a page: so what it asks for is remembered.
    """
    if number is None:
        return page.draft.needs if page.draft is not None else None
    version_id = page_version_id(page.id, number)
    if version_id not in _needs_of_versions:
        version = await sp.get_storage(PageVersion).get(version_id)
        if version is None:
            return None
        if len(_needs_of_versions) >= 1000:     # ponytail: emptied when full, drop the oldest one if that many are ever open at once
            _needs_of_versions.clear()
        _needs_of_versions[version_id] = version.snapshot.needs
    return _needs_of_versions[version_id]


async def holder_of(sp: StorageProvider, claim: Pass, *, auth_enabled: bool) -> Holder | None:
    """Who the pass stands for right now, or ``None``: the permission was taken back or changed, the viewer is gone or lost access, or
    the page is not published any more.
    """
    if (claim.viewer is not None) != auth_enabled:      # made before sign-in was switched on or off
        return None
    row = await permission_of(sp, claim.page_id, claim.viewer)
    if row is None or row.given_at.isoformat() != claim.given_at:
        return None
    if claim.viewer is not None:
        user = await sp.get_storage(User).get(claim.viewer)
        if user is None or user.disabled or user.session_epoch != claim.epoch:
            return None
        person = Person(user.id, user.role, claim.page_id)
    else:
        user, person = None, Person(None, "system", claim.page_id)
    page = await sp.get_storage(PageArtifact).get(claim.page_id)
    if page is None or not await may_see(sp, person, page, claim.version):
        return None
    needs = await _needs(sp, page, claim.version)
    return Holder(person=person, user=user, claim=claim, items=row.items, needs=needs) if needs is not None else None


__all__ = [
    "NO_SIGN_IN",
    "PASS_PREFIX",
    "PASS_TTL_S",
    "Holder",
    "Pass",
    "allow",
    "holder_of",
    "mint_pass",
    "permission_id",
    "permission_of",
    "read_pass",
    "take_back",
]
