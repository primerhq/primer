"""The pages over HTTP: the whole way of one, refusals in the same words as the tools, sharing, and going public."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, NamedTuple

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport

from primer.api.routers import artifacts
from primer.artifacts.access import MISSING
from primer.auth.api_tokens import extract_prefix, hash_token, mint_plaintext
from primer.model.access import Access
from primer.model.api_token import ApiToken
from primer.model.page_artifact import NeedEverything
from primer.model.principal import PrincipalRef
from primer.model.provider import Toolset, ToolsetProviderType
from primer.model.workspace import Workspace
from primer.model.yield_ import ToolContext
from tests._support.api_users import user_client
from tests.api.test_artifact_gate import (  # noqa: F401  (two are fixtures, used by name)
    People,
    _allowed_pass,
    _call,
    _refusal,
    app,
    people,
)

PAGES = "/v1/artifacts"
SITE = {"source": "stored", "path": "site"}
SALES = {"workspace_id": "ws-1", "title": "Sales", **SITE}
CONFIRM = {"decision": "confirm"}


class Folks(NamedTuple):
    """Ann owns the workspace, cat may change it, bob may read it. Eve has no access, and nobody is not signed in."""

    ann: httpx.AsyncClient
    bob: httpx.AsyncClient
    cat: httpx.AsyncClient
    eve: httpx.AsyncClient
    nobody: httpx.AsyncClient


@pytest.fixture
async def folks(app: FastAPI, people: People) -> AsyncIterator[Folks]:  # noqa: F811
    rows = app.state.storage_provider.get_storage(Workspace)
    shared = Access(owners=["ann"], grants={"bob": "read", "cat": "full"})
    await rows.update((await rows.get("ws-1")).model_copy(update={"access": shared}))
    cat = await user_client(app, "cat")
    nobody = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    stored = await people.ann.put("/v1/workspaces/ws-1/stored_files/content?path=site/index.html", content=b"<h1>Sales</h1>")
    assert stored.status_code < 300, stored.text
    yield Folks(people.ann, people.bob, cat, people.eve, nobody)
    await cat.aclose()
    await nobody.aclose()


async def _made(folks: Folks, *, published: bool = False) -> str:
    """The id of ann's page, which lives at ``/a/sales``."""
    made = await folks.ann.post(PAGES, json=SALES)
    assert (made.status_code, made.json()["slug"]) == (201, "sales"), made.text
    page = made.json()["id"]
    if published:
        assert (await folks.ann.post(f"{PAGES}/{page}/publish")).status_code == 200
    return page


async def _opens(client: httpx.AsyncClient) -> int:
    """What the shell is answered when this person goes to ``/a/sales``."""
    return (await client.get("/a/_open/sales")).status_code


async def _show(folks: Folks, page: str, visibility: str) -> dict[str, Any]:
    got = await folks.ann.put(f"{PAGES}/{page}/visibility", json={"visibility": visibility})
    assert got.status_code == 200, got.text
    return got.json()


async def _tool(app: FastAPI, who: str, tool: str, arguments: dict[str, Any]) -> tuple[bool, dict[str, Any]]:  # noqa: F811
    """One call of the ``artifacts`` toolset as a run of this person makes it: whether it failed, and its answer."""
    tools = await app.state.provider_registry.get_toolset("artifacts")
    person = PrincipalRef(type="user", id=who, display=who, role="user", source="local")
    ctx = ToolContext(tool_call_id="call-1", session_id="s-1", workspace_id="ws-1", initiated_by=person)
    result = await tools.call(tool_name=tool, arguments=arguments, ctx=ctx)
    return result.is_error, json.loads(result.output)


async def test_the_whole_way_of_a_page(folks: Folks) -> None:
    made = await folks.ann.post(PAGES, json=SALES)
    assert made.status_code == 201, made.text
    page = made.json()["id"]
    assert (made.json()["url"], made.json()["preview_url"]) == (None, f"/a/_draft/{page}")
    one = f"{PAGES}/{page}"

    changed = await folks.ann.patch(one, json={"title": "May", "slug": "may"})
    assert (changed.status_code, changed.json()["title"], changed.json()["slug"]) == (200, "May", "may")
    assert (await folks.ann.put(f"{one}/draft", json=SITE)).status_code == 200
    published = await folks.ann.post(f"{one}/publish")
    assert (published.status_code, published.json()["url"], published.json()["live"]) == (200, "/a/may", 1)
    assert (await folks.ann.patch(one, json={"slug": "june"})).status_code == 400, "an address is kept once it was published"
    assert (await folks.ann.patch(one, json={"description": "May\u202e"})).status_code == 400
    assert (await folks.ann.patch(one, json={"description": " Per region "})).json()["description"] == "Per region"

    [version] = (await folks.ann.get(f"{one}/versions")).json()
    assert (version["number"], version["live"], version["files"], version["published_by"]) == (1, True, 1, "ann")
    assert (await folks.bob.get(f"{one}/versions")).status_code == 403
    assert (await folks.ann.post(f"{one}/unpublish")).json()["live"] is None
    assert (await folks.ann.post(f"{one}/activate", json={"number": 1})).json()["live"] == 1

    listed = (await folks.ann.get(PAGES, params={"workspace_id": "ws-1"})).json()
    assert [row["id"] for row in listed["items"]] == [page]
    assert (await folks.ann.delete(one)).status_code == 204
    assert (await folks.ann.get(one)).status_code == 404


async def test_a_body_that_is_wrong_makes_no_page(folks: Folks) -> None:
    await _made(folks)

    taken = await folks.ann.post(PAGES, json={**SALES, "slug": "sales"})
    assert (taken.status_code, taken.json()["detail"]) == (409, "The address 'sales' is taken.")
    assert (await folks.ann.post(PAGES, json={**SALES, "colour": "red"})).status_code == 422
    many = [{"kind": "agent", "id": f"a-{n}"} for n in range(51)]
    assert (await folks.ann.post(PAGES, json={**SALES, "needs": many})).status_code == 422
    assert (await folks.nobody.post(PAGES, json=SALES)).status_code == 401
    assert len((await folks.ann.get(PAGES)).json()["items"]) == 1


@pytest.mark.parametrize(
    ("who", "tool", "method", "path", "body", "status"),
    [
        ("ann", "create_artifact", "POST", "", {**SALES, "path": "nowhere"}, 404),
        ("bob", "create_artifact", "POST", "", SALES, 403),
        ("bob", "update_draft", "PUT", "/{page}/draft", SITE, 403),
        ("bob", "publish_artifact", "POST", "/{page}/publish", {}, 403),
        ("bob", "unpublish_artifact", "POST", "/{page}/unpublish", {}, 403),
        ("ann", "activate_version", "POST", "/{page}/activate", {"number": 9}, 404),
        ("ann", "create_artifact", "POST", "", {**SALES, "description": "two\nlines"}, 400),
        ("ann", "create_artifact", "POST", "", {**SALES, "description": "x" * 501}, 400),
        ("cat", "set_artifact_access", "PUT", "/{page}/visibility", {"visibility": "public"}, 403),
        ("cat", "delete_artifact", "DELETE", "/{page}", {}, 403),
        ("eve", "get_artifact", "GET", "/{page}", {}, 404),
    ],
)
async def test_the_api_and_the_tool_refuse_with_the_same_words(
    app: FastAPI, folks: Folks, who: str, tool: str, method: str, path: str, body: dict[str, Any], status: int,  # noqa: F811
) -> None:
    page = await _made(folks)

    refused = await getattr(folks, who).request(method, PAGES + path.format(page=page), json=body)
    failed, answer = await _tool(app, who, tool, {**body, **({"artifact_id": page} if path else {})})

    assert (refused.status_code, failed) == (status, True), refused.text
    assert answer["message"] == refused.json()["detail"]


async def test_sharing_is_the_owners_alone(folks: Folks) -> None:
    page = await _made(folks, published=True)
    sharing = f"{PAGES}/{page}/access"
    with_eve = {"owners": ["ann"], "grants": {"eve": "read"}, "public": False}

    for refused in (await folks.bob.get(sharing), await folks.cat.get(sharing), await folks.cat.put(sharing, json=with_eve)):
        assert refused.status_code == 403
    for refused in (await folks.eve.get(sharing), await folks.eve.put(sharing, json=with_eve)):
        assert (refused.status_code, refused.json()["detail"]) == (404, MISSING)
    assert await _opens(folks.eve) == 404

    rev = (await folks.ann.get(sharing)).json()["rev"]
    written = await folks.ann.put(sharing, json={**with_eve, "rev": rev})
    assert written.status_code == 200, written.text
    assert await _opens(folks.eve) == 200
    assert (await folks.ann.put(sharing, json={**with_eve, "rev": rev})).status_code == 409
    assert (await folks.ann.put(sharing, json={"owners": []})).status_code == 422


async def test_a_page_opens_to_everybody_signed_in_and_closes_again(folks: Folks) -> None:
    page = await _made(folks, published=True)
    assert await _opens(folks.eve) == 404

    assert (await _show(folks, page, "authenticated"))["visibility"] == "authenticated"
    assert (await _opens(folks.eve), await _opens(folks.nobody)) == (200, 401)

    assert (await _show(folks, page, "restricted"))["visibility"] == "restricted"
    assert (await _opens(folks.eve), await _opens(folks.bob)) == (404, 200)


async def test_a_page_goes_public_once_its_owner_says_yes(folks: Folks) -> None:
    page = await _made(folks, published=True)
    answer = f"{PAGES}/{page}/public"

    asked = await _show(folks, page, "public")
    assert (asked["visibility"], asked["asks_public"]["by"]) == ("restricted", "ann")
    assert await _opens(folks.nobody) == 401

    no = await folks.ann.post(answer, json={"decision": "refuse"})
    assert (no.status_code, no.json()["asks_public"], no.json()["visibility"]) == (200, None, "restricted")
    assert (await folks.ann.post(answer, json=CONFIRM)).status_code == 409, "nobody asks any more"
    assert await _opens(folks.nobody) == 401

    await _show(folks, page, "public")
    yes = await folks.ann.post(answer, json=CONFIRM)
    assert (yes.status_code, yes.json()["asks_public"], yes.json()["visibility"]) == (200, None, "public")
    assert (await _opens(folks.nobody), await _opens(folks.eve)) == (200, 200)

    await folks.ann.put(f"{PAGES}/{page}/draft", json=SITE)
    assert (await folks.ann.post(f"{PAGES}/{page}/publish")).json()["visibility"] == "public"
    assert await _opens(folks.nobody) == 200


@pytest.mark.parametrize("how", ["visibility", "sharing"])
async def test_a_page_taken_off_the_internet_has_to_ask_again(folks: Folks, how: str) -> None:
    page = await _made(folks, published=True)
    await _show(folks, page, "public")
    await folks.ann.post(f"{PAGES}/{page}/public", json=CONFIRM)
    assert await _opens(folks.nobody) == 200

    if how == "visibility":
        await _show(folks, page, "authenticated")
    else:
        closed = await folks.ann.put(f"{PAGES}/{page}/access", json={"owners": ["ann"], "public": False})
        assert closed.status_code == 200, closed.text
        assert await _opens(folks.eve) == 404
        # Opened again for everybody signed in, it is not back on the internet.
        await folks.ann.put(f"{PAGES}/{page}/access", json={"owners": ["ann"], "public": True})
    assert (await _opens(folks.nobody), await _opens(folks.eve)) == (401, 200)

    again = await _show(folks, page, "public")
    assert (again["visibility"], again["asks_public"]["by"]) == ("authenticated", "ann")
    assert await _opens(folks.nobody) == 401


async def test_sharing_with_one_more_person_leaves_the_question_open(folks: Folks) -> None:
    page = await _made(folks, published=True)
    await _show(folks, page, "public")

    with_eve = {"owners": ["ann"], "grants": {"eve": "read"}, "public": False}
    assert (await folks.ann.put(f"{PAGES}/{page}/access", json=with_eve)).status_code == 200
    shown = (await folks.ann.get(f"{PAGES}/{page}")).json()
    assert (shown["visibility"], shown["asks_public"]["by"]) == ("restricted", "ann")

    # Taken from everybody signed in, it does not go to everybody else either.
    await folks.ann.put(f"{PAGES}/{page}/access", json={**with_eve, "public": True})
    await folks.ann.put(f"{PAGES}/{page}/access", json=with_eve)
    assert (await folks.ann.get(f"{PAGES}/{page}")).json()["asks_public"] is None


async def test_a_yes_while_the_sharing_is_saved_does_not_outlive_it(folks: Folks, monkeypatch: pytest.MonkeyPatch) -> None:
    """The yes comes from another window after this save has read the page: taken from everybody signed in, it is taken from everybody."""
    page = await _made(folks, published=True)
    await _show(folks, page, "public")
    read = artifacts.require_page

    async def and_then_a_yes(*args: Any) -> Any:
        found = await read(*args)
        monkeypatch.setattr(artifacts, "require_page", read)
        assert (await folks.ann.post(f"{PAGES}/{page}/public", json=CONFIRM)).status_code == 200
        return found

    monkeypatch.setattr(artifacts, "require_page", and_then_a_yes)
    assert (await folks.ann.put(f"{PAGES}/{page}/access", json={"owners": ["ann"], "public": False})).status_code == 200
    assert (await _opens(folks.nobody), await _opens(folks.eve)) == (401, 404)


async def test_an_old_toolset_of_that_name_hides_none_of_the_tools(app: FastAPI, folks: Folks) -> None:  # noqa: F811
    old = Toolset(id="artifacts", provider=ToolsetProviderType.INTERNAL, access=Access(owners=["ann"]))
    await app.state.storage_provider.get_storage(Toolset).create(old)
    assert (await folks.eve.get("/v1/toolsets/artifacts/tools")).status_code == 200


async def test_only_an_owner_in_person_says_yes(app: FastAPI, folks: Folks) -> None:  # noqa: F811
    page = await _made(folks, published=True)
    answer = f"{PAGES}/{page}/public"
    await _show(folks, page, "public")
    plaintext = mint_plaintext()
    await app.state.storage_provider.get_storage(ApiToken).create(ApiToken(
        id="tok-1", user_id="ann", name="t", token_hash=hash_token(plaintext), prefix=extract_prefix(plaintext),
        scopes=[], created_at=datetime.now(UTC),
    ))

    assert (await folks.cat.post(answer, json=CONFIRM)).status_code == 403
    assert (await folks.eve.post(answer, json=CONFIRM)).status_code == 404
    assert (await folks.nobody.post(answer, json=CONFIRM)).status_code == 401
    assert (await _call(app, plaintext, "POST", answer, json=CONFIRM)).status_code == 403, "an API token is not the owner"
    elsewhere = await folks.ann.post(answer, headers={"Sec-Fetch-Site": "cross-site"}, json=CONFIRM)
    assert elsewhere.status_code == 403, "another site is not the console"

    shown = (await folks.ann.get(f"{PAGES}/{page}")).json()
    assert (shown["visibility"], shown["asks_public"]["by"]) == ("restricted", "ann")
    assert await _opens(folks.nobody) == 401


async def test_without_sign_in_the_console_says_yes_and_a_page_cannot(app: FastAPI, folks: Folks) -> None:  # noqa: F811
    page = await _made(folks, published=True)
    answer = f"{PAGES}/{page}/public"
    app.state.config.auth.enabled = False
    asked = await folks.nobody.put(f"{PAGES}/{page}/visibility", json={"visibility": "public"})
    assert (asked.status_code, asked.json()["visibility"]) == (200, "restricted"), asked.text
    _, token = await _allowed_pass(app, folks.nobody, NeedEverything())

    assert _refusal(await _call(app, token, "POST", answer, json=CONFIRM)) == (403, "not-allowed")
    yes = await folks.nobody.post(answer, json=CONFIRM)
    assert (yes.status_code, yes.json()["visibility"]) == (200, "public"), yes.text


async def test_a_page_reads_other_pages_and_changes_none(app: FastAPI, folks: Folks) -> None:  # noqa: F811
    page = await _made(folks, published=True)
    await _show(folks, page, "public")
    before = (await folks.ann.get(f"{PAGES}/{page}")).json()
    _, token = await _allowed_pass(app, folks.ann, NeedEverything())

    assert (await _call(app, token, "GET", PAGES)).status_code == 200
    assert (await _call(app, token, "GET", f"{PAGES}/{page}")).status_code == 200
    for method, path, body in (
        ("POST", "", SALES), ("PATCH", f"/{page}", {"title": "Mine"}), ("DELETE", f"/{page}", None), ("PUT", f"/{page}/draft", SITE),
        ("POST", f"/{page}/publish", None), ("POST", f"/{page}/unpublish", None), ("POST", f"/{page}/activate", {"number": 1}),
        ("PUT", f"/{page}/visibility", {"visibility": "authenticated"}), ("PUT", f"/{page}/access", {"owners": ["ann"], "public": True}),
        ("POST", f"/{page}/public", CONFIRM),
    ):
        assert _refusal(await _call(app, token, method, PAGES + path, json=body)) == (403, "not-allowed"), (method, path)
    assert (await folks.ann.get(f"{PAGES}/{page}")).json() == before


async def test_a_session_shows_the_pages_it_asked_to_make_public(app: FastAPI, folks: Folks) -> None:  # noqa: F811
    page = await _made(folks)
    failed, asked = await _tool(app, "ann", "set_artifact_access", {"artifact_id": page, "visibility": "public"})
    assert (failed, asked["asks_public"]["session_id"]) == (False, "s-1")

    async def waiting(session: str, who: httpx.AsyncClient = folks.ann) -> list[str]:
        return [row["id"] for row in (await who.get(PAGES, params={"asked_in": session})).json()["items"]]

    assert (await waiting("s-1"), await waiting("s-2")) == ([page], [])
    assert (await waiting("s-1", folks.cat), await waiting("s-1", folks.bob)) == ([page], []), "it is for who may change the page"
    await folks.ann.post(f"{PAGES}/{page}/public", json={"decision": "refuse"})
    assert await waiting("s-1") == []
