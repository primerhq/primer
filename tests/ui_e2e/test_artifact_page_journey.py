"""A published page in a real browser: everything it brings arrives, and it gets out of its frame nowhere.

The server of these tests has sign-in switched off.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Error, Frame, Page, Route, expect

from tests.ui_e2e._session_seed import delete_seeded, seed_session

_ELSEWHERE = "https://example.com/?q=1"
_SLOW = 30_000
_DOT = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
_INDEX = f"""<!doctype html>
<link rel="stylesheet" href="look.css">
<h1>Inside</h1>
<img id="dot" src="pics/dot.png" alt="">
<a id="out" href="{_ELSEWHERE}">Example</a> <a id="more" href="parts/more.html">More</a>
<a id="save" href="data/a b.json" download="words.json">Save</a>
<output id="data"></output> <output id="module"></output> <output id="viewer"></output>
<script src="/a/_client/primer.js"></script>
<script type="module" src="page.js"></script>
"""
_SCRIPT = """
const show = (id, text) => { document.getElementById(id).textContent = text; };
fetch("data/a b.json").then((r) => r.json()).then((d) => show("data", d.word));
import("./mod.js").then((m) => show("module", m.word));
primer.viewer().then((v) => show("viewer", v.name));
"""
_FILES = {
    "index.html": (_INDEX.encode(), "text/html"),
    "look.css": (b"h1 { color: rgb(1, 2, 3); }", "text/css"),
    "page.js": (_SCRIPT.encode(), "text/javascript"),
    "mod.js": (b'export const word = "from a module";', "text/javascript"),
    "data/a b.json": (b'{"word": "from a file"}', "application/json"),
    "pics/dot.png": (_DOT, "image/png"),
    "parts/more.html": (b'<h1>More</h1><a id="back" href="../index.html">Back</a>', "text/html"),
}


@pytest.fixture
def published(base_url: str, tmp_path, unique_suffix: str) -> Iterator[str]:
    """The address of a published page."""
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="artifact page journey")
    try:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            for name, (data, media_type) in _FILES.items():
                put = c.put(
                    f"/v1/workspaces/{seeded.wid}/stored_files/content", params={"path": f"site/{name}"},
                    content=data, headers={"content-type": media_type},
                )
                assert put.status_code == 200, put.text
            made = c.post("/v1/_test/artifacts", json={
                "workspace_id": seeded.wid, "path": "site", "title": f"Journey {unique_suffix}",
            })
            if made.status_code == 404 and made.json()["detail"] == "Not Found":
                pytest.skip("the server has no test endpoints (PRIMER_ENABLE_TEST_ENDPOINTS=1)")
            assert made.status_code == 200, made.text
        yield f"{base_url}/a/{made.json()['slug']}"
    finally:
        delete_seeded(base_url, seeded)


@pytest.fixture
def elsewhere(page: Page) -> list[str]:
    """Every request that got out to example.com. It is answered here, so nothing leaves the machine."""
    seen: list[str] = []

    def answer(route: Route) -> None:
        seen.append(route.request.url)
        route.fulfill(status=200, content_type="text/plain", headers={"access-control-allow-origin": "*"}, body="elsewhere")

    page.context.route("**://example.com/**", answer)
    return seen


def _frame(page: Page) -> Frame:
    """The page's own document, once its script has run."""
    expect(page.frame_locator("iframe").locator("#viewer")).not_to_be_empty(timeout=_SLOW)
    frame = page.locator("iframe").element_handle().content_frame()
    assert frame is not None
    return frame


def _fails(frame: Frame, script: str) -> bool:
    return frame.evaluate(f"async () => {{ try {{ await (async () => {{ {script} }})(); return false; }} catch {{ return true; }} }}")


def test_a_published_page_shows_with_everything_it_brings(page: Page, published: str, unique_suffix: str) -> None:
    page.goto(published)
    expect(page.get_by_role("heading", name=f"Journey {unique_suffix}")).to_be_visible(timeout=_SLOW)

    inside = page.frame_locator("iframe")
    expect(inside.locator("#data")).to_have_text("from a file", timeout=_SLOW)
    expect(inside.locator("#module")).to_have_text("from a module")
    expect(inside.locator("#viewer")).not_to_be_empty()
    expect(inside.locator("h1")).to_have_css("color", "rgb(1, 2, 3)")
    expect(inside.locator("#dot")).to_have_js_property("naturalWidth", 1)

    with page.expect_download() as saved:
        inside.locator("#save").click()
    assert saved.value.suggested_filename == "words.json"
    expect(inside.locator("h1")).to_have_text("Inside")

    inside.locator("#more").click()
    expect(inside.locator("h1")).to_have_text("More", timeout=_SLOW)
    inside.locator("#back").click()
    # Another document, so it asked for a port of its own.
    expect(inside.locator("#viewer")).not_to_be_empty(timeout=_SLOW)


def test_a_page_gets_nowhere_but_to_its_own_files(page: Page, published: str, elsewhere: list[str]) -> None:
    page.goto(published)
    frame = _frame(page)

    assert not _fails(frame, "await fetch('data/a b.json')"), "the attempts below must fail for what they try"
    for attempt in (
        "document.cookie",
        "localStorage.length",
        "await fetch('/v1/agents')",
        "await fetch('https://example.com/')",
        "await new Promise((ok, no) => { const i = new Image(); i.onload = ok; i.onerror = no; i.src = 'https://example.com/x.png'; })",
        "await new Promise((ok, no) => { const s = document.createElement('script'); s.onload = ok; s.onerror = no;"
        " s.src = 'https://example.com/x.js'; document.head.append(s); })",
        "if (!window.parent.document) throw new Error()",
    ):
        assert _fails(frame, attempt), attempt

    for leave in ("window.top.location.href = 'https://example.com/top'", "window.location.href = 'https://example.com/self'"):
        try:
            frame.evaluate(f"() => {{ {leave}; }}")
        except Error:
            pass        # refused on the spot, which is as good
        page.wait_for_timeout(500)
    assert page.url == published
    assert elsewhere == []


def test_a_page_opens_in_its_frame_only(page: Page, base_url: str, published: str) -> None:
    page.goto(published)
    frame = _frame(page)
    address = page.locator("iframe").get_attribute("src")

    # Not in a tab, where nothing would keep it from going to any site, and not by asking the shell for one.
    alone = page.context.new_page()
    answer = alone.goto(f"{base_url}{address}")
    assert answer is not None and answer.status == 404
    alone.close()
    frame.evaluate("(address) => { window.open(address.replace('index.html', 'parts/more.html')); }", address)
    page.wait_for_timeout(500)
    expect(page.get_by_role("dialog")).to_be_hidden()
    expect(page.frame_locator("iframe").locator("h1")).to_have_text("More")


def test_a_page_cannot_hand_its_frame_to_another_page(page: Page, base_url: str, published: str) -> None:
    page.goto(published)
    frame = _frame(page)
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        page_id = c.get(published.removeprefix(base_url).replace("/a/", "/a/_open/", 1)).json()["id"]
        other = c.get(f"/a/_open/_draft/{page_id}").json()["content_url"]       # an address of its own, as another page has

    frame.evaluate("(address) => { location.href = address; }", other)
    page.wait_for_timeout(500)

    assert not any(child.url.endswith(other) for child in page.frames)


def test_a_link_to_another_site_asks_first(page: Page, published: str, elsewhere: list[str]) -> None:
    page.goto(published)
    _frame(page)
    link = page.frame_locator("iframe").locator("#out")
    question = page.get_by_role("dialog")

    link.click()
    expect(question).to_contain_text(_ELSEWHERE)
    question.get_by_role("button", name="Cancel").click()
    expect(question).to_be_hidden()
    assert (len(page.context.pages), elsewhere) == (1, [])

    link.click()
    with page.context.expect_page() as opened:
        question.get_by_role("button", name="Open").click()
    opened.value.wait_for_load_state()
    assert opened.value.url == _ELSEWHERE

    with page.context.expect_page() as again:
        link.click()
    assert again.value.url in ("about:blank", _ELSEWHERE)
    expect(question).to_be_hidden()
