"""Journey: a PNG written into the workspace opens as an image in the file viewer (plan Task 2, spec 5.3).

Writes a real 1x1 PNG into the default workspace over the API, opens it from the files sidebar the
way ``test_workspace_file_download_journey.py`` opens a text file, and asserts the doc holds an
``img`` whose ``naturalWidth`` the real browser reports as 1 (not just that an ``img`` tag exists:
a broken image also renders one, with ``naturalWidth`` 0). The console, the sidebar and the file
doc are the real thing; nothing here is mocked. Setup and sign-in follow
``test_files_history_lists_commits_journey.py``.
"""

from __future__ import annotations

import base64
import struct
import zlib

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.ui_e2e._shell_helpers import default_wid
from tests.ui_e2e._studio_helpers import files_list, open_studio


def _one_pixel_png() -> bytes:
    """A hand-built, valid 1x1 PNG (one red pixel) rather than a borrowed base64 blob, so the bytes
    the journey writes are plain to read."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))  # 1x1, 8-bit, RGB
    raw = b"\x00" + bytes([255, 0, 0])  # filter type 0, one RGB pixel
    idat = chunk(b"IDAT", zlib.compress(raw))
    iend = chunk(b"IEND", b"")
    return sig + ihdr + idat + iend


@pytest.mark.ui_e2e
def test_a_png_in_the_workspace_opens_as_an_image(
    page: Page, base_url: str, console_url: str,
) -> None:
    wid = default_wid(console_url)
    path = "shots/one.png"
    content_b64 = base64.b64encode(_one_pixel_png()).decode()
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.put(
            f"/v1/workspaces/{wid}/files?path={path}",
            json={"content": content_b64, "encoding": "base64"},
        )
        assert r.status_code in (200, 201, 204), r.text

        try:
            open_studio(page, console_url, wid)
            files_list(page)
            # shots/one.png's row renders only once its parent directory is expanded.
            dir_row = page.locator('[data-testid="nv-file:shots"]')
            expect(dir_row).to_be_visible(timeout=20_000)
            dir_row.click()
            file_row = page.locator(f'[data-testid="nv-file:{path}"]')
            expect(file_row).to_be_visible(timeout=10_000)
            file_row.click()

            img = page.locator('[data-testid="nv-file-image"]')
            expect(img).to_be_visible(timeout=10_000)
            expect(img).to_have_js_property("naturalWidth", 1, timeout=10_000)
        finally:
            # The default workspace is shared across journeys: leave it as found.
            try:
                c.delete(f"/v1/workspaces/{wid}/files", params={"path": path})
            except Exception:  # noqa: BLE001
                pass
