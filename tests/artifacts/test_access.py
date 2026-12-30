"""Who may open, change and delete a page."""

from __future__ import annotations

import pytest

from primer.access.person import Person
from primer.artifacts.access import MISSING, artifact_level
from primer.artifacts.service import leave_workspace
from primer.model.access import Access, AccessLevel
from primer.model.except_ import AccessDeniedError, NotFoundError
from primer.model.page_artifact import PageArtifact
from primer.model.storage import CursorPage
from primer.model.workspace import Workspace
from tests.artifacts.conftest import ANN, BOB, CAT, EVE, add_workspace, held, make, page_files

# The name to a call on the pages service, ready to make with its fixed arguments.
_CALLS = {
    "get": lambda pages, person, page_id, files: pages.get(person, page_id),
    "versions": lambda pages, person, page_id, files: pages.versions(person, page_id),
    "update_draft": lambda pages, person, page_id, files: pages.update_draft(person, page_id, files=files, entry="index.html"),
    "change": lambda pages, person, page_id, files: pages.change(person, page_id, title="New"),
    "publish": lambda pages, person, page_id, files: pages.publish(person, page_id),
    "activate": lambda pages, person, page_id, files: pages.activate(person, page_id, 1),
    "unpublish": lambda pages, person, page_id, files: pages.unpublish(person, page_id),
    "delete": lambda pages, person, page_id, files: pages.delete(person, page_id),
}


async def _set(sp, page: PageArtifact, **changed) -> PageArtifact:
    return await sp.get_storage(PageArtifact).update(page.model_copy(update=changed))


@pytest.mark.parametrize("name", _CALLS)
async def test_a_stranger_gets_the_answer_for_no_such_page(pages, sp, name) -> None:
    page = await make(pages, sp)
    await pages.publish(ANN, page.id)
    before = await pages.get(ANN, page.id)
    files = await page_files(sp, index="o-1")

    for person, page_id in ((EVE, page.id), (ANN, "page-none")):
        with pytest.raises(NotFoundError) as refused:
            await _CALLS[name](pages, person, page_id, files)
        assert str(refused.value) == MISSING

    assert await pages.get(ANN, page.id) == before


async def test_who_may_read_the_workspace_may_open_and_not_change(pages, sp) -> None:
    """Bob reads the workspace, so he opens the page; nothing else of the calls goes through."""
    page = await make(pages, sp)
    files = await page_files(sp, index="o-1")
    assert await pages.get(BOB, page.id) == await pages.get(ANN, page.id)
    for name, call in _CALLS.items():
        if name == "get":
            continue
        with pytest.raises(AccessDeniedError):
            await call(pages, BOB, page.id, files)


async def test_who_may_change_the_workspace_may_publish_and_not_delete(pages, sp) -> None:
    """Cat changes the workspace, so every call but delete works; only Ann owns the page."""
    page = await make(pages, sp)
    files = await page_files(sp, index="o-1")
    for name, call in _CALLS.items():
        if name == "delete":
            continue
        await call(pages, CAT, page.id, files)
    with pytest.raises(AccessDeniedError):
        await pages.delete(CAT, page.id)
    await pages.delete(ANN, page.id)


async def test_owning_the_workspace_is_not_owning_its_pages(pages, sp) -> None:
    page = await make(pages, sp, person=CAT)

    await pages.publish(ANN, page.id)
    with pytest.raises(AccessDeniedError):
        await pages.delete(ANN, page.id)


async def test_only_who_may_change_the_workspace_makes_pages_in_it(pages, sp) -> None:
    """A stranger cannot even learn the workspace exists; the page belongs to whoever made it."""
    files = await page_files(sp, index="o-1")
    with pytest.raises(AccessDeniedError):
        await pages.create(BOB, workspace_id="ws-1", files=files, entry="index.html", title="Sales")
    with pytest.raises(NotFoundError):
        await pages.create(EVE, workspace_id="ws-1", files=files, entry="index.html", title="Sales")
    page = await pages.create(CAT, workspace_id="ws-1", files=files, entry="index.html", title="Sales")
    assert page.access.owners == ["cat"]


async def test_a_person_picked_for_the_page_needs_no_workspace(pages, sp) -> None:
    """The page's own sharing works on its own; deleting stays with the owners."""
    page = await make(pages, sp)
    await _set(sp, page, access=Access(owners=["ann"], grants={"eve": "full"}))
    files = await page_files(sp, index="o-1")
    await pages.publish(EVE, page.id)
    assert await artifact_level(sp, EVE, await pages.get(EVE, page.id)) == AccessLevel.FULL
    with pytest.raises(AccessDeniedError):
        await pages.delete(EVE, page.id)


async def test_a_page_for_everybody_opens_without_a_sign_in_once_it_is_published(pages, sp) -> None:
    page = await _set(sp, await make(pages, sp), anonymous=True)
    plain = await make(pages, sp, title="Plain")
    others = (None, EVE, Person("ros", "restricted"))

    async def levels(page_id: str) -> list[AccessLevel | None]:
        row = await sp.get_storage(PageArtifact).get(page_id)
        return [await artifact_level(sp, person, row) for person in others]

    assert await levels(page.id) == [None] * 3
    await pages.publish(ANN, page.id)
    await pages.publish(ANN, plain.id)
    assert await levels(page.id) == [AccessLevel.READ] * 3
    assert await levels(plain.id) == [None] * 3
    assert await artifact_level(sp, ANN, await pages.get(ANN, page.id)) == AccessLevel.OWNER
    await pages.unpublish(ANN, page.id)
    assert await levels(page.id) == [None] * 3


async def test_visibility_says_who_can_open_it(pages, sp) -> None:
    page = await make(pages, sp)
    assert page.visibility == "restricted"
    page = await _set(sp, page, access=Access(owners=["ann"], public=True))
    assert page.visibility == "authenticated"
    assert (await _set(sp, page, anonymous=True)).visibility == "public"


async def test_the_list_shows_what_a_person_may_open(pages, sp) -> None:
    await add_workspace(sp, "ws-2", Access(owners=["ann"]))
    first = await make(pages, sp)
    shared = await make(pages, sp, workspace_id="ws-2", title="Shared")
    await _set(sp, shared, access=Access(owners=["ann"], grants={"eve": "read"}))
    own = await make(pages, sp, workspace_id="ws-2", title="Own")

    async def listed(person: Person, **more) -> list[str]:
        return [page.id for page in (await pages.list(person, **more)).items]

    assert await listed(ANN) == [own.id, shared.id, first.id]
    assert await listed(Person(None, "system")) == [own.id, shared.id, first.id]
    assert await listed(BOB) == [first.id]
    assert await listed(EVE) == [shared.id]
    assert await listed(Person("ros", "restricted")) == []
    assert await listed(ANN, workspace_id="ws-1") == [first.id]

    seen, cursor = [], None
    while not seen or cursor is not None:
        part = await pages.list(ANN, cursor=cursor, limit=1)
        seen += [page.id for page in part.items]
        cursor = part.next_cursor
    assert seen == [own.id, shared.id, first.id]


async def test_a_deleted_workspace_leaves_its_pages_to_their_owner(pages, sp) -> None:
    await add_workspace(sp, "ws-2", Access(owners=["ann"]))
    page = await make(pages, sp)
    other = await make(pages, sp, workspace_id="ws-2", title="Other")
    await pages.publish(ANN, page.id)

    await leave_workspace(sp, "ws-1")
    await sp.get_storage(Workspace).delete("ws-1")
    await add_workspace(sp, "ws-1", Access(owners=["eve"]))

    left = await pages.get(ANN, page.id)
    assert (left.workspace_id, left.live) == (None, 1)
    for person in (BOB, CAT, EVE):
        with pytest.raises(NotFoundError):
            await pages.get(person, page.id)
    assert (await pages.get(ANN, other.id)).workspace_id == "ws-2"


async def test_a_page_deleted_while_its_workspace_goes_away_stops_nothing(pages, sp, monkeypatch) -> None:
    gone, left = await make(pages, sp), await make(pages, sp, title="Other")
    storage = type(sp.get_storage(PageArtifact))
    find_ids = storage.find_ids

    async def then_deleted(self, predicate):
        monkeypatch.setattr(storage, "find_ids", find_ids)     # once: deleting a page looks rows up too
        found = await find_ids(self, predicate)
        await pages.delete(ANN, gone.id)
        return found

    monkeypatch.setattr(storage, "find_ids", then_deleted)

    await leave_workspace(sp, "ws-1")

    assert (await pages.get(ANN, left.id)).workspace_id is None


async def test_a_workspace_that_is_going_away_gets_no_new_page(pages, sp) -> None:
    """A terminating workspace takes no new page, and leaves none behind."""
    row = await sp.get_storage(Workspace).get("ws-1")
    await sp.get_storage(Workspace).update(row.model_copy(update={"phase": "terminating"}))
    files = await page_files(sp, index="o-1")
    with pytest.raises(NotFoundError):
        await pages.create(ANN, workspace_id="ws-1", files=files, entry="index.html", title="Sales")
    assert (await sp.get_storage(PageArtifact).find(None, CursorPage(length=50))).items == []
    assert await held(sp) == {}