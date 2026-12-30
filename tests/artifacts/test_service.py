"""Pages: their address, their draft, their versions, and which files they keep."""

from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from primer.artifacts.service import SlugTaken
from primer.model.except_ import BadRequestError, ConflictError, NotFoundError
from primer.model.page_artifact import (
    NeedAgent,
    NeedApi,
    NeedCollection,
    NeedGraph,
    NeedTool,
    PageArtifact,
    PageFile,
    PageVersion,
)
from primer.model.storage import OffsetPage
from primer.model.stored_file import StoredObject
from tests.artifacts.conftest import ANN, held, make, page_files


async def test_an_address_is_used_once(pages, sp) -> None:
    page = await make(pages, sp, slug="sales")
    with pytest.raises(SlugTaken):
        await make(pages, sp, slug="sales")
    assert (await pages.list(ANN)).items == [page]
    assert set(await held(sp)) == {"o-1"}


async def test_without_an_address_one_is_made_from_the_title(pages, sp) -> None:
    first = await make(pages, sp, title="Sales Report, May!")
    second = await make(pages, sp, title="Sales Report, May!")
    third = await make(pages, sp, title="Sales Report, May!")
    assert [first.slug, second.slug, third.slug] == ["sales-report-may", "sales-report-may-2", "sales-report-may-3"]

    japanese = await make(pages, sp, title="日本")
    assert japanese.slug == "page"

    long = await make(pages, sp, title="a" * 100)
    assert long.slug == "a" * 63
    again = await make(pages, sp, title="a" * 100)
    assert len(again.slug) <= 63 and again.slug.endswith("-2")


@pytest.mark.parametrize("slug", ["", "-a", "A", "a b", "a/b", "_content", "a" * 64])
async def test_an_address_that_would_not_work_is_refused(pages, sp, slug) -> None:
    with pytest.raises(BadRequestError):
        await make(pages, sp, slug=slug)
    assert (await pages.list(ANN)).items == []
    assert await held(sp) == {}


async def test_two_pages_made_at_once_from_one_title_get_two_addresses(pages, sp) -> None:
    files = await page_files(sp, index="o-1")
    created = await asyncio.gather(*[make(pages, sp, title="Sales", files=files) for _ in range(5)])
    assert len({page.slug for page in created}) == 5


async def test_the_address_stays_once_the_page_was_published(pages, sp) -> None:
    page = await make(pages, sp)
    await pages.change(ANN, page.id, slug="other")
    assert (await pages.by_slug("other")).id == page.id
    assert await pages.by_slug(page.slug) is None

    await pages.publish(ANN, page.id)
    await pages.unpublish(ANN, page.id)
    with pytest.raises(BadRequestError):
        await pages.change(ANN, page.id, slug="third")

    renamed = await pages.change(ANN, page.id, slug="other", title="New")
    assert renamed.title == "New"


async def test_a_change_to_an_address_that_is_taken_is_refused(pages, sp) -> None:
    first = await make(pages, sp)
    second = await make(pages, sp, slug="taken")
    with pytest.raises(SlugTaken):
        await pages.change(ANN, first.id, slug="taken")
    assert (await pages.by_slug("taken")).id == second.id


async def test_a_new_draft_lets_go_of_what_only_the_old_one_used(pages, sp) -> None:
    page = await make(pages, sp, files=await page_files(sp, index="o-1", app="o-2"))
    await pages.publish(ANN, page.id)
    await pages.update_draft(ANN, page.id, files=await page_files(sp, index="o-3", app="o-2"), entry="index.html")

    kept = await held(sp)
    assert set(kept) == {"o-1", "o-2", "o-3"}
    assert all(kept[object_id] == [f"page:{page.id}"] for object_id in kept)

    await pages.update_draft(ANN, page.id, files=await page_files(sp, index="o-4"), entry="index.html")
    assert set(await held(sp)) == {"o-1", "o-2", "o-4"}
    assert (await sp.get_storage(StoredObject).get("o-3")).idle_since is not None


async def test_a_file_that_is_being_removed_fails_the_whole_change(pages, sp) -> None:
    page = await make(pages, sp)
    await page_files(sp, index="o-9", app="o-2")
    row = await sp.get_storage(StoredObject).get("o-9")
    await sp.get_storage(StoredObject).update(row.model_copy(update={"removing": True}))

    files = {"index.html": PageFile(object_id="o-9", size=1, mime_type="text/html", sha256="0"),
             "app.js": PageFile(object_id="o-2", size=1, mime_type="text/html", sha256="0")}
    before_draft = page.draft
    before_held = await held(sp)
    with pytest.raises(ConflictError, match="changed meanwhile"):
        await pages.update_draft(ANN, page.id, files=files, entry="index.html")
    after = await pages.get(ANN, page.id)
    assert after.draft == before_draft
    assert await held(sp) == before_held

    with pytest.raises(ConflictError, match="changed meanwhile"):
        await pages.create(ANN, workspace_id="ws-1", files=files, entry="index.html", title="New")
    assert (await pages.list(ANN)).items == [page]


async def test_publishing_needs_a_draft_and_keeps_it(pages, sp) -> None:
    page = await make(pages, sp)
    await sp.get_storage(PageArtifact).update(page.model_copy(update={"draft": None}))
    with pytest.raises(BadRequestError, match="There is no draft to publish."):
        await pages.publish(ANN, page.id)

    await sp.get_storage(PageArtifact).update(page)
    before_held = await held(sp)
    await pages.publish(ANN, page.id)
    published = await pages.get(ANN, page.id)
    assert published.live == 1
    assert published.last_version == 1
    assert published.draft == page.draft
    assert await held(sp) == before_held


async def test_ten_publishes_at_once_give_ten_versions(pages, sp) -> None:
    page = await make(pages, sp)
    versions = await asyncio.gather(*[pages.publish(ANN, page.id) for _ in range(10)])
    assert sorted(version.number for version in versions) == list(range(1, 11))
    published = await pages.get(ANN, page.id)
    assert published.live == 10
    assert published.last_version == 10
    assert [version.number for version in await pages.versions(ANN, page.id)] == list(range(10, 0, -1))


async def test_only_the_newest_versions_are_kept_and_the_one_people_had_open(pages, sp) -> None:
    page = await make(pages, sp)
    for n in range(1, 21):
        await pages.update_draft(ANN, page.id, files=await page_files(sp, index=f"o-{n}", shared="o-shared"), entry="index.html")
        await pages.publish(ANN, page.id)
    await pages.activate(ANN, page.id, 1)

    await pages.update_draft(ANN, page.id, files=await page_files(sp, index="o-21", shared="o-shared"), entry="index.html")
    await pages.publish(ANN, page.id)
    page = await pages.get(ANN, page.id)
    assert page.kept == list(range(1, 22))

    await pages.update_draft(ANN, page.id, files=await page_files(sp, index="o-22", shared="o-shared"), entry="index.html")
    await pages.publish(ANN, page.id)
    page = await pages.get(ANN, page.id)
    assert page.kept == list(range(3, 23))

    kept = await held(sp)
    assert "o-1" not in kept and "o-2" not in kept
    assert set(kept) == {"o-shared", *(f"o-{n}" for n in range(3, 23))}
    with pytest.raises(NotFoundError):
        await pages.snapshot(page, 1)


async def test_going_back_moves_only_what_people_see(pages, sp) -> None:
    page = await make(pages, sp)
    await pages.publish(ANN, page.id)
    await pages.update_draft(ANN, page.id, files=await page_files(sp, index="o-2"), entry="index.html")
    await pages.publish(ANN, page.id)

    page = await pages.activate(ANN, page.id, 1)
    assert page.live == 1
    assert page.last_version == 2
    assert page.kept == [1, 2]
    with pytest.raises(NotFoundError, match="There is no version 7"):
        await pages.activate(ANN, page.id, 7)

    page = await pages.unpublish(ANN, page.id)
    assert page.live is None
    assert page.kept == [1, 2]

    await pages.update_draft(ANN, page.id, files=await page_files(sp, index="o-3"), entry="index.html")
    version = await pages.publish(ANN, page.id)
    assert version.number == 3


async def test_deleting_a_page_lets_go_of_everything(pages, sp) -> None:
    page = await make(pages, sp)
    await pages.publish(ANN, page.id)
    await pages.update_draft(ANN, page.id, files=await page_files(sp, index="o-2"), entry="index.html")
    await pages.publish(ANN, page.id)
    await pages.update_draft(ANN, page.id, files=await page_files(sp, index="o-3"), entry="index.html")

    await pages.delete(ANN, page.id)
    assert await held(sp) == {}
    assert await pages.by_slug(page.slug) is None
    assert (await sp.get_storage(PageVersion).find(None, OffsetPage(offset=0, length=10))).items == []


async def test_files_that_are_no_page_are_refused(pages, sp) -> None:
    many = {f"f-{i}.html": PageFile(object_id=f"x-{i}", size=1, mime_type="text/html", sha256="0") for i in range(2001)}
    with pytest.raises(BadRequestError, match="at most 2000 files; this one has 2001"):
        await pages.create(ANN, workspace_id="ws-1", files=many, entry="f-0.html", title="Many")
    assert (await pages.list(ANN)).items == []

    one = await page_files(sp, index="o-1", app="o-2")
    with pytest.raises(BadRequestError, match="no file 'other.html'"):
        await pages.create(ANN, workspace_id="ws-1", files=one, entry="other.html", title="Missing")
    with pytest.raises(BadRequestError, match="'app.js' is not an HTML file"):
        await pages.create(ANN, workspace_id="ws-1", files=one, entry="app.js", title="Not html")
    with pytest.raises(BadRequestError, match="not a plain relative path"):
        await pages.create(ANN, workspace_id="ws-1", files={**one, "../x": one["app.js"]}, entry="index.html", title="Escape")
    assert (await pages.list(ANN)).items == []


async def test_an_empty_title_is_refused(pages, sp) -> None:
    with pytest.raises(BadRequestError):
        await make(pages, sp, title="  ")
    page = await make(pages, sp)
    with pytest.raises(BadRequestError):
        await pages.change(ANN, page.id, title="  ")


@pytest.mark.parametrize("text", ["two\nlines", "turned \u202e round", "a\x00b", "in \u2066 between", "soft\u00ad", "\u3164", "x" * 201])
async def test_what_a_page_says_in_a_question_stays_in_its_place(pages, sp, text: str) -> None:
    """The title and the ids stand in what the viewer is asked. None of them goes on in our words or turns them round."""
    with pytest.raises(BadRequestError, match="title"):
        await make(pages, sp, title=text)
    page = await make(pages, sp, title="Sales 日本 👩\u200d💻")
    with pytest.raises(BadRequestError, match="title"):
        await pages.change(ANN, page.id, title=text)
    for need in (NeedAgent, NeedGraph, NeedTool, NeedCollection):
        with pytest.raises(ValidationError):
            need(id=text)
    if len(text) < 201:
        with pytest.raises(ValidationError):
            NeedApi(method="GET", path=f"/v1/{text}")


async def test_a_page_asks_for_no_more_than_somebody_reads(pages, sp) -> None:
    needs = [NeedAgent(id=f"agent-{number}") for number in range(51)]
    await make(pages, sp, needs=needs[:50])
    with pytest.raises(BadRequestError, match="at most 50 things"):
        await make(pages, sp, needs=needs)
