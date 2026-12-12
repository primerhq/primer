"""UI E2E: a workspace's purpose and Kept marker are set at creation and edited in the console.

Workspaces-as-pets design 3.2: a workspace carries its purpose and its kept-or-throwaway
retention marker. This journey drives both console surfaces that write them, over the live
console (auth disabled, as the CI ui-e2e job runs it):

1. The create-workspace overlay (``NV_CreateWorkspaceOverlay``) takes an optional purpose and a
   Kept checkbox; creating with both stores them, and the rail row shows the Kept pill
   (``nv-rail-ws-kept:<id>``).
2. The workspace Config tab (``WS_ConfigTab``) shows the purpose and a Kept or Throwaway
   marker; its Edit button opens ``WS_WorkspaceDetailsModal`` (purpose textarea, Kept
   checkbox, one ``PATCH /v1/workspaces/{id}``), and saving shows the new purpose. Both the
   pill and the stored row are confirmed through ``GET /v1/workspaces/{id}``.

The selectors are the ones the components really render (read from ``nv-overlays.jsx``,
``nv-rail.jsx`` and ``workspaces.jsx``); no ``data-testid`` had to be added. A local provider
and template are seeded over REST so the overlay has a Local template to pick, as
``tests/ui_e2e/test_new_workspace_dialog_journey.py`` does. No model is needed (no session
runs), so the mock LLM fixture is not used.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.ui_e2e._shell_helpers import default_wid, open_overlay

pytestmark = pytest.mark.ui_e2e


def _post(base_url: str, path: str, body: dict) -> None:
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.post(path, json=body)
        assert r.status_code == 201, r.text


def _cleanup(base_url: str, paths: list[str]) -> None:
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        for path in paths:
            try:
                c.delete(path)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass


def _row(base_url: str, wid: str) -> dict:
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.get(f"/v1/workspaces/{wid}")
        assert r.status_code == 200, r.text
        return r.json()


@pytest.mark.timeout(240)
def test_a_workspace_purpose_and_kept_are_set_and_edited(
    page: Page, base_url: str, console_url: str, unique_suffix: str, tmp_path,
) -> None:
    provider_id = f"wsp-prov-{unique_suffix}"
    template_id = f"wsp-tpl-{unique_suffix}"
    wid = f"wsp-{unique_suffix}"
    name = f"wsp space {unique_suffix}"
    purpose = f"Builds the quarterly invoice digest {unique_suffix}."
    new_purpose = f"Builds the monthly invoice digest {unique_suffix} and the year-end summary."
    created: str | None = None
    _post(base_url, "/v1/workspace_providers", {
        "id": provider_id, "provider": "local", "config": {"kind": "local", "root_path": str(tmp_path)},
    })
    _post(base_url, "/v1/workspace_templates", {
        "id": template_id, "description": "wsp local", "provider_id": provider_id, "backend": {"kind": "local"},
    })
    try:
        # 1) Create through the console overlay with a purpose and Kept checked.
        open_overlay(page, console_url, default_wid(console_url), "new-workspace")
        dialog = page.get_by_test_id("nv-overlay:new-workspace")
        expect(dialog.get_by_test_id("nv-nw-template")).to_be_visible(timeout=20_000)
        dialog.get_by_test_id("nv-nw-template").click()
        dialog.get_by_test_id("nv-nw-template:search").fill(template_id)
        dialog.get_by_test_id(f"nv-nw-template:{template_id}").click()
        dialog.get_by_test_id("nv-nw-name").fill(name)
        dialog.get_by_test_id("nv-nw-id").fill(wid)
        dialog.get_by_test_id("nv-nw-purpose").fill(purpose)
        dialog.get_by_test_id("nv-nw-kept").check()
        dialog.get_by_test_id("nv-nw-create").click()

        # The console enters the new workspace; the overlay closes.
        page.wait_for_url(f"{console_url}#/w/{wid}", timeout=30_000)
        created = wid
        expect(dialog).not_to_be_visible(timeout=10_000)

        # The rail row carries the Kept pill.
        expect(page.get_by_test_id(f"nv-rail-ws:{wid}")).to_be_visible(timeout=15_000)
        expect(page.get_by_test_id(f"nv-rail-ws-kept:{wid}")).to_be_visible(timeout=15_000)

        # Stored: the purpose and the kept marker.
        row = _row(base_url, wid)
        assert row["purpose"] == purpose, row
        assert row["retention"] == "kept", row

        # 2) Open its Config tab, edit the purpose through the modal, save.
        page.evaluate("(h) => { window.location.hash = h; }", f"#/w/{wid}?overlay=workspaces:config:{wid}")
        expect(page.get_by_test_id("nv-overlay:workspaces")).to_be_visible(timeout=20_000)
        expect(page.get_by_test_id("ws-config-purpose")).to_be_visible(timeout=15_000)
        expect(page.get_by_test_id("ws-config-purpose")).to_contain_text(purpose)
        expect(page.get_by_test_id("ws-config-retention")).to_have_text("Kept")

        page.get_by_test_id("ws-config-edit-details").click()
        purpose_field = page.get_by_test_id("ws-details-purpose")
        expect(purpose_field).to_be_visible(timeout=10_000)
        expect(purpose_field).to_have_value(purpose)
        expect(page.get_by_test_id("ws-details-kept")).to_be_checked()
        purpose_field.fill(new_purpose)
        page.get_by_test_id("ws-details-save").click()

        # The modal closes and the Config tab shows the new purpose.
        expect(purpose_field).to_have_count(0, timeout=15_000)
        expect(page.get_by_test_id("ws-config-purpose")).to_contain_text(new_purpose, timeout=15_000)

        # Stored: the new purpose, the retention still kept.
        row = _row(base_url, wid)
        assert row["purpose"] == new_purpose, row
        assert row["retention"] == "kept", row
    finally:
        _cleanup(base_url, ([f"/v1/workspaces/{created}"] if created else [])
                 + [f"/v1/workspace_templates/{template_id}", f"/v1/workspace_providers/{provider_id}"])