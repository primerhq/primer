"""What a pass says, and when it stops being good."""

from __future__ import annotations

from datetime import UTC, datetime
from random import Random

import pytest
from itsdangerous import URLSafeTimedSerializer

from primer.access.person import Person
from primer.artifacts import passes
from primer.model.access import Access
from primer.model.page_artifact import Need, NeedTool, PageArtifact
from primer.model.user import User
from primer.model.workspace import Workspace
from tests.artifacts.conftest import ANN, BOB, make, page_files

SECRET = "test secret"
NEED = NeedTool(id="set/tool")


async def _published(pages, sp, needs) -> PageArtifact:
    """Ann's page with these needs, published as version 1."""
    page = await make(pages, sp, needs=needs)
    await pages.publish(ANN, page.id)
    return await pages.get(ANN, page.id)


async def _user(sp, name: str, **more) -> User:
    """A ``User`` row with that id, ready to sign in as."""
    row = User(id=name, username=name, password_hash=None, created_at=datetime.now(UTC), **more)
    return await sp.get_storage(User).create(row)


def _claim(page_id: str, version: int | None, viewer: str | None, given_at: str) -> passes.Pass:
    return passes.Pass(page_id=page_id, version=version, viewer=viewer, given_at=given_at)


async def test_a_pass_says_what_it_was_made_with(pages, sp) -> None:
    page = await _published(pages, sp, [NEED])
    await _user(sp, "bob")
    row = await passes.allow(sp, page.id, [NEED], "bob")
    claim = _claim(page.id, 1, "bob", row.given_at.isoformat())
    token = passes.mint_pass(SECRET, claim)
    assert token.startswith(passes.PASS_PREFIX)
    assert passes.read_pass(SECRET, token) == claim

    middle = len(token) // 2
    changed = token[:middle] + ("x" if token[middle] != "x" else "y") + token[middle + 1:]
    others = {
        "changed": changed,
        "another secret": passes.mint_pass("another secret", claim),
        "no prefix": token[len(passes.PASS_PREFIX):],
        "another salt": passes.PASS_PREFIX
        + URLSafeTimedSerializer(SECRET, salt="primer-artifact-content").dumps(
            {"p": page.id, "n": 1, "u": "bob", "g": claim.given_at, "e": 0}
        ),
        "from an older release": passes.PASS_PREFIX + URLSafeTimedSerializer(SECRET, salt=passes._SALT).dumps(
            {"p": page.id, "n": 1, "u": "bob", "g": claim.given_at}
        ),
        "too long": passes.mint_pass(SECRET, _claim(Random(1).randbytes(6000).hex(), 1, "bob", claim.given_at)),
    }
    for what, wrong in others.items():
        assert passes.read_pass(SECRET, wrong) is None, what
    assert passes.read_pass(SECRET, token) == claim


def test_a_pass_that_is_too_old_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passes, "PASS_TTL_S", -1)
    token = passes.mint_pass(SECRET, _claim("page-1", 1, "bob", "2026-01-01T00:00:00+00:00"))
    assert passes.read_pass(SECRET, token) is None


@pytest.fixture
async def bobs_pass(pages, sp) -> tuple[PageArtifact, passes.Pass, User]:
    """Bob allows the one need on Ann's published page; the page, Bob's pass and Bob's user row are ready."""
    page = await _published(pages, sp, [NEED])
    user = await _user(sp, "bob")
    row = await passes.allow(sp, page.id, [NEED], "bob")
    return page, _claim(page.id, 1, "bob", row.given_at.isoformat()), user


async def test_a_good_pass_stands_for_its_viewer(bobs_pass, sp) -> None:
    page, claim, user = bobs_pass
    holder = await passes.holder_of(sp, claim, auth_enabled=True)
    assert holder is not None
    assert holder.person == Person(BOB.user_id, BOB.role, page.id)
    assert holder.user == user
    assert (holder.items, holder.needs) == ([NEED], [NEED])


@pytest.mark.parametrize(
    "change",
    ["taken back", "signed out everywhere", "user disabled", "user deleted", "shared with Ann only", "unpublished", "deleted"],
)
async def test_a_pass_stops_being_good(bobs_pass, sp, pages, change: str) -> None:
    page, claim, user = bobs_pass
    before = await passes.holder_of(sp, claim, auth_enabled=True)
    assert before is not None
    if change == "taken back":
        await passes.take_back(sp, page.id, "bob")
    elif change == "signed out everywhere":
        await sp.get_storage(User).update(user.model_copy(update={"session_epoch": user.session_epoch + 1}))
    elif change == "user disabled":
        await sp.get_storage(User).update(user.model_copy(update={"disabled": True}))
    elif change == "user deleted":
        await sp.get_storage(User).delete(user.id)
    elif change == "shared with Ann only":
        workspace = await sp.get_storage(Workspace).get("ws-1")
        await sp.get_storage(Workspace).update(workspace.model_copy(update={"access": Access(owners=["ann"])}))
    elif change == "unpublished":
        await pages.unpublish(ANN, page.id)
    else:
        await pages.delete(ANN, page.id)
    assert await passes.holder_of(sp, claim, auth_enabled=True) is None


async def test_a_pass_from_before_a_change_is_not_good(pages, sp) -> None:
    page = await _published(pages, sp, [NEED])
    await _user(sp, "bob")
    row = await passes.allow(sp, page.id, [NEED], "bob")
    old = _claim(page.id, 1, "bob", row.given_at.isoformat())

    more_need = NeedTool(id="set/other")
    files = await page_files(sp, index="o-1")
    changed = await pages.update_draft(ANN, page.id, files=files, entry="index.html", needs=[NEED, more_need])
    await pages.publish(ANN, changed.id)
    fresh = await pages.get(ANN, changed.id)
    row = await passes.allow(sp, fresh.id, [NEED, more_need], "bob")

    assert await passes.holder_of(sp, old, auth_enabled=True) is None
    new = _claim(fresh.id, 1, "bob", row.given_at.isoformat())
    holder = await passes.holder_of(sp, new, auth_enabled=True)
    assert holder is not None
    assert holder.items == [NEED, more_need]
    assert holder.needs == [NEED], "version 1 is on the screen, and it does not ask for more"
    after = await passes.holder_of(sp, _claim(fresh.id, 2, "bob", row.given_at.isoformat()), auth_enabled=True)
    assert after is not None
    assert after.needs == [NEED, more_need]


async def test_allowing_the_same_again_keeps_the_pass(pages, sp) -> None:
    page = await _published(pages, sp, [NEED])
    await _user(sp, "bob")
    first = await passes.allow(sp, page.id, [NEED], "bob")
    second = await passes.allow(sp, page.id, [NEED], "bob")
    assert second.given_at == first.given_at


async def test_a_draft_is_only_for_who_may_change_the_page(pages, sp) -> None:
    """The draft has no version of its own: only who may change the page sees it, whoever allowed what."""
    page = await make(pages, sp, needs=[NEED])
    await _user(sp, "ann")
    await _user(sp, "bob")
    ann_row = await passes.allow(sp, page.id, [NEED], "ann")
    bob_row = await passes.allow(sp, page.id, [NEED], "bob")
    ann_claim = _claim(page.id, None, "ann", ann_row.given_at.isoformat())
    bob_claim = _claim(page.id, None, "bob", bob_row.given_at.isoformat())
    assert await passes.holder_of(sp, ann_claim, auth_enabled=True) is not None
    assert await passes.holder_of(sp, bob_claim, auth_enabled=True) is None


async def test_sign_in_off_and_on_are_not_mixed(pages, sp) -> None:
    page = await _published(pages, sp, [NEED])
    await _user(sp, "bob")
    row = await passes.allow(sp, page.id, [NEED], None)
    claim = _claim(page.id, 1, None, row.given_at.isoformat())
    holder = await passes.holder_of(sp, claim, auth_enabled=False)
    assert holder is not None
    assert holder.person == Person(None, "system", page.id)
    assert holder.user is None
    assert await passes.holder_of(sp, claim, auth_enabled=True) is None

    bob_row = await passes.allow(sp, page.id, [NEED], "bob")
    bob_claim = _claim(page.id, 1, "bob", bob_row.given_at.isoformat())
    assert await passes.holder_of(sp, bob_claim, auth_enabled=False) is None


async def test_deleting_a_page_deletes_what_people_allowed(pages, sp) -> None:
    page = await _published(pages, sp, [NEED])
    await _user(sp, "bob")
    await passes.allow(sp, page.id, [NEED], "bob")
    assert await passes.permission_of(sp, page.id, "bob") is not None
    await pages.delete(ANN, page.id)
    assert await passes.permission_of(sp, page.id, "bob") is None
