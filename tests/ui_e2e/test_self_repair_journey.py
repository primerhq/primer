"""The console's Self-repair section in a browser (spec 5.9, plan Task 9, the panel half).

* ``test_the_preference_reflects_the_stored_action_and_reset_stores_ask``: the select shows the action the server holds, and the reset control stores ``ask`` with a toast.
* ``test_the_palette_verb_opens_the_section``: the admin-only verb opens the section and writes ``view=system:selfrepair``.
* ``test_revert_asks_first_and_a_conflict_names_the_changed_files``: a recorded live patch shows its state and files; the Revert asks first, and a refusal for a file that changed since the patch is toasted naming the file, the patch staying live.
* ``test_reverting_a_clean_patch_marks_it_reverted``: the confirmed revert lands on the server and the row reads reverted.
* ``test_the_last_restart_says_none_or_what_the_server_holds``: the section agrees with ``GET /v1/self_repair/status``.
* ``test_the_section_on_a_phone``: the phone hosts the section without horizontal overflow.

REST setup and checks go through ``httpx`` (the lane runs with auth disabled, where the middleware's synthetic admin is the caller). The patch records the tests craft live in the server's own patch store (the data dir and package root come from the status route) and are removed when the test ends, whatever happens. The preference is left at ``ask``.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.ui_e2e._shell_helpers import default_wid, open_view, run_verb

pytestmark = pytest.mark.ui_e2e

PREFERENCE = "/v1/self_repair/preference"
PATCHES = "/v1/self_repair/patches"
STATUS = "/v1/self_repair/status"


def _client(base_url: str) -> httpx.Client:
    return httpx.Client(base_url=base_url, timeout=30.0)


def _get(base_url: str, path: str) -> dict:
    with _client(base_url) as c:
        r = c.get(path)
        assert r.status_code == 200, f"GET {path}: {r.status_code} {r.text}"
        return r.json()


def _put_preference(base_url: str, action: str) -> None:
    with _client(base_url) as c:
        r = c.put(PREFERENCE, json={"remote_action": action})
        assert r.status_code == 200, f"PUT {PREFERENCE}: {r.status_code} {r.text}"


def _state_of(base_url: str, patch_id: str) -> str:
    patches = _get(base_url, PATCHES)["patches"]
    for p in patches:
        if p["id"] == patch_id:
            return p["state"]
    raise AssertionError(f"patch {patch_id} is not listed")


def _craft_patch(base_url: str, patch_id: str, *, conflicting: bool) -> Path:
    """A recorded live patch of the package's own ``__init__.py``, in the server's patch store.

    ``conflicting`` stamps a sha the file does not carry, so the revert's
    changed-file check refuses it; otherwise the stamp is the file's real sha
    and the original holds the file's real bytes, so the revert restores
    exactly what is there.
    """
    status = _get(base_url, STATUS)
    pkg = Path(status["installation"]["package_root"])
    store_dir = Path(status["installation"]["data_dir"]) / "self-repair" / "patches"
    target = pkg / "__init__.py"
    actual = target.read_bytes()
    sha_now = hashlib.sha256(actual).hexdigest()
    record = {
        "id": patch_id,
        "created_at": datetime.now(UTC).isoformat(),
        "version": "0.0.0+journey",
        "files": [
            {
                "path": "__init__.py",
                "sha256_before": sha_now,
                "sha256_after": ("0" * 64) if conflicting else sha_now,
            }
        ],
        "verification": {
            "workspace_id": "ws-journey",
            "command": "uv run pytest",
            "result": "1 passed",
        },
        "session_id": None,
        "state": "live",
    }
    record_dir = store_dir / patch_id
    (record_dir / "originals").mkdir(parents=True, exist_ok=True)
    (record_dir / "originals" / "__init__.py").write_bytes(actual)
    (record_dir / "manifest.json").write_text(json.dumps(record), encoding="utf-8")
    return record_dir


def _remove_patch(base_url: str, patch_id: str) -> None:
    status = _get(base_url, STATUS)
    store_dir = Path(status["installation"]["data_dir"]) / "self-repair" / "patches"
    shutil.rmtree(store_dir / patch_id, ignore_errors=True)


def _open_panel(page: Page, console_url: str) -> None:
    """The section once the shell is up (a hash set while it mounts can be replaced by its own normalisation)."""
    expect(page.get_by_test_id("nv-root")).to_be_visible(timeout=20_000)
    marker = page.get_by_test_id("nv-sys-selfrepair")
    for attempt in (1, 2):
        open_view(page, console_url, default_wid(console_url), "system:selfrepair")
        try:
            expect(marker).to_be_visible(timeout=10_000 if attempt == 1 else 20_000)
            break
        except AssertionError:
            if attempt == 2:
                raise
    expect(page.get_by_test_id("nv-sys-selfrepair-preference")).to_be_visible(timeout=20_000)
    expect(page.get_by_test_id("nv-sys-selfrepair-patches")).to_be_visible(timeout=20_000)
    expect(page.get_by_test_id("nv-sys-selfrepair-restart")).to_be_visible(timeout=20_000)


def test_the_preference_reflects_the_stored_action_and_reset_stores_ask(
    page: Page, base_url: str, console_url: str
) -> None:
    try:
        _put_preference(base_url, "fork_pull_request")
        _open_panel(page, console_url)
        select = page.get_by_test_id("nv-sys-selfrepair-action")
        expect(select).to_have_value("fork_pull_request")

        page.get_by_test_id("nv-sys-selfrepair-reset").click()
        deadline = time.monotonic() + 15
        last = None
        with _client(base_url) as c:
            while time.monotonic() < deadline:
                last = c.get(PREFERENCE).json().get("remote_action")
                if last == "ask":
                    break
                time.sleep(0.25)
        assert last == "ask", f"the preference held {last!r}, wanted ask"
        expect(
            page.get_by_test_id("nv-toasts").get_by_text("Self-repair preference updated").first
        ).to_be_visible(timeout=10_000)
        expect(select).to_have_value("ask", timeout=15_000)
    finally:
        _put_preference(base_url, "ask")


def test_the_palette_verb_opens_the_section(page: Page, console_url: str) -> None:
    expect(page.get_by_test_id("nv-root")).to_be_visible(timeout=20_000)
    run_verb(page, "Open Self-repair")
    expect(page.get_by_test_id("nv-sys-selfrepair")).to_be_visible(timeout=20_000)
    expect(page).to_have_url(re.compile(r"[?&]view=system:selfrepair(&|$)"))
    expect(page.get_by_test_id("nv-sys-row:selfrepair")).to_have_attribute(
        "aria-current", "page"
    )


def test_revert_asks_first_and_a_conflict_names_the_changed_files(
    page: Page, base_url: str, console_url: str, unique_suffix: str
) -> None:
    pid = f"journey-sr-conflict-{unique_suffix}"
    try:
        _craft_patch(base_url, pid, conflicting=True)
        _open_panel(page, console_url)
        row = page.get_by_test_id(f"nv-sys-selfrepair-patch:{pid}")
        expect(row).to_be_visible(timeout=15_000)
        expect(row).to_contain_text("live")
        expect(row).to_contain_text("__init__.py")

        row.get_by_role("button", name="Revert", exact=True).click()
        expect(page.get_by_test_id("dialog-confirm")).to_be_visible(timeout=10_000)
        expect(page.get_by_test_id("dialog-message")).to_contain_text("restores")
        page.get_by_test_id("dialog-confirm").click()

        expect(
            page.get_by_test_id("nv-toasts").get_by_text(re.compile(r"__init__\.py")).first
        ).to_be_visible(timeout=10_000)
        expect(row).to_contain_text("live")  # the conflict changed nothing
        assert _state_of(base_url, pid) == "live"
    finally:
        _remove_patch(base_url, pid)


def test_reverting_a_clean_patch_marks_it_reverted(
    page: Page, base_url: str, console_url: str, unique_suffix: str
) -> None:
    pid = f"journey-sr-clean-{unique_suffix}"
    try:
        _craft_patch(base_url, pid, conflicting=False)
        _open_panel(page, console_url)
        row = page.get_by_test_id(f"nv-sys-selfrepair-patch:{pid}")
        expect(row).to_be_visible(timeout=15_000)

        row.get_by_role("button", name="Revert", exact=True).click()
        page.get_by_test_id("dialog-confirm").click()

        expect(
            page.get_by_test_id("nv-toasts").get_by_text(re.compile("Reverted " + re.escape(pid))).first
        ).to_be_visible(timeout=10_000)
        expect(row).to_contain_text("reverted", timeout=15_000)
        assert _state_of(base_url, pid) == "reverted"
    finally:
        _remove_patch(base_url, pid)


def test_the_last_restart_says_none_or_what_the_server_holds(
    page: Page, base_url: str, console_url: str
) -> None:
    _open_panel(page, console_url)
    section = page.get_by_test_id("nv-sys-selfrepair-restart")
    last = _get(base_url, STATUS)["last_restart"]
    if last is None:
        expect(section.get_by_test_id("nv-sys-selfrepair-last-restart")).to_contain_text(
            "None"
        )
    else:
        # the server holds a restart ticket from an earlier restart of this
        # lane; the section must say its reason, not guess
        expect(section.get_by_test_id("nv-sys-selfrepair-last-restart")).to_contain_text(
            last["reason"]
        )


def test_the_section_on_a_phone(page: Page, console_url: str) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    open_view(page, console_url, default_wid(console_url), "system:selfrepair")
    frame = page.get_by_test_id("nv-mob-system-screen")
    expect(frame).to_be_visible(timeout=30_000)
    expect(frame.get_by_test_id("nv-sys-selfrepair")).to_be_visible(timeout=20_000)
    expect(frame.get_by_test_id("nv-sys-selfrepair-patches")).to_be_visible(timeout=20_000)
    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 2, f"the section is {overflow}px wider than the phone"
