"""Resolving the runbook a session is seeded with (base_runbook at create).

The create names a page under the system wiki's ``runbooks/`` tree by slug
path, and the server reads it: ``resolve_base_runbook`` returns the stored
page body verbatim plus a reference naming the page and the wiki content
hash of the stored stamp. A path outside ``runbooks/`` is refused,
including ``..`` hops and their encoded forms (a 422 at the API surface),
and a well-formed path with no stored page is not found (a 404). The text
is read here, never through the model, so what the session stores is
byte-identical to what the wiki holds.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from primer.model.collection import Document
from primer.model.except_ import NotFoundError, ValidationError
from primer.model.wiki import WIKI_STAMP_ID, WikiStamp
from primer.session.runbook_seed import resolve_base_runbook

PAGE = "runbooks/plan-a-large-task"
BODY = (
    "Turn a task into a numbered plan.\n\n"
    "# Plan a large task\n\n"
    "1. Name the runbook for each step and its input.\n"
)
STAMP_HASH = "ab" * 32


async def _seed_page(sp, path: str, body: str) -> None:
    """One document entity + content row at the page path, the wiki's write shape."""
    slug = path.rsplit("/", 1)[1]
    doc = Document(
        collection_id="system",
        slug=slug,
        path=path,
        title=slug,
        meta={"kind": "page", "summary": "seed"},
    )
    await sp.get_storage(Document).create(doc)
    await sp.get_content_store().upsert(
        document_id=doc.id, collection_id="system", path=path, content=body,
    )


async def _seed_stamp(sp, content_hash: str = STAMP_HASH) -> None:
    await sp.get_storage(WikiStamp).create(
        WikiStamp(
            id=WIKI_STAMP_ID, app_version="0.0-test", content_hash=content_hash,
            written_at=datetime(2026, 12, 7, tzinfo=timezone.utc),
        ),
    )


async def test_the_page_text_is_returned_verbatim_with_the_ref(
    fake_storage_provider,
):
    await _seed_page(fake_storage_provider, PAGE, BODY)
    await _seed_stamp(fake_storage_provider)

    text, ref = await resolve_base_runbook(fake_storage_provider, PAGE)

    assert text == BODY
    assert ref.path == PAGE
    assert ref.wiki_content_hash == STAMP_HASH


async def test_a_page_without_a_stored_stamp_carries_no_hash(
    fake_storage_provider,
):
    await _seed_page(fake_storage_provider, PAGE, BODY)

    text, ref = await resolve_base_runbook(fake_storage_provider, PAGE)

    assert text == BODY
    assert ref.path == PAGE
    assert ref.wiki_content_hash is None


@pytest.mark.parametrize(
    "raw",
    [
        "start-here/calling-tools",
        "runbooks",
        "runbooks/",
        "runbooks/../start-here/calling-tools",
        "runbooks/plan/../plan-a-large-task",
        "../runbooks/plan-a-large-task",
        "runbooks/%2e%2e/start-here/x",
        "runbooks/..%2f..%2fstart-here/x",
        "/runbooks/plan-a-large-task",
        "runbooks/Plan-a-large-task",
        "runbooks/plan-a-large-task.md",
    ],
)
async def test_a_path_the_seed_cannot_name_is_refused(
    fake_storage_provider, raw: str,
):
    with pytest.raises(ValidationError):
        await resolve_base_runbook(fake_storage_provider, raw)


async def test_a_missing_runbook_page_is_not_found(fake_storage_provider):
    await _seed_stamp(fake_storage_provider)

    with pytest.raises(NotFoundError):
        await resolve_base_runbook(fake_storage_provider, "runbooks/no-such-page")
