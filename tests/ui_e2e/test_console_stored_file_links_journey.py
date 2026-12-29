"""Links to files kept with a workspace, opened in a browser."""

from __future__ import annotations

import io
import re
import wave

import httpx
from playwright.sync_api import Page, expect

from tests.ui_e2e._session_seed import delete_seeded, seed_session

_LOADED = """player => new Promise((loaded, failed) => {
    if (player.error) failed(player.error.message);
    if (player.readyState >= 1) loaded(player.duration);
    player.addEventListener('loadedmetadata', () => loaded(player.duration));
    player.addEventListener('error', () => failed(player.error.message));
})"""


def _two_seconds_of_silence() -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as sound:
        sound.setnchannels(1)
        sound.setsampwidth(2)
        sound.setframerate(8000)
        sound.writeframes(bytes(2 * 2 * 8000))
    return out.getvalue()


def test_a_link_to_a_recording_plays_in_the_browser(page: Page, base_url: str, tmp_path, unique_suffix: str) -> None:
    """The player fetches the file a second time, so a policy that is too strict shows an empty player rather than an error."""
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="stored file link journey")
    try:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            r = c.put(
                f"/v1/workspaces/{seeded.wid}/stored_files/content", params={"path": "a recording.wav"},
                content=_two_seconds_of_silence(), headers={"content-type": "audio/wav"},
            )
            assert r.status_code == 200, r.text

        page.goto(f"{base_url}{r.json()['link']}", wait_until="commit")

        assert round(page.locator("video, audio").evaluate(_LOADED, timeout=30_000)) == 2
    finally:
        delete_seeded(base_url, seeded)


def test_coming_back_to_a_file_that_downloads_goes_on_to_the_console(page: Page, base_url: str, tmp_path, unique_suffix: str) -> None:
    """A download leaves the page where it is, so the sign-in page must not wait for the browser to go away."""
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="stored file download journey")
    try:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            r = c.put(f"/v1/workspaces/{seeded.wid}/stored_files/content", params={"path": "all.zip"}, content=b"PK")
            assert r.status_code == 200, r.text

        with page.expect_download(timeout=30_000) as download:
            page.goto(f"{base_url}/console/?return_to={r.json()['link']}", wait_until="commit")

        assert download.value.suggested_filename == "all.zip"
        expect(page.get_by_role("navigation", name="Primary")).to_be_visible(timeout=30_000)
        expect(page).not_to_have_url(re.compile("return_to"))
    finally:
        delete_seeded(base_url, seeded)
