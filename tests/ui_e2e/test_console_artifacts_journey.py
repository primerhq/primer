"""The console's artifacts area: publishing a draft, showing an older version, taking one offline, going public,
the trusted sites every page may use, and a phone.

The server of these tests has sign-in switched off, so a journey drives the console over plain httpx.
"""

from __future__ import annotations

import httpx
from playwright.sync_api import Locator, Page, expect

from tests.ui_e2e._session_seed import delete_seeded, seed_session

_TIMEOUT_MS = 30_000
_FIELDS = ("data", "images", "scripts", "styles", "fonts")
#: The label of the PublicCard's primary button, as PublicCard.tsx words it.
_MAKE_PUBLIC = "Make it public"


def _client(base_url: str) -> httpx.Client:
    return httpx.Client(base_url=base_url, timeout=60.0)


def _title(suffix: str, prefix: str = "Journey") -> str:
    """A title of its own, so no test sees another's."""
    return f"{prefix} {suffix}"


def _keep(base_url: str, wid: str, path: str, content: bytes = b"<!doctype html><h1>Site</h1>") -> None:
    """Put a file into the workspace's storage."""
    with _client(base_url) as c:
        r = c.put(f"/v1/workspaces/{wid}/stored_files/content", params={"path": path}, content=content)
    assert r.status_code < 300, r.text


def _draft(base_url: str, wid: str, artifact_id: str, content: bytes) -> None:
    """Store new bytes at ``site`` and take them as the artifact's draft."""
    _keep(base_url, wid, "site/index.html", content)
    with _client(base_url) as c:
        r = c.put(f"/v1/artifacts/{artifact_id}/draft", json={"source": "stored", "path": "site"})
    assert r.status_code < 300, r.text


def _make(base_url: str, wid: str, title: str, *, published: bool = True) -> str:
    """The id of an artifact made from a stored page."""
    _keep(base_url, wid, "site/index.html")
    with _client(base_url) as c:
        made = c.post("/v1/artifacts", json={"workspace_id": wid, "source": "stored", "path": "site", "title": title})
        assert made.status_code == 201, made.text
        artifact_id = made.json()["id"]
        if published:
            live = c.post(f"/v1/artifacts/{artifact_id}/publish")
            assert live.status_code < 300, live.text
    return artifact_id


def _shown(base_url: str, artifact_id: str) -> dict:
    """What the API says about the artifact now."""
    with _client(base_url) as c:
        r = c.get(f"/v1/artifacts/{artifact_id}")
    assert r.status_code == 200, r.text
    return r.json()


def _forget(base_url: str, artifact_id: str) -> None:
    """Delete the artifact; a missing one is already gone."""
    with _client(base_url) as c:
        c.delete(f"/v1/artifacts/{artifact_id}")


def _fits(shown: Locator) -> None:
    """Nothing around ``shown`` scrolls sideways: the page itself never does, the box it sits in would."""
    wide = shown.evaluate("""(at) => {
        const wide = [];
        for (let box = at.parentElement; box; box = box.parentElement)
            if (box.scrollWidth > box.clientWidth) wide.push(`${box.className}: ${box.scrollWidth} > ${box.clientWidth}`);
        return wide;
    }""")
    assert wide == []


def _sites(base_url: str) -> dict:
    """The five lists of sites every artifact may use."""
    with _client(base_url) as c:
        r = c.get("/v1/artifact_sites")
    assert r.status_code == 200, r.text
    return r.json()


def test_an_artifact_is_published_changed_back_and_deleted(page: Page, base_url: str, tmp_path, unique_suffix: str) -> None:
    """Publish, take a second draft, show the first version again, take it offline and delete it."""
    title = _title(unique_suffix)
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="console artifacts journey")
    wid = seeded.wid
    artifact_id = ""
    try:
        artifact_id = _make(base_url, wid, title, published=False)

        page.goto(f"{base_url}/console/platform/artifacts", wait_until="domcontentloaded")
        list_ = page.get_by_role("list", name="Artifacts")
        expect(list_).to_be_visible(timeout=_TIMEOUT_MS)

        # The way in, the way back, and forward again.
        list_.get_by_role("link", name=title).click(timeout=_TIMEOUT_MS)
        expect(page.get_by_role("heading", name=title)).to_be_visible(timeout=_TIMEOUT_MS)
        page.go_back()
        expect(list_.get_by_role("link", name=title)).to_be_visible(timeout=_TIMEOUT_MS)
        page.go_forward()
        expect(page.get_by_role("heading", name=title)).to_be_visible(timeout=_TIMEOUT_MS)

        page.get_by_role("button", name="Publish the draft").click(timeout=_TIMEOUT_MS)
        expect(page.get_by_role("main").get_by_text("Published", exact=True)).to_be_visible(timeout=_TIMEOUT_MS)
        expect(page.get_by_role("link", name="Open", exact=True)).to_be_visible(timeout=_TIMEOUT_MS)

        _draft(base_url, wid, artifact_id, b"<!doctype html><h1>Second</h1>")
        with _client(base_url) as c:
            made = c.post(f"/v1/artifacts/{artifact_id}/publish")
        assert made.status_code < 300, made.text

        page.reload(wait_until="domcontentloaded")
        page.get_by_role("button", name="Show version 1").click(timeout=_TIMEOUT_MS)
        expect(page.get_by_role("button", name="Show version 2")).to_be_visible(timeout=_TIMEOUT_MS)
        assert _shown(base_url, artifact_id)["live"] == 1

        page.get_by_role("button", name="Take offline").click(timeout=_TIMEOUT_MS)
        page.get_by_role("dialog").get_by_role("button", name="Take it offline").click(timeout=_TIMEOUT_MS)
        expect(page.get_by_text("Not published", exact=True)).to_be_visible(timeout=_TIMEOUT_MS)

        page.get_by_role("button", name="Delete", exact=True).click(timeout=_TIMEOUT_MS)
        page.get_by_role("dialog").get_by_role("button", name="Delete", exact=True).click(timeout=_TIMEOUT_MS)

        expect(page.get_by_role("heading", name="Artifacts", exact=True)).to_be_visible(timeout=_TIMEOUT_MS)
        assert page.url.rstrip("/").endswith("/console/platform/artifacts")
        expect(list_.get_by_role("link", name=title)).to_have_count(0, timeout=_TIMEOUT_MS)
        with _client(base_url) as c:
            gone = c.get(f"/v1/artifacts/{artifact_id}")
        assert gone.status_code == 404, gone.text
        artifact_id = ""
    finally:
        if artifact_id:
            _forget(base_url, artifact_id)
        delete_seeded(base_url, seeded)


def test_going_public_asks_first(page: Page, base_url: str, tmp_path, unique_suffix: str) -> None:
    """Choosing public shows the card and changes nothing; its primary button is what makes it public."""
    title = _title(unique_suffix)
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="console artifacts journey")
    wid = seeded.wid
    artifact_id = ""
    try:
        artifact_id = _make(base_url, wid, title)

        page.goto(f"{base_url}/console/platform/artifacts/{artifact_id}", wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name=title)).to_be_visible(timeout=_TIMEOUT_MS)

        page.get_by_role("radio", name="Anybody on the internet").click(timeout=_TIMEOUT_MS)
        expect(page.get_by_test_id("public-card")).to_be_visible(timeout=_TIMEOUT_MS)
        assert _shown(base_url, artifact_id)["visibility"] != "public"

        page.get_by_test_id("public-card").get_by_role("button", name=_MAKE_PUBLIC).click(timeout=_TIMEOUT_MS)
        expect(page.get_by_test_id("public-card")).to_have_count(0, timeout=_TIMEOUT_MS)
        assert _shown(base_url, artifact_id)["visibility"] == "public"
    finally:
        if artifact_id:
            _forget(base_url, artifact_id)
        delete_seeded(base_url, seeded)


def test_trusted_sites_are_checked_and_saved(page: Page, base_url: str, tmp_path, unique_suffix: str) -> None:
    """A site without https is refused where it was typed; a whole one is stored under Data."""
    was = _sites(base_url)
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="console artifacts journey")
    try:
        page.goto(f"{base_url}/console/system/trusted-sites", wait_until="domcontentloaded")
        data = page.get_by_label("Data", exact=True)
        expect(data).to_be_visible(timeout=_TIMEOUT_MS)

        data.fill("http://x.example.com")
        page.get_by_role("button", name="Save").click(timeout=_TIMEOUT_MS)
        expect(page.get_by_text("http://x.example.com is not a whole site")).to_be_visible(timeout=_TIMEOUT_MS)

        data.fill("https://api.example.com")
        page.get_by_role("button", name="Save").click(timeout=_TIMEOUT_MS)
        expect(page.get_by_text("Saved. Pages use it")).to_be_visible(timeout=_TIMEOUT_MS)
        assert "https://api.example.com" in _sites(base_url)["data"]
    finally:
        with _client(base_url) as c:
            put = c.put("/v1/artifact_sites", json={name: was.get(name) or [] for name in _FIELDS})
        assert put.status_code < 300, put.text
        delete_seeded(base_url, seeded)


def test_the_pages_fit_a_phone(page: Page, base_url: str, tmp_path, unique_suffix: str) -> None:
    """At 390 x 844 a 120 character title widens none of the three pages."""
    title = _title(unique_suffix, "x" * (119 - len(unique_suffix)))
    assert len(title) == 120
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="console artifacts journey")
    wid = seeded.wid
    artifact_id = ""
    try:
        artifact_id = _make(base_url, wid, title)

        page.set_viewport_size({"width": 390, "height": 844})

        page.goto(f"{base_url}/console/platform/artifacts", wait_until="domcontentloaded")
        expect(page.get_by_role("list", name="Artifacts")).to_be_visible(timeout=_TIMEOUT_MS)
        _fits(page.get_by_role("list", name="Artifacts"))

        page.goto(f"{base_url}/console/platform/artifacts/{artifact_id}", wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name=title)).to_be_visible(timeout=_TIMEOUT_MS)
        _fits(page.get_by_role("heading", name=title))

        page.goto(f"{base_url}/console/system/trusted-sites", wait_until="domcontentloaded")
        expect(page.get_by_label("Data", exact=True)).to_be_visible(timeout=_TIMEOUT_MS)
        _fits(page.get_by_label("Data", exact=True))
    finally:
        if artifact_id:
            _forget(base_url, artifact_id)
        delete_seeded(base_url, seeded)
