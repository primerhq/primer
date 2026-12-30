"""What a viewer allows a published page to do as them: the asking, the saying no, the taking back, and the pass the page never sees.

The server of these tests has sign-in switched off, so every viewer is the same system person: what one test allows stays allowed for
that page. Every test therefore gets a page of its own.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from playwright.sync_api import Frame, Locator, Page, expect

from tests.ui_e2e._session_seed import delete_seeded, seed_session

_SLOW = 30_000
_ASKED = "Let this page use primer as you?"
_READ = "Read /v1/agents"
_INDEX = """<!doctype html>
<h1>Asking</h1>
<button id="list">List</button> <button id="docs">Docs</button> <button id="again">Again</button>
<output id="result"></output>
<script src="/a/_client/primer.js"></script>
<script type="module" src="page.js"></script>
"""
_SCRIPT = """
const show = (text) => { document.getElementById("result").textContent = text; };
const ask = async (address) => {
  show("asking");
  const r = await primer.fetch(address);
  show(r.status + " " + Array.isArray((await r.json()).items));
};
const out = (error) => show(error.code);
const again = () => show("asking") ?? primer.allow().then(() => show("allowed"), out);
document.getElementById("list").addEventListener("click", () => ask("/v1/agents").catch(out));
document.getElementById("docs").addEventListener("click", () => ask("/v1/collections").catch(out));
document.getElementById("again").addEventListener("click", () => again());
show("ready");
"""
_FILES = {
    "index.html": (_INDEX.encode(), "text/html"),
    "page.js": (_SCRIPT.encode(), "text/javascript"),
}
#: What every page of this file asks for, save the one that asks for everything.
_ASKS = [{"kind": "api", "method": "GET", "path": "/v1/agents"}]


@pytest.fixture
def publish(base_url: str, tmp_path, unique_suffix: str) -> Iterator[Callable[[list[dict[str, Any]]], str]]:
    """Makes the page of a test, which asks for ``needs``, and answers its address."""
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="permission journey")

    def make(needs: list[dict[str, Any]]) -> str:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            for name, (data, media_type) in _FILES.items():
                put = c.put(
                    f"/v1/workspaces/{seeded.wid}/stored_files/content", params={"path": f"site/{name}"},
                    content=data, headers={"content-type": media_type},
                )
                assert put.status_code == 200, put.text
            made = c.post("/v1/_test/artifacts", json={
                "workspace_id": seeded.wid, "path": "site", "title": f"Permission {unique_suffix}", "needs": needs,
            })
            if made.status_code == 404 and made.json()["detail"] == "Not Found":
                pytest.skip("the server has no test endpoints (PRIMER_ENABLE_TEST_ENDPOINTS=1)")
            assert made.status_code == 200, made.text
        return f"{base_url}/a/{made.json()['slug']}"

    try:
        yield make
    finally:
        delete_seeded(base_url, seeded)


def _frame(page: Page) -> tuple[Frame, Locator]:
    """The page's own document, once its script has run, and the ``#result`` in it."""
    result = page.frame_locator("iframe").locator("#result")
    expect(result).to_have_text("ready", timeout=_SLOW)
    frame = page.locator("iframe").element_handle().content_frame()
    assert frame is not None
    return frame, result


def _open(page: Page, publish: Callable[[list[dict[str, Any]]], str], needs: list[dict[str, Any]]) -> tuple[Frame, Locator]:
    """A fresh page of its own, in the browser, with the frame that runs it and the ``#result`` in it."""
    page.goto(publish(needs))
    expect(page.get_by_role("heading").filter(has_text="Permission")).to_be_visible(timeout=_SLOW)
    return _frame(page)


def _asks(page: Page) -> Locator:
    """The question the viewer is asked."""
    dialog = page.get_by_role("dialog").filter(has_text=_ASKED)
    expect(dialog).to_be_visible(timeout=_SLOW)
    return dialog


def _say(page: Page, answer: str) -> None:
    """Press one of the two buttons of the question. Allow works after half a second, and the click waits for it."""
    _asks(page).get_by_role("button", name=answer).click(timeout=_SLOW)


def _shows(result: Locator, text: str) -> None:
    """What the page's own ``#result`` says."""
    expect(result).to_have_text(text, timeout=_SLOW)


def test_a_page_asks_what_it_needs_and_uses_the_yes(page: Page, publish) -> None:
    """One click is asked about once, and what the page did not ask for it is told so, with no question."""
    frame, result = _open(page, publish, _ASKS)

    frame.locator("#list").click()
    _asks(page).get_by_text(_READ).wait_for()
    _say(page, "Allow")
    _shows(result, "200 true")

    # A reload is a new document with no memory of the yes, so the shell asks the server again.
    page.reload()
    frame, result = _frame(page)
    frame.locator("#list").click()
    _shows(result, "200 true")
    expect(page.get_by_role("dialog")).to_be_hidden()

    frame.locator("#docs").click()
    _shows(result, "missing-item")
    expect(page.get_by_role("dialog")).to_be_hidden()


def test_a_page_that_was_told_no_has_to_be_asked_again_on_a_click(page: Page, publish) -> None:
    """A no holds for the rest of the document, and only the page asking on a click gets a second question."""
    frame, result = _open(page, publish, _ASKS)

    frame.locator("#list").click()
    _say(page, "Not now")
    _shows(result, "not-allowed")

    frame.locator("#list").click()
    _shows(result, "not-allowed")
    expect(page.get_by_role("dialog")).to_be_hidden()

    # The click on "Not now" is still one for the browser, and would let any page ask again at once.
    frame.locator("#again").click()
    _shows(result, "not-allowed")
    expect(page.get_by_role("dialog")).to_be_hidden()
    page.wait_for_timeout(6_500)
    frame.locator("#again").click()
    _asks(page).get_by_text(_READ).wait_for()
    _say(page, "Allow")
    _shows(result, "allowed")

    frame.locator("#list").click()
    _shows(result, "200 true")


def test_what_the_viewer_takes_back_stops_being_allowed_at_once(page: Page, publish) -> None:
    """The bar shows what was allowed, and taking it back holds for the pass the page has in hand and for the next visit."""
    frame, result = _open(page, publish, _ASKS)

    frame.locator("#list").click()
    _say(page, "Allow")
    _shows(result, "200 true")

    page.get_by_role("button", name="What this page may do").click()
    expect(page.get_by_text(_READ)).to_be_visible(timeout=_SLOW)
    page.get_by_role("button", name="Take back").click()
    expect(page.get_by_text(_READ)).to_be_hidden()

    frame.locator("#list").click()
    _shows(result, "not-allowed")
    expect(page.get_by_role("dialog")).to_be_hidden()

    page.reload()
    frame, result = _frame(page)
    frame.locator("#list").click()
    _asks(page).get_by_text(_READ).wait_for()


def test_the_page_never_sees_the_pass_that_goes_along_with_its_call(page: Page, publish) -> None:
    """The shell's call carries the pass, and nothing of it is in the frame: no script, no address, no document."""
    frame, result = _open(page, publish, _ASKS)
    frame.locator("#list").click()
    with page.expect_request("**/v1/agents") as asked:
        _say(page, "Allow")
    _shows(result, "200 true")

    assert asked.value.all_headers()["authorization"].startswith("Bearer primer_pass_")
    for looked_at in (
        frame.evaluate('JSON.stringify(performance.getEntriesByType("resource").map((e) => e.name))'),
        frame.evaluate("document.documentElement.outerHTML"),
    ):
        assert "primer_pass_" not in looked_at


def test_everything_is_shown_as_such_and_is_not_what_no_page_does(page: Page, publish) -> None:
    """The question says what everything means, and a call no page may ever make is refused however much was allowed."""
    frame, result = _open(page, publish, [{"kind": "everything"}])

    frame.locator("#list").click()
    _asks(page).get_by_text("This is everything you can do yourself").wait_for()
    _say(page, "Allow")
    _shows(result, "200 true")

    went = frame.evaluate(
        '() => primer.fetch("/v1/canvas_settings", {method: "PUT", body: "{}"})'
        '.then(() => "went through", (error) => error.code)'
    )
    assert went == "not-allowed"
