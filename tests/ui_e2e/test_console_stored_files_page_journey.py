"""The page of a workspace's stored files: upload, replace, rename, delete, a long folder, and a phone."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import httpx
from playwright.sync_api import Page, expect

from tests.ui_e2e._session_seed import delete_seeded, seed_session

_TIMEOUT_MS = 30_000


def _keep(base_url: str, wid: str, path: str, content: bytes = b"x") -> None:
    """Put a file into the workspace's storage."""
    with httpx.Client(base_url=base_url, timeout=60.0) as c:
        r = c.put(f"/v1/workspaces/{wid}/stored_files/content", params={"path": path}, content=content)
    assert r.status_code < 300, r.text


def _stored(base_url: str, wid: str, path: str) -> bytes | None:
    """The bytes the server keeps at ``path``, or None when nothing is there."""
    with httpx.Client(base_url=base_url, timeout=60.0) as c:
        r = c.get(f"/v1/workspaces/{wid}/stored_files/content", params={"path": path})
    return r.content if r.status_code == 200 else None


def _listing(base_url: str, wid: str) -> list[dict]:
    """Every file and folder the workspace keeps, in one listing."""
    with httpx.Client(base_url=base_url, timeout=60.0) as c:
        r = c.get(f"/v1/workspaces/{wid}/stored_files", params={"recursive": "true"})
    assert r.status_code == 200, r.text
    body = r.json()
    return [*body.get("files", []), *body.get("folders", [])]


def _put_many(base_url: str, wid: str, paths: list[str], content: bytes) -> None:
    """Put many files at once over one shared client."""
    def one(c: httpx.Client, path: str) -> None:
        r = c.put(f"/v1/workspaces/{wid}/stored_files/content", params={"path": path}, content=content)
        assert r.status_code < 300, r.text

    with httpx.Client(base_url=base_url, timeout=60.0) as c:
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda p: one(c, p), paths))


def test_upload_two_then_replace_a_file(page: Page, base_url: str, tmp_path, unique_suffix: str) -> None:
    """Two files at once land; a second ``a.txt`` waits for the person, and replacing it overwrites the old bytes."""
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="stored files page journey")
    wid = seeded.wid
    try:
        page.goto(f"{base_url}/console/platform/files/{wid}", wait_until="domcontentloaded")
        expect(page.get_by_text("No stored files yet")).to_be_visible(timeout=_TIMEOUT_MS)
        list_ = page.get_by_role("list", name="Stored files")

        page.get_by_label("Files to upload").set_input_files([
            {"name": "a.txt", "mimeType": "text/plain", "buffer": b"first"},
            {"name": "b.txt", "mimeType": "text/plain", "buffer": b"bee"},
        ])
        expect(list_.get_by_title("a.txt")).to_be_visible(timeout=_TIMEOUT_MS)
        expect(list_.get_by_title("b.txt")).to_be_visible(timeout=_TIMEOUT_MS)

        page.get_by_label("Files to upload").set_input_files([
            {"name": "a.txt", "mimeType": "text/plain", "buffer": b"second"},
        ])
        uploads = page.get_by_role("region", name="Uploads")
        expect(uploads.get_by_role("button", name="Replace a.txt")).to_be_visible(timeout=_TIMEOUT_MS)
        assert _stored(base_url, wid, "a.txt") == b"first"   # the old bytes stay until the person says replace

        uploads.get_by_role("button", name="Replace a.txt").click(timeout=_TIMEOUT_MS)
        expect(uploads).to_have_count(0, timeout=_TIMEOUT_MS)
        assert _stored(base_url, wid, "a.txt") == b"second"
    finally:
        delete_seeded(base_url, seeded)


def test_a_folder_can_be_opened_renamed_and_deleted(
    page: Page, base_url: str, tmp_path, unique_suffix: str,
) -> None:
    """A folder is a link in and a link back; moving its file leaves the folder empty; deleting it empties the server."""
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="stored files page journey")
    wid = seeded.wid
    try:
        _keep(base_url, wid, "reports/may/list.txt")

        page.goto(f"{base_url}/console/platform/files/{wid}", wait_until="domcontentloaded")
        list_ = page.get_by_role("list", name="Stored files")
        expect(list_).to_be_visible(timeout=_TIMEOUT_MS)

        list_.get_by_role("link", name="reports").click(timeout=_TIMEOUT_MS)
        expect(list_.get_by_role("link", name="may")).to_be_visible(timeout=_TIMEOUT_MS)
        list_.get_by_role("link", name="may").click(timeout=_TIMEOUT_MS)
        expect(list_.get_by_title("list.txt")).to_be_visible(timeout=_TIMEOUT_MS)

        page.go_back()
        expect(list_.get_by_role("link", name="may")).to_be_visible(timeout=_TIMEOUT_MS)

        page.go_forward()
        list_.get_by_role("button", name="Actions for list.txt").click(timeout=_TIMEOUT_MS)
        page.get_by_role("menuitem", name="Rename or move").click(timeout=_TIMEOUT_MS)
        page.get_by_role("textbox", name="New path").fill("reports/june/list.txt")
        page.get_by_role("dialog").get_by_role("button", name="Move", exact=True).click(timeout=_TIMEOUT_MS)

        expect(page.get_by_text("Nothing in this folder")).to_be_visible(timeout=_TIMEOUT_MS)

        page.goto(f"{base_url}/console/platform/files/{wid}/reports", wait_until="domcontentloaded")
        list_.get_by_role("button", name="Actions for june").click(timeout=_TIMEOUT_MS)
        page.get_by_role("menuitem", name="Delete").click(timeout=_TIMEOUT_MS)
        page.get_by_role("dialog").get_by_role("button", name="Delete", exact=True).click(timeout=_TIMEOUT_MS)

        expect(page.get_by_text("Nothing in this folder")).to_be_visible(timeout=_TIMEOUT_MS)
        assert _listing(base_url, wid) == []
    finally:
        delete_seeded(base_url, seeded)


def test_a_long_folder_scrolls_to_its_last_file(
    page: Page, base_url: str, tmp_path, unique_suffix: str,
) -> None:
    """450 files in one folder: the wheel takes the page to the last one, past the pages loaded so far."""
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="stored files page journey")
    wid = seeded.wid
    try:
        _put_many(base_url, wid, [f"file-{n:03}.txt" for n in range(450)], b"x")

        page.goto(f"{base_url}/console/platform/files/{wid}", wait_until="domcontentloaded")
        list_ = page.get_by_role("list", name="Stored files")
        expect(list_).to_be_visible(timeout=_TIMEOUT_MS)
        last = list_.get_by_title("file-449.txt")

        list_.get_by_title("file-000.txt").hover(timeout=_TIMEOUT_MS)   # the wheel turns what is under the mouse
        for _ in range(200):
            page.mouse.wheel(0, 3000)
            try:
                expect(last).to_be_in_viewport(ratio=1, timeout=250)
                break
            except AssertionError:
                continue
        expect(last).to_be_in_viewport(ratio=1)
    finally:
        delete_seeded(base_url, seeded)


def test_a_phone_width_holds_a_long_file_name(
    page: Page, base_url: str, tmp_path, unique_suffix: str,
) -> None:
    """A 120 character name does not widen the page or push the row's menu button off the phone screen."""
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="stored files page journey")
    wid = seeded.wid
    try:
        long_name = "long-" + "name-" * 23
        assert len(long_name) == 120
        _keep(base_url, wid, long_name)

        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(f"{base_url}/console/platform/files/{wid}", wait_until="domcontentloaded")
        list_ = page.get_by_role("list", name="Stored files")
        expect(list_).to_be_visible(timeout=_TIMEOUT_MS)

        assert page.evaluate("document.documentElement.scrollWidth <= 390")
        box = list_.get_by_role("button", name=f"Actions for {long_name}").bounding_box()
        assert box is not None
        assert box["x"] >= 0 and box["x"] + box["width"] <= 390
    finally:
        delete_seeded(base_url, seeded)
