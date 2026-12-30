"""The artifact pages routes over HTTP: the shell, the open answers, and the files behind a content address."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote, urljoin

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport

from primer.access.person import Person
from primer.api import _app_middleware
from primer.api._app_middleware import _GZipExceptMcp, _install_security_headers
from primer.api.registries import ProviderRegistry
from primer.artifacts.access import MISSING
from primer.artifacts.content import mint_content_token
from primer.artifacts.service import Artifacts
from primer.artifacts.source import from_stored_files
from primer.canvas.files import canvas_file_secret
from primer.model.access import Access
from primer.model.page_artifact import ARTIFACT_SITES_ID, ArtifactSites, PageArtifact
from primer.model.provider import SqliteConfig
from primer.model.user import User
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from primer.object_store.stored_files import StoredFiles
from primer.storage.sqlite import SqliteStorageProvider
from tests._support.api_users import user_client
from tests._support.app import create_test_app

SHELL = "<!doctype html><title>shell</title>"
INDEX = b"<!doctype html><h1>Sales</h1>"
ANN = Person("ann", "user")


def part_after(policy: str, name: str) -> str:
    """The sources one policy directive names."""
    for part in policy.split(";"):
        if part.strip().startswith(name):
            return part.strip()[len(name):].strip()
    raise AssertionError(f"the policy names no {name}")


class People(NamedTuple):
    """Ann owns the workspace, Bob may read it, Cat may change it, Eve may not, Rita has not been let in to primer yet,
    nobody is signed out.
    """

    ann: httpx.AsyncClient
    bob: httpx.AsyncClient
    cat: httpx.AsyncClient
    eve: httpx.AsyncClient
    rita: httpx.AsyncClient
    nobody: httpx.AsyncClient


@pytest.fixture
async def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FastAPI]:
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "artifact.html").write_text(SHELL, encoding="utf-8")
    monkeypatch.setattr(_app_middleware, "_resolve_console_dist_dir", lambda: tmp_path / "dist")
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "files.sqlite"))
    await sp.initialize()
    registry = ProviderRegistry(
        sp, llm_factory=lambda p: object(), embedder_factory=lambda p: object(),   # type: ignore[arg-type]
        cross_encoder_factory=lambda p: object(), toolset_factory=lambda t: object(),   # type: ignore[arg-type]
    )
    built = create_test_app(storage_provider=sp, provider_registry=registry)
    built.add_middleware(_GZipExceptMcp, minimum_size=1024)   # as create_app does, and so is the next
    _install_security_headers(built)
    await built.state.seed_artifact_default()
    await sp.get_storage(Workspace).create(Workspace(
        id="ws-1", template_id="t", provider_id="p", created_at=datetime.now(UTC), phase="running",
        runtime_meta=WorkspaceRuntimeMeta(url="ws://ws", token="t"),
        access=Access(owners=["ann"], grants={"bob": "read", "cat": "full"}),
    ))
    yield built
    await sp.aclose()


@pytest.fixture
async def people(app: FastAPI) -> AsyncIterator[People]:
    clients = [await user_client(app, uid) for uid in ("ann", "bob", "cat", "eve")]
    clients.append(await user_client(app, "rita", "restricted"))
    clients.append(httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test"))
    yield People(*clients)
    for client in clients:
        await client.aclose()


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def _put(app: FastAPI, files: dict[str, bytes], *, page_id: str | None = None) -> PageArtifact:
    stored = StoredFiles(app.state.storage_provider, app.state.object_store_registry)
    for path, data in files.items():
        await stored.write(ANN, "ws-1", f"site/{path}", _chunks(data))
    page_files, entry = await from_stored_files(stored, ANN, "ws-1", "site")
    artifacts = Artifacts(app.state.storage_provider)
    if page_id is None:
        return await artifacts.create(ANN, workspace_id="ws-1", files=page_files, entry=entry, title="Sales")
    return await artifacts.update_draft(ANN, page_id, files=page_files, entry=entry)


async def _published(app: FastAPI, files: dict[str, bytes]) -> PageArtifact:
    page = await _put(app, files)
    await Artifacts(app.state.storage_provider).publish(ANN, page.id)
    return await app.state.storage_provider.get_storage(PageArtifact).get(page.id)


async def _open(client: httpx.AsyncClient, slug: str = "sales") -> dict:
    got = await client.get(f"/a/_open/{slug}")
    assert (got.status_code, got.headers["cache-control"]) == (200, "no-store"), got.text
    return got.json()


async def _make_public(app: FastAPI, page: PageArtifact) -> None:
    storage = app.state.storage_provider.get_storage(PageArtifact)
    await storage.update(page.model_copy(update={"anonymous": True}))


async def test_a_page_opens_with_every_file_whatever_its_name(app: FastAPI, people: People) -> None:
    page = await _published(app, {
        "index.html": INDEX,
        "parts/more.html": b"<p>more</p>",
        "data/a b.json": b"a b",
        "data/ü #1.json": b"one",
        "data/50%.json": b"fifty",
    })
    opened = await _open(people.bob)
    assert opened["title"] == "Sales"
    assert (opened["version"], opened["author"], opened["viewer"], opened["level"]) == (1, "ann", "bob", "read")
    assert page.id == opened["id"]

    content_url = opened["content_url"]
    start = await people.bob.get(content_url)
    assert (start.status_code, start.content, start.headers["content-type"]) == (200, INDEX, "text/html; charset=utf-8")

    for href, want in (
        ("parts/more.html", b"<p>more</p>"),
        ("data/a%20b.json", b"a b"),
        ("data/%C3%BC%20%231.json", b"one"),
        ("data/50%25.json", b"fifty"),
        ("data%2F50%25.json", b"fifty"),
        ("../data/a%20b.json", b"a b"),
    ):
        base = urljoin(content_url, "parts/more.html") if href.startswith("../") else content_url
        got = await people.bob.get(urljoin(base, href))
        assert (got.status_code, got.content) == (200, want)

    gone = await people.bob.get(urljoin(content_url, "data/none.json"))
    assert gone.status_code == 404
    assert "Content-Security-Policy" in gone.headers


async def test_an_open_page_keeps_its_version(app: FastAPI, people: People) -> None:
    page = await _published(app, {"index.html": INDEX})
    first = await _open(people.bob)
    assert first["version"] == 1

    await _put(app, {"index.html": b"second"}, page_id=page.id)
    await Artifacts(app.state.storage_provider).publish(ANN, page.id)

    still = await people.bob.get(first["content_url"])
    assert (still.status_code, still.content) == (200, INDEX)
    second = await _open(people.bob)
    assert second["version"] == 2
    again = await people.bob.get(second["content_url"])
    assert again.content == b"second"


async def _unpublish(sp: SqliteStorageProvider, page: PageArtifact) -> None:
    await Artifacts(sp).unpublish(ANN, page.id)


async def _delete(sp: SqliteStorageProvider, page: PageArtifact) -> None:
    await Artifacts(sp).delete(ANN, page.id)


async def _take_bob_off_the_workspace(sp: SqliteStorageProvider, page: PageArtifact) -> None:
    workspaces = sp.get_storage(Workspace)
    await workspaces.update((await workspaces.get("ws-1")).model_copy(update={"access": Access(owners=["ann"])}))


async def _disable_bob(sp: SqliteStorageProvider, page: PageArtifact | None) -> None:
    users = sp.get_storage(User)
    await users.update((await users.get("bob")).model_copy(update={"disabled": True}))


async def _delete_bob(sp: SqliteStorageProvider, page: PageArtifact) -> None:
    await sp.get_storage(User).delete("bob")


async def _sign_bob_out_everywhere(sp: SqliteStorageProvider, page: PageArtifact) -> None:
    users = sp.get_storage(User)
    bob = await users.get("bob")
    await users.update(bob.model_copy(update={"session_epoch": bob.session_epoch + 1}))


@pytest.mark.parametrize(
    "change", [_unpublish, _delete, _take_bob_off_the_workspace, _disable_bob, _delete_bob, _sign_bob_out_everywhere],
)
async def test_a_file_is_refused_as_soon_as_the_page_or_the_viewer_is_taken_back(
    app: FastAPI, people: People, change: Callable[[SqliteStorageProvider, PageArtifact], Awaitable[None]],
) -> None:
    page = await _published(app, {"index.html": INDEX})
    opened = await _open(people.bob)
    start = await people.bob.get(opened["content_url"])
    assert (start.status_code, start.content) == (200, INDEX)

    await change(app.state.storage_provider, page)

    gone = await people.bob.get(opened["content_url"])
    assert (gone.status_code, gone.text) == (404, MISSING)
    # The frame shows it and the page can read it, and it can do nothing.
    assert gone.headers["x-frame-options"] == "SAMEORIGIN"
    assert gone.headers["access-control-allow-origin"] == "*"
    assert gone.headers["content-security-policy"].startswith("sandbox; default-src 'none'")


async def test_an_address_that_was_changed_opens_nothing(app: FastAPI, people: People) -> None:
    await _published(app, {"index.html": INDEX})
    token = (await _open(people.bob))["content_url"].split("/")[3]

    for other in (f"x{token}", token[:-3], "none", "%00"):
        gone = await people.bob.get(f"/a/_content/{other}/index.html")
        assert (gone.status_code, gone.text) == (404, MISSING)


@pytest.mark.parametrize(("wanted_as", "by", "status"), [
    ("iframe", "same-origin", 200),     # the shell's frame
    ("iframe", "cross-site", 200),      # a link in the page
    ("script", "cross-site", 200),      # the page itself: it has no origin
    ("empty", "cross-site", 200),
    ("document", "none", 404),          # a tab of its own
    ("document", "same-origin", 404),
    ("script", "same-origin", 404),     # a script of the console
])
async def test_a_file_is_for_its_frame_only(app: FastAPI, people: People, wanted_as: str, by: str, status: int) -> None:
    await _published(app, {"index.html": INDEX})
    opened = await _open(people.bob)

    got = await people.bob.get(opened["content_url"], headers={"sec-fetch-dest": wanted_as, "sec-fetch-site": by})

    assert got.status_code == status


async def test_a_draft_is_for_people_who_may_change_the_page(app: FastAPI, people: People) -> None:
    page = await _put(app, {"index.html": INDEX})
    opened = await _open(people.cat, f"_draft/{page.id}")
    assert opened["version"] is None
    assert opened["level"] == "full"
    draft = await people.cat.get(opened["content_url"])
    assert (draft.status_code, draft.content) == (200, INDEX)

    refused = await people.bob.get(f"/a/_open/_draft/{page.id}")
    assert refused.status_code == 403

    same = [
        await people.eve.get(f"/a/_open/_draft/{page.id}"),
        await people.bob.get(f"/a/_open/_draft/{page.id}-no-such"),
    ]
    assert {(one.status_code, one.json()["detail"]) for one in same} == {(404, MISSING)}

    for name in ("bob", "eve"):
        token = mint_content_token(canvas_file_secret(app.state), page_id=page.id, version=None, viewer=name)
        assert (await people.nobody.get(f"/a/_content/{token}/index.html")).status_code == 404

    unpublished = await people.bob.get("/a/_open/sales")
    assert (unpublished.status_code, unpublished.json()["detail"]) == (404, "This page is not published yet.")


async def test_a_visitor_without_a_session_is_sent_to_sign_in_and_learns_nothing(app: FastAPI, people: People) -> None:
    await _published(app, {"index.html": INDEX})
    for path in ("/a/sales", "/a/no-such-page", "/a/_draft/page-any"):
        sent = await people.nobody.get(path)
        assert (sent.status_code, sent.headers["cache-control"]) == (302, "no-store")
        assert sent.headers["location"].startswith("/console/?return_to=")
        assert quote(path, safe="") in sent.headers["location"]

    open_answers = [await people.nobody.get(f"/a/_open/{slug}") for slug in ("sales", "no-such-page")]
    assert all(one.status_code == 401 for one in open_answers)
    assert len({one.json()["detail"] for one in open_answers}) == 1


async def test_no_page_and_no_access_get_one_answer(app: FastAPI, people: People) -> None:
    await _published(app, {"index.html": INDEX})
    for client in (people.eve, people.rita):
        for slug in ("sales", "no-such-page"):
            gone = await client.get(f"/a/_open/{slug}")
            assert (gone.status_code, gone.json()["detail"]) == (404, MISSING)
        shell = await client.get("/a/sales")
        assert (shell.status_code, shell.text) == (200, SHELL)
        assert (await client.get("/a/no-such-page")).text == SHELL


async def test_a_public_page_opens_for_anybody(app: FastAPI, people: People) -> None:
    page = await _published(app, {"index.html": INDEX})
    await _make_public(app, page)

    shell = await people.nobody.get("/a/sales")
    assert (shell.status_code, shell.text) == (200, SHELL)
    opened = await _open(people.nobody)
    assert (opened["author"], opened["viewer"], opened["level"]) == (None, None, "read")
    assert (await people.nobody.get(opened["content_url"])).content == INDEX
    assert (await _open(people.rita))["level"] == "read"

    await Artifacts(app.state.storage_provider).unpublish(ANN, page.id)
    sent = await people.nobody.get("/a/sales")
    assert (sent.status_code, sent.headers["cache-control"]) == (302, "no-store")
    assert (await people.nobody.get(opened["content_url"])).status_code == 404


async def test_the_address_decides_not_the_cookie(app: FastAPI, people: People) -> None:
    await _published(app, {"index.html": INDEX})
    opened = await _open(people.ann)
    for client in (people.eve, people.nobody):
        assert (await client.get(opened["content_url"])).content == INDEX

    bob = await _open(people.bob)
    await _disable_bob(app.state.storage_provider, None)

    refused = await people.ann.get(bob["content_url"])
    assert (refused.status_code, refused.text) == (404, MISSING)


async def test_a_part_of_a_file_and_a_copy_that_is_still_good(app: FastAPI, people: People) -> None:
    await _published(app, {"index.html": b"a" * 5000, "film.mp4": b"v" * 5000})
    opened = await _open(people.bob)
    url = urljoin(opened["content_url"], "film.mp4")

    part = await people.bob.get(url, headers={"range": "bytes=0-9"})
    assert (part.status_code, len(part.content), part.headers["content-range"]) == (206, 10, "bytes 0-9/5000")

    kept = await people.bob.get(url, headers={"if-none-match": part.headers["etag"]})
    assert kept.status_code == 304

    plain = await people.bob.get(urljoin(opened["content_url"], "index.html"), headers={"accept-encoding": "gzip"})
    assert "content-encoding" not in plain.headers
    assert plain.headers["content-length"] == "5000"


async def test_the_page_is_sealed_and_the_shell_cannot_be_framed(app: FastAPI, people: People) -> None:
    await _published(app, {"index.html": INDEX})
    opened = await _open(people.bob)
    token = opened["content_url"].split("/")[3]

    page_headers = await people.bob.get(opened["content_url"])
    policy = page_headers.headers["content-security-policy"]
    assert "sandbox" in policy
    assert f"test/a/_content/{token}/" in part_after(policy, "connect-src")
    assert f'"https://test/a/_content/{token}/*"' in page_headers.headers["connection-allowlist"]
    assert page_headers.headers["x-frame-options"] == "SAMEORIGIN"
    assert page_headers.headers["access-control-allow-origin"] == "*"
    assert page_headers.headers["referrer-policy"] == "no-referrer"

    shell = await people.ann.get("/a/sales")
    shell_policy = shell.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in shell_policy
    assert "test/a/_content/" in part_after(shell_policy, "frame-src")
    assert part_after(shell_policy, "script-src") == "test/console/", "a file of a page is no script of the shell"
    assert shell.headers["x-frame-options"] == "DENY"


async def test_behind_a_proxy_the_policy_names_the_public_address_too(app: FastAPI, people: People) -> None:
    await _published(app, {"index.html": INDEX})
    opened = await _open(people.bob)
    token = opened["content_url"].split("/")[3]
    app.state.config = app.state.config.model_copy(update={"public_url": "https://primer.example.com"})

    page_policy = (await people.bob.get(opened["content_url"])).headers["content-security-policy"]
    connect = part_after(page_policy, "connect-src")
    assert f"test/a/_content/{token}/" in connect
    assert "primer.example.com/a/_content/" in connect
    shell_policy = (await people.ann.get("/a/sales")).headers["content-security-policy"]
    frame = part_after(shell_policy, "frame-src")
    assert "test/a/_content/" in frame
    assert "primer.example.com/a/_content/" in frame


async def test_a_site_an_admin_added_reaches_the_policy(app: FastAPI, people: People) -> None:
    await _published(app, {"index.html": INDEX})
    await app.state.storage_provider.get_storage(ArtifactSites).create(
        ArtifactSites(id=ARTIFACT_SITES_ID, data=["https://data.example.com"])
    )
    opened = await _open(people.bob)
    policy = (await people.bob.get(opened["content_url"])).headers["content-security-policy"]
    assert "data.example.com" in part_after(policy, "connect-src")


async def test_the_script_pages_load_is_open_to_every_origin(people: People) -> None:
    got = await people.nobody.get("/a/_client/primer.js")
    assert got.status_code == 200
    assert got.headers["content-type"].startswith("text/javascript")
    assert got.headers["access-control-allow-origin"] == "*"


async def test_without_a_built_console_the_shell_says_so(
    app: FastAPI, people: People, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_app_middleware, "_resolve_console_dist_dir", lambda: tmp_path / "nowhere")
    assert (await people.ann.get("/a/sales")).status_code == 503


async def test_with_sign_in_switched_off_a_page_opens(app: FastAPI, people: People) -> None:
    await _published(app, {"index.html": INDEX})
    app.state.config = app.state.config.model_copy(update={"auth": app.state.config.auth.model_copy(update={"enabled": False})})

    assert (await people.nobody.get("/a/sales")).text == SHELL
    opened = await _open(people.nobody)
    assert (await people.nobody.get(opened["content_url"])).content == INDEX
