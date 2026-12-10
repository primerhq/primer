"""Journey: the console picks a secret for a credential field (secret references, Task 5).

A web search provider's api_key gets the "Use a secret" switch: the picker lists the secrets the
person may use, a pick writes ${secret:NAME} into the field (the chip says so), and a save that the
server refuses with the 422 secret_not_usable refusal is said under the field, on the field the
refusal names. The Secrets page lists the rows that reference each secret (the server's own
person-scoped read). The refusal is answered by the test: on this branch the write-time reference
check lives in a parallel task, so a real save of a reference is a plain write.

The form is the web search register overlay (the class the providers catalog navigates to; web
fetch has no catalog class of its own) with the tavily kind, which carries the api_key credential.
"""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.ui_e2e._studio_helpers import open_provider_catalog

REFUSAL = {
    "type": "/errors/secret-not-usable",
    "title": "Validation Error",
    "status": 422,
    "extensions": {
        "code": "secret_not_usable",
        "errors": [{"loc": ["body", "config", "api_key"], "msg": "you may not use the secret named in the field"}],
    },
}


@pytest.fixture
def journey_secret(base_url: str) -> tuple[str, str]:
    """A real secret the picker can list, with a planted dummy value. Yields (name, id)."""
    name = "journeykey" + uuid.uuid4().hex[:12]
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.post("/v1/secrets", json={"name": name, "description": "planted for the journey", "value": "planted-dummy"})
        assert r.status_code == 201, r.text
        row = r.json()
        assert row["name"] == name
    yield name, row["id"]
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        # The CRUD delete keys on the row id, not the name (the name is the
        # reference identity, not the address).
        c.delete(f"/v1/secrets/{row['id']}")


def _open_tavily_form(page: Page, console_url: str, provider_id: str) -> None:
    """The web search register overlay, kind tavily, with its one credential field (api_key)."""
    open_provider_catalog(page, console_url, cls="web_search")
    page.click('[data-testid="pc-register-open"]')
    overlay = page.get_by_test_id("pc-register")
    overlay.wait_for(state="visible", timeout=15_000)
    overlay.locator('[data-testid="pc-field:type"]').select_option("tavily")
    expect(overlay.get_by_test_id("pc-field:api_key")).to_be_visible(timeout=15_000)
    overlay.get_by_test_id("pc-field:id").fill(provider_id)


@pytest.mark.ui_e2e
@pytest.mark.timeout(180)
def test_the_picker_writes_the_reference_and_the_secrets_page_lists_the_row(
    page: Page, base_url: str, console_url: str, journey_secret: tuple[str, str], unique_suffix: str,
) -> None:
    name, secret_id = journey_secret
    provider_id = f"sref-ws-{unique_suffix}"
    try:
        _open_tavily_form(page, console_url, provider_id)
        field = page.get_by_test_id("pc-register")

        # The switch, then the picker of the secrets the person may use.
        expect(field.get_by_test_id("pc-field:api_key-use-secret")).to_be_visible()
        field.get_by_test_id("pc-field:api_key-use-secret").click()
        option = field.get_by_test_id(f"pc-field:api_key-picker-{name}")
        expect(option).to_be_visible(timeout=10_000)
        option.click()

        # The chip names the secret; the value input is gone.
        chip = field.get_by_test_id("pc-field:api_key-chip")
        expect(chip).to_contain_text(f"secret: {name}")
        expect(field.get_by_test_id("pc-field:api_key")).to_have_count(0)

        field.get_by_test_id("provider-form-save").click()
        # Wait for the close: the form closes only once the save has landed
        # (a refused save keeps it open with the refusal under the field), so
        # this is the wait for the save, and the GET below must not race the
        # POST (it 404s against the not-yet-committed id).
        expect(field).to_be_hidden(timeout=10_000)
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            r = c.get(f"/v1/web_search_providers/{provider_id}")
            assert r.status_code == 200, r.text
            assert r.json()["config"]["api_key"] == f"${{secret:{name}}}"
        close = page.get_by_test_id("nv-overlay-close")
        expect(close).to_have_count(1, timeout=10_000)  # the catalog overlay under the form is still open
        close.click()
        expect(page.get_by_test_id("nv-overlay-scrim")).to_have_count(0, timeout=10_000)

        # The Secrets page lists the row that references the secret (the server's scoped read).
        # The navigation is the UI's own: the shell owns the URL hash, so a direct assignment races it.
        page.get_by_test_id("nv-go-platform").click()
        row = page.get_by_test_id("nv-plat-row:secrets")
        expect(row).to_be_visible(timeout=10_000)
        row.click()
        expect(page.get_by_test_id("nv-plat-page:secrets")).to_be_visible(timeout=20_000)
        card = page.get_by_test_id(f"pk-card:{secret_id}")
        expect(card).to_be_visible(timeout=20_000)
        page.get_by_test_id(f"pk-card-open:{secret_id}").click()
        # The edit form's inputs ride the console's full-width form language: each fills the dialog
        # body's content width (the shrink-wrapped ~320px column of the screenshot is gone).
        dialog = page.locator(".modal")
        expect(dialog).to_have_count(1, timeout=10_000)
        body_box = dialog.locator(".modal-b").bounding_box()
        for selector in ("#sec-description", "#sec-value"):
            box = dialog.locator(selector).bounding_box()
            assert box["width"] == pytest.approx(body_box["width"] - 32, abs=2), f"{selector} fills the body's content width"
        refs = page.get_by_test_id("sec-refs-list")
        expect(refs).to_be_visible(timeout=10_000)
        expect(page.get_by_test_id("sec-ref-web_search_providers")).to_contain_text("config.api_key")
    finally:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            c.delete(f"/v1/web_search_providers/{provider_id}")


@pytest.mark.ui_e2e
@pytest.mark.timeout(180)
def test_a_refused_secret_reference_is_said_under_the_field_that_was_refused(
    page: Page, console_url: str, journey_secret: tuple[str, str], unique_suffix: str,
) -> None:
    name, _secret_id = journey_secret
    provider_id = f"sref-ws-{unique_suffix}"
    attempts: list[str] = []

    def refuse(route) -> None:
        attempts.append(route.request.method + " " + route.request.url.split("/v1/", 1)[1])
        route.fulfill(status=422, content_type="application/problem+json", body=json.dumps(REFUSAL))

    # The glob must also match the bare plural (the POST the form makes); "*/**" needs a segment after it.
    page.route("**/v1/web_search_providers*", lambda route: refuse(route) if route.request.method == "POST" else route.continue_())
    try:
        _open_tavily_form(page, console_url, provider_id)
        field = page.get_by_test_id("pc-register")
        field.get_by_test_id("pc-field:api_key-use-secret").click()
        field.get_by_test_id(f"pc-field:api_key-picker-{name}").click()
        expect(field.get_by_test_id("pc-field:api_key-chip")).to_contain_text(f"secret: {name}")

        field.get_by_test_id("provider-form-save").click()

        # The refusal is said under the field it names, and on the line the overlay owns.
        expect(field.get_by_test_id("pc-field:api_key-error")).to_contain_text("you may not use the secret", timeout=10_000)
        expect(field.get_by_test_id("pc-register-error")).to_be_visible()
        assert any(a.startswith("POST web_search_providers") for a in attempts), "the save was attempted and refused"

        # The next attempt starts clean: the stale message goes while it runs.
        field.get_by_test_id("provider-form-save").click()
        expect(field.get_by_test_id("pc-field:api_key-error")).to_contain_text("you may not use the secret", timeout=10_000)
    finally:
        page.unroute("**/v1/web_search_providers*")
