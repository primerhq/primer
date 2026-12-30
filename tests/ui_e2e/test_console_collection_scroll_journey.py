"""In a collection the document tree and the open document scroll separately, in a box that keeps its height."""

from __future__ import annotations

import httpx
from playwright.sync_api import Locator, Page, expect

from tests.ui_e2e._session_seed import delete_paths

_TIMEOUT_MS = 30_000
_DOCUMENTS = 70   # more than the 50 of one page, and far more than fit in the 768 pixel high window
_PARAGRAPHS = 80


def _wheel_to(page: Page, over: Locator, last: Locator) -> None:
    """Turn the wheel over the middle of ``over`` until ``last`` is wholly in view."""
    box = over.bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    for _ in range(40):
        page.mouse.wheel(0, 400)
        try:
            expect(last).to_be_in_viewport(ratio=1, timeout=250)
            return
        except AssertionError:
            continue
    expect(last).to_be_in_viewport(ratio=1)


def test_tree_and_document_scroll_separately(
    page: Page,
    base_url: str,
    console_root_url: str,
    unique_suffix: str,
    console_messages: list[dict],
    assert_no_console_errors_fn,
) -> None:
    console_messages.clear()
    cid = f"scroll-{unique_suffix}"
    try:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            r = c.post("/v1/collections", json={"id": cid, "description": "scroll journey"})
            assert r.status_code == 201, r.text
            for n in range(_DOCUMENTS):
                lines = _PARAGRAPHS if n == 0 else 1
                r = c.put(
                    f"/v1/collections/{cid}/documents", params={"path": f"note-{n:02}.md"},
                    json={"content": "\n\n".join(f"Paragraph {i} of note {n}." for i in range(lines))},
                )
                assert r.status_code < 300, r.text

        page.goto(f"{console_root_url}/platform/collections/{cid}", wait_until="domcontentloaded")
        tree = page.get_by_role("region", name="Documents")
        first_row = tree.get_by_text("note-00.md", exact=True)
        document = page.get_by_test_id("document-preview")
        top = document.get_by_text("Paragraph 0 of note 0.", exact=True)
        expect(top).to_be_in_viewport(timeout=_TIMEOUT_MS)

        # The tree: its later pages come by themselves, and the document stays where it is.
        _wheel_to(page, tree, tree.get_by_text(f"note-{_DOCUMENTS - 1:02}.md", exact=True))
        expect(first_row).not_to_be_in_viewport()
        expect(top).to_be_in_viewport()
        before = tree.bounding_box()
        assert before is not None and before["y"] + before["height"] <= 768

        # The document: the tree stays at its end, and the box is where it was.
        _wheel_to(
            page, document.locator("xpath=.."),
            document.get_by_text(f"Paragraph {_PARAGRAPHS - 1} of note 0.", exact=True),
        )
        expect(top).not_to_be_in_viewport()
        expect(tree.get_by_text(f"note-{_DOCUMENTS - 1:02}.md", exact=True)).to_be_in_viewport()
        assert tree.bounding_box() == before

        assert_no_console_errors_fn(console_messages, ignore_patterns=[r"status of 404"])
    finally:
        left_over = delete_paths(base_url, [f"/v1/collections/{cid}"])
        assert not left_over, f"seeded rows that could not be deleted: {left_over}"
