"""What a person allowed, and which other sites a page may use: over HTTP, for a person and for an admin."""

from __future__ import annotations

import httpx
from fastapi import FastAPI

from primer.model.access import Access
from primer.model.page_artifact import NeedCollection, NeedEverything
from primer.model.workspace import Workspace
from tests._support.api_users import user_client
from tests.api.test_artifact_gate import (  # noqa: F401  (two are fixtures, used by name)
    People,
    _allowed_pass,
    _call,
    _refusal,
    app,
    people,
)

SALES = NeedCollection(id="sales")
SITES = "/v1/artifact_sites"
EMPTY = {"id": "artifact-sites", "scripts": [], "styles": [], "images": [], "fonts": [], "data": []}


async def test_a_person_sees_what_they_allowed_and_takes_it_back(app: FastAPI, people: People) -> None:
    page, token = await _allowed_pass(app, people.bob, SALES)

    listed = (await people.bob.get("/v1/artifact_permissions")).json()
    assert [(row["artifact_id"], row["title"], row["url"], [item["id"] for item in row["items"]]) for row in listed] == [
        (page.id, "Sales", "/a/sales", ["sales"]),
    ]
    assert (await people.ann.get("/v1/artifact_permissions")).json() == []
    assert (await _call(app, token, "GET", "/v1/collections/sales")).status_code == 200

    taken = await people.bob.delete(f"/v1/artifact_permissions/{page.id}")
    assert taken.status_code == 204, taken.text
    assert (await _call(app, token, "GET", "/v1/collections/sales")).status_code == 401
    assert (await people.bob.get("/v1/artifact_permissions")).json() == []
    again = await people.bob.delete(f"/v1/artifact_permissions/{page.id}")
    assert again.status_code == 204, again.text


async def test_a_token_neither_lists_nor_takes_back(app: FastAPI, people: People) -> None:
    made = await people.bob.post("/v1/auth/tokens", json={"name": "t", "scopes": []})
    assert made.status_code == 201, made.text
    for method, path in (("GET", "/v1/artifact_permissions"), ("DELETE", "/v1/artifact_permissions/page-1")):
        assert (await _call(app, made.json()["plaintext"], method, path)).status_code == 403


async def test_a_page_that_is_out_of_reach_keeps_its_name_to_itself(app: FastAPI, people: People) -> None:
    page, _ = await _allowed_pass(app, people.bob, SALES)
    rows = app.state.storage_provider.get_storage(Workspace)
    await rows.update((await rows.get("ws-1")).model_copy(update={"access": Access(owners=["ann"])}))

    listed = (await people.bob.get("/v1/artifact_permissions")).json()
    assert [(row["artifact_id"], row["title"], row["url"]) for row in listed] == [(page.id, None, None)]
    taken = await people.bob.delete(f"/v1/artifact_permissions/{page.id}")
    assert taken.status_code == 204, taken.text


async def test_only_an_admin_says_which_sites_pages_may_use(app: FastAPI, people: People) -> None:
    assert (await people.ann.get(SITES)).status_code == 403
    assert (await people.ann.put(SITES, json={})).status_code == 403

    boss = await user_client(app, "boss", "admin")
    try:
        assert (await boss.get(SITES)).json() == EMPTY
        put = await boss.put(SITES, json={"data": ["https://api.example.com"]})
        assert put.status_code == 200 and put.json()["data"] == ["https://api.example.com"], put.text
        put = await boss.put(SITES, json={"images": ["https://img.example.com"]})
        assert put.status_code == 200 and put.json()["images"] == ["https://img.example.com"], put.text
        got = (await boss.get(SITES)).json()
        assert (got["images"], got["data"]) == (["https://img.example.com"], []), "a list left out is emptied"

        for body in ({"data": ["http://api.example.com"]}, {"data": ["https://api.example.com/path"]}, {"sites": []}):
            assert (await boss.put(SITES, json=body)).status_code == 422, body
        assert (await boss.get(SITES)).json() == {**EMPTY, "images": ["https://img.example.com"]}, "a refused body changes nothing"
    finally:
        await boss.aclose()


async def test_no_page_reads_or_changes_either(app: FastAPI, people: People) -> None:
    page, token = await _allowed_pass(app, people.ann, NeedEverything())

    calls = [
        ("GET", "/v1/artifact_permissions", {}),
        ("DELETE", f"/v1/artifact_permissions/{page.id}", {}),
        ("GET", SITES, {}),
        ("PUT", SITES, {"json": {}}),
    ]
    for method, path, more in calls:
        assert _refusal(await _call(app, token, method, path, **more)) == (403, "not-allowed"), (method, path)
