"""The one way to the pages. Every change locks the page's row first, so a version is always one whole draft. The page
itself holds each of its files once, however many versions name it: publishing takes no hold, and lets go only of what
nothing but a version it drops had.
"""

from __future__ import annotations

import contextlib
import itertools
import re
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from primer.access.person import Person
from primer.access.policy import require
from primer.access.workspaces import require_workspace
from primer.artifacts.access import require_page, visible_artifacts
from primer.model.access import Access, AccessLevel
from primer.model.except_ import BadRequestError, ConflictError, NotFoundError
from primer.model.page_artifact import (
    KEPT_VERSIONS,
    MAX_FILES,
    MAX_NEEDS,
    MAX_DESCRIPTION,
    MAX_TITLE,
    NOT_PUBLIC,
    PLAIN_TEXT,
    SLUG,
    ArtifactPermission,
    Need,
    PageArtifact,
    PageFile,
    PageVersion,
    PublicConfirmed,
    PublicRequest,
    Snapshot,
    Visibility,
    page_version_id,
)
from primer.model.storage import CursorPage, CursorPageResponse, OffsetPage, Op, OrderBy, Predicate
from primer.model.stored_file import StoredObject
from primer.model.workspace import Workspace
from primer.object_store.holds import hold, release
from primer.object_store.stored_files import safe_relative_path
from primer.storage.q import Q

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider

#: Every model the locking transactions of this module touch, in their order.
_MODELS = (PageArtifact, PageVersion, StoredObject, Workspace)


class SlugTaken(ConflictError):
    """Another page has that address."""


class Artifacts:
    """Read and change pages, as one person."""

    def __init__(self, sp: StorageProvider) -> None:
        self._sp = sp
        self._pages = sp.get_storage(PageArtifact)
        self._versions = sp.get_storage(PageVersion)

    async def create(
        self,
        person: Person,
        *,
        workspace_id: str,
        files: dict[str, PageFile],
        entry: str,
        title: str,
        slug: str | None = None,
        description: str = "",
        needs: Sequence[Need] = (),
    ) -> PageArtifact:
        """A new page in ``workspace_id`` the person may use fully, with ``files`` as its first draft."""
        await require_workspace(self._sp, person, workspace_id, AccessLevel.FULL)
        draft, title, description, now = _snapshot(person, files, entry, needs), _named(title), _described(description), datetime.now(UTC)
        if slug is not None:
            _check_slug(slug)
        base = slug or slug_from(title)
        page = PageArtifact(
            access=Access.owned_by(person.user_id) if person.user_id is not None else Access(), workspace_id=workspace_id, slug=base,
            title=title, description=description, draft=draft, created_at=now, updated_at=now,
        )
        if slug is not None:
            return await self._insert(person, page)
        # ponytail: tries one number after the other; a look at all of them at once when many pages share a title.
        for number in itertools.count(1):
            tail = f"-{number}" if number > 1 else ""
            free = page.model_copy(update={"slug": base[:63 - len(tail)].rstrip("-") + tail})
            if await self.by_slug(free.slug) is None:
                with contextlib.suppress(SlugTaken):
                    return await self._insert(person, free)
        raise AssertionError("unreachable")

    async def _insert(self, person: Person, page: PageArtifact) -> PageArtifact:
        """Write a new page and hold its files.

        The workspace is asked again with its row locked. Its deletion marks that row first and lets go of the pages after, so none
        is left behind.
        """
        async with self._sp.locking_transaction(models=_MODELS) as conn:
            try:
                await self._pages.create(page, conn=conn)
            except ConflictError:
                raise SlugTaken(f"The address {page.slug!r} is taken.") from None
            await self._hold(page.id, before=[], after=[page.draft], conn=conn)
            workspace = await self._sp.get_storage(Workspace).get_for_update(page.workspace_id, conn=conn)
            if workspace is None or workspace.phase == "terminating":
                raise NotFoundError(f"Workspace {page.workspace_id!r} does not exist")
            require(person, workspace.access, AccessLevel.FULL, what=f"Workspace {page.workspace_id!r}")
        return page

    async def update_draft(
        self,
        person: Person,
        page_id: str,
        *,
        files: dict[str, PageFile],
        entry: str,
        needs: Sequence[Need] | None = None,
    ) -> PageArtifact:
        """Replace the draft; the files only the old draft used are let go of. No ``needs``: those of the old one."""
        draft = _snapshot(person, files, entry, needs or ())
        async with self._sp.locking_transaction(models=_MODELS) as conn:
            page = await self._locked(person, page_id, AccessLevel.FULL, conn=conn)
            if needs is None and page.draft is not None:
                draft = draft.model_copy(update={"needs": page.draft.needs})
            published = [version.snapshot for version in await self._kept(page, conn=conn)]
            changed = await self._save(page, conn=conn, draft=draft)
            await self._hold(page.id, before=[*published, page.draft], after=[*published, draft], conn=conn)
        return changed

    async def change(
        self,
        person: Person,
        page_id: str,
        *,
        slug: str | None = None,
        title: str | None = None,
        description: str | None = None,
    ) -> PageArtifact:
        """The address, the title and the description of a page; nothing given changes nothing."""
        wanted = {
            "slug": slug,
            "title": None if title is None else _named(title),
            "description": None if description is None else _described(description),
        }
        async with self._sp.locking_transaction(models=_MODELS) as conn:
            page = await self._locked(person, page_id, AccessLevel.FULL, conn=conn)
            different = {name: value for name, value in wanted.items() if value is not None and value != getattr(page, name)}
            if "slug" in different:
                if page.last_version:
                    raise BadRequestError("The address cannot change once the page was published.")
                _check_slug(slug)
            if not different:
                return page
            try:
                return await self._save(page, conn=conn, **different)
            except ConflictError:
                raise SlugTaken(f"The address {slug!r} is taken.") from None

    async def publish(self, person: Person, page_id: str) -> PageVersion:
        """The draft becomes the next numbered version; the versions nobody keeps any more are let go of."""
        async with self._sp.locking_transaction(models=_MODELS) as conn:
            page = await self._locked(person, page_id, AccessLevel.FULL, conn=conn)
            if page.draft is None:
                raise BadRequestError("There is no draft to publish.")
            number = page.last_version + 1
            # The version people have open until now stays too: going back to it is the likeliest wish.
            kept = sorted({*[*page.kept, number][-KEPT_VERSIONS:], page.live or number})
            old = await self._kept(page, conn=conn) if set(page.kept) - set(kept) else []
            gone = [version for version in old if version.number not in kept]
            new = PageVersion(
                id=page_version_id(page.id, number), page_id=page.id, number=number, snapshot=page.draft, published_by=person.user_id,
                published_at=datetime.now(UTC),
            )
            await self._save(page, conn=conn, live=number, last_version=number, kept=kept)
            for version in sorted([*gone, new], key=lambda version: version.id):
                await (self._versions.create(new, conn=conn) if version is new else self._versions.delete(version.id, conn=conn))
            await self._hold(
                page.id, before=[page.draft, *(version.snapshot for version in old)],
                after=[page.draft, *(version.snapshot for version in old if version.number in kept)], conn=conn,
            )
        return new

    async def activate(self, person: Person, page_id: str, number: int) -> PageArtifact:
        """The version ``number`` becomes what people see; it must still be kept."""
        async with self._sp.locking_transaction(models=_MODELS) as conn:
            page = await self._locked(person, page_id, AccessLevel.FULL, conn=conn)
            if number not in page.kept:
                raise NotFoundError(f"There is no version {number}.")
            return await self._save(page, conn=conn, live=number)

    async def unpublish(self, person: Person, page_id: str) -> PageArtifact:
        """Nothing is published any more; the versions stay."""
        async with self._sp.locking_transaction(models=_MODELS) as conn:
            page = await self._locked(person, page_id, AccessLevel.FULL, conn=conn)
            return await self._save(page, conn=conn, live=None)

    async def show_to(self, person: Person, page_id: str, visibility: Visibility, *, session_id: str | None = None) -> PageArtifact:
        """Say who may open the page. ``public`` only asks for it: an owner has to say yes with :meth:`answer_public`, and until then
        the page stays as it is.
        """
        async with self._sp.locking_transaction(models=_MODELS) as conn:
            page = await self._locked(person, page_id, AccessLevel.OWNER, conn=conn)
            if visibility == "public":
                if page.anonymous:
                    return page
                asks = PublicRequest(by=person.user_id, at=datetime.now(UTC), session_id=session_id)
                return await self._save(page, conn=conn, public_request=asks)
            return await self._save(page, conn=conn, access=_opened(page.access, visibility == "authenticated"), **NOT_PUBLIC)

    async def answer_public(self, person: Person, page_id: str, yes: bool) -> PageArtifact:
        """An owner's answer to what :meth:`show_to` asked. The caller makes sure that it is the owner in person."""
        async with self._sp.locking_transaction(models=_MODELS) as conn:
            page = await self._locked(person, page_id, AccessLevel.OWNER, conn=conn)
            if page.public_request is None:
                raise ConflictError("Nobody is asking to make this page public any more.")
            if not yes:
                return await self._save(page, conn=conn, public_request=None)
            confirmed = PublicConfirmed(by=person.user_id, at=datetime.now(UTC))
            return await self._save(
                page, conn=conn, access=_opened(page.access, True), anonymous=True, public_request=None, public_confirmed=confirmed,
            )

    async def delete(self, person: Person, page_id: str) -> None:
        """The page and all of its versions go; every file only they used is let go of."""
        async with self._sp.locking_transaction(models=_MODELS) as conn:
            page = await self._locked(person, page_id, AccessLevel.OWNER, conn=conn)
            versions = await self._kept(page, conn=conn)
            await self._pages.delete(page.id, conn=conn)
            for version in sorted(versions, key=lambda version: version.id):
                await self._versions.delete(version.id, conn=conn)
            await self._hold(page.id, before=[page.draft, *(version.snapshot for version in versions)], after=[], conn=conn)
        # Nothing can use them any more. Not in the transaction: they are rows of a table it does not lock.
        permissions = self._sp.get_storage(ArtifactPermission)
        for permission_id, _ in await permissions.find_ids(Q(ArtifactPermission).where("artifact_id", page_id).build()):
            with contextlib.suppress(NotFoundError):
                await permissions.delete(permission_id)

    async def get(self, person: Person, page_id: str) -> PageArtifact:
        """The page, for anyone who may open it."""
        return await require_page(self._sp, person, await self._pages.get(page_id), AccessLevel.READ)

    async def by_slug(self, slug: str, *, anonymous: bool = False) -> PageArtifact | None:
        """The page with that address. It asks nobody whether they may see it. With ``anonymous`` only one that opens without a sign-in: for
        a visitor any other must look like none, down to the time it takes.
        """
        if not SLUG.fullmatch(slug):
            return None
        wanted = Q(PageArtifact).where("slug", slug)
        if anonymous:
            wanted = wanted.where("anonymous", True)
        found = await self._pages.find(wanted.build(), OffsetPage(offset=0, length=1, want_total=False))
        return found.items[0] if found.items else None

    async def list(
        self, person: Person, *, workspace_id: str | None = None, asked_in: str | None = None, cursor: str | None = None, limit: int = 50,
    ) -> CursorPageResponse[PageArtifact]:
        """The pages that are a person's, shared with them, or in a workspace they may read, newest first. With ``workspace_id`` only
        those made there, with ``asked_in`` only those that this session asked to make public and that still wait for the answer.
        """
        predicate = await visible_artifacts(self._sp, person)
        for field, wanted in (("workspace_id", workspace_id), ("public_request.session_id", asked_in)):
            if wanted is not None:
                only = Q(PageArtifact).where(field, wanted).build()
                predicate = only if predicate is None else Predicate(left=predicate, op=Op.AND, right=only)
        return await self._pages.find(
            predicate, CursorPage(cursor=cursor, length=limit), order_by=[OrderBy(field="created_at", direction="desc")],
        )

    async def versions(self, person: Person, page_id: str) -> list[PageVersion]:
        """The versions that are kept, newest first, for who may change the page: an old one can hold what was taken out on purpose."""
        page = await require_page(self._sp, person, await self._pages.get(page_id), AccessLevel.FULL)
        return (await self._kept(page))[::-1]

    async def snapshot(self, page: PageArtifact, number: int | None) -> Snapshot:
        """A version's files, or the draft's for ``None``. It asks nobody: the caller has."""
        if number is None:
            if page.draft is None:
                raise NotFoundError("There is no draft.")
            return page.draft
        version = await self._versions.get(page_version_id(page.id, number))
        if version is None:
            raise NotFoundError(f"There is no version {number}.")
        return version.snapshot

    async def _locked(self, person: Person, page_id: str, need: AccessLevel, *, conn: Any) -> PageArtifact:
        """The page with its row locked, for somebody who may do ``need``."""
        return await require_page(self._sp, person, await self._pages.get_for_update(page_id, conn=conn), need, conn=conn)

    async def _save(self, page: PageArtifact, *, conn: Any, **changed: Any) -> PageArtifact:
        return await self._pages.update(page.model_copy(update={**changed, "updated_at": datetime.now(UTC)}), conn=conn)

    async def _kept(self, page: PageArtifact, *, conn: Any | None = None) -> list[PageVersion]:
        """The versions of the page, oldest first."""
        rows = [await self._versions.get(page_version_id(page.id, number), conn=conn) for number in page.kept]
        return [row for row in rows if row is not None]     # one can go while they are read without a lock

    async def _hold(self, page_id: str, *, before: list[Snapshot | None], after: list[Snapshot | None], conn: Any) -> None:
        """Hold what only the snapshots of ``after`` name, and let go of what only those of ``before`` do."""
        had = {file.object_id for snap in before if snap is not None for file in snap.files.values()}
        wanted = {file.object_id for snap in after if snap is not None for file in snap.files.values()}
        now = datetime.now(UTC)
        holder = f"page:{page_id}"
        for object_id in sorted(had ^ wanted):
            if object_id in had:
                await release(self._sp, object_id, holder, conn=conn, now=now)
            elif not await hold(self._sp, object_id, holder, conn=conn):
                raise ConflictError("A file of the page changed meanwhile, try again.")


def _opened(access: Access, public: bool) -> Access:
    """The sharing with everybody signed in let in, or not. A new one, because who is in it is worked out when it is made."""
    return Access.model_validate({**access.model_dump(), "public": public, "rev": access.rev + 1})


def slug_from(title: str) -> str:
    """An address from a title, or ``"page"`` when nothing is left of it."""
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", ascii_title).strip("-")[:63].rstrip("-") or "page"


def _check_slug(slug: str) -> None:
    if not SLUG.fullmatch(slug):
        raise BadRequestError(f"{slug!r} is not an address: use a to z, 0 to 9 and -, at most 63 characters, not starting with -")


def _named(title: str) -> str:
    stripped = title.strip()
    if not stripped:
        raise BadRequestError("A page needs a title.")
    if len(stripped) > MAX_TITLE or not re.fullmatch(PLAIN_TEXT, stripped):
        raise BadRequestError(f"A title is one line of at most {MAX_TITLE} characters, without characters that change how others are shown.")
    return stripped


def _described(line: str) -> str:
    """The short line about a page. Other people read it, in their lists and their agents' too."""
    stripped = line.strip()
    if stripped and (len(stripped) > MAX_DESCRIPTION or not re.fullmatch(PLAIN_TEXT, stripped)):
        raise BadRequestError(
            f"A description is one line of at most {MAX_DESCRIPTION} characters, without characters that change how others are shown."
        )
    return stripped


def _snapshot(person: Person, files: dict[str, PageFile], entry: str, needs: Sequence[Need]) -> Snapshot:
    """The draft of the given files, or the reason it cannot be made."""
    if len(files) > MAX_FILES:
        raise BadRequestError(f"A page holds at most {MAX_FILES} files; this one has {len(files)}.")
    if len(needs) > MAX_NEEDS:
        raise BadRequestError(f"A page asks for at most {MAX_NEEDS} things, so that its viewer can read them; this one asks for {len(needs)}.")
    for path in files:
        if not safe_relative_path(path):
            raise BadRequestError(f"{path!r} is not a plain relative path.")
    if entry not in files:
        raise BadRequestError(f"The page has no file {entry!r} to open with.")
    if not entry.lower().endswith((".html", ".htm")):
        raise BadRequestError(f"{entry!r} is not an HTML file, so it cannot be opened as a page.")
    return Snapshot(entry=entry, files=dict(files), needs=list(needs), taken_by=person.user_id, taken_at=datetime.now(UTC))


async def leave_workspace(sp: StorageProvider, workspace_id: str) -> None:
    """Cut every page loose from a workspace that is being deleted, or a new workspace with its id would inherit them."""
    pages = sp.get_storage(PageArtifact)
    for page_id, _ in await pages.find_ids(Q(PageArtifact).where("workspace_id", workspace_id).build()):
        with contextlib.suppress(NotFoundError):    # deleted meanwhile
            await pages.patch_if(page_id, {"workspace_id": None}, where={"workspace_id": [workspace_id]})


__all__ = ["Artifacts", "SlugTaken", "leave_workspace", "slug_from"]
