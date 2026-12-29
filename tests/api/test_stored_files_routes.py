"""Stored files over HTTP and their links, through the real sign-in, body limit and gzip layers and a real SQLite database."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport

from primer.api._app_middleware import _GZipExceptMcp
from primer.api.registries import ProviderRegistry
from primer.model.access import Access
from primer.model.provider import SqliteConfig
from primer.model.stored_file import StoredFile, stored_file_id
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from primer.storage.sqlite import SqliteStorageProvider
from tests._support.api_users import user_client
from tests._support.app import create_test_app

FILES = "/v1/workspaces/ws-1/stored_files"
CONTENT = f"{FILES}/content"
BROWSER = {"accept": "text/html,application/xhtml+xml,*/*;q=0.8", "sec-fetch-dest": "document"}


class People(NamedTuple):
    """Ann owns the workspace, Bob may read it, Eve may not, Rita has not been let in to primer yet, nobody is signed out."""

    ann: httpx.AsyncClient
    bob: httpx.AsyncClient
    eve: httpx.AsyncClient
    rita: httpx.AsyncClient
    nobody: httpx.AsyncClient


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[FastAPI]:
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "files.sqlite"))
    await sp.initialize()
    registry = ProviderRegistry(
        sp, llm_factory=lambda p: object(), embedder_factory=lambda p: object(),   # type: ignore[arg-type]
        cross_encoder_factory=lambda p: object(), toolset_factory=lambda t: object(),   # type: ignore[arg-type]
    )
    built = create_test_app(storage_provider=sp, provider_registry=registry)
    built.add_middleware(_GZipExceptMcp, minimum_size=1024)   # as create_app does
    await built.state.seed_artifact_default()
    await sp.get_storage(Workspace).create(Workspace(
        id="ws-1", template_id="t", provider_id="p", created_at=datetime.now(UTC), phase="running",
        runtime_meta=WorkspaceRuntimeMeta(url="ws://ws", token="t"), access=Access(owners=["ann"], grants={"bob": "read"}),
    ))
    yield built
    await sp.aclose()


@pytest.fixture
async def people(app: FastAPI) -> AsyncIterator[People]:
    clients = [await user_client(app, uid) for uid in ("ann", "bob", "eve")]
    clients.append(await user_client(app, "rita", "restricted"))
    clients.append(httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test"))
    yield People(*clients)
    for client in clients:
        await client.aclose()


async def _put(client: httpx.AsyncClient, path: str, data: Any = b"hello", mime: str | None = None, **params: Any) -> httpx.Response:
    return await client.put(CONTENT, params={"path": path, **params}, content=data, headers={"content-type": mime} if mime else {})


async def _get(client: httpx.AsyncClient, path: str, **headers: str) -> httpx.Response:
    return await client.get(CONTENT, params={"path": path}, headers={name.replace("_", "-"): value for name, value in headers.items()})


async def test_a_file_is_uploaded_listed_downloaded_moved_and_deleted(people: People) -> None:
    ann = people.ann
    put = await _put(ann, "reports/may.txt", b"hello", "text/plain")
    assert put.status_code == 200, put.text
    info = put.json()
    assert (info["path"], info["size"], info["mime_type"], info["created_by"]) == ("reports/may.txt", 5, "text/plain", "ann")
    assert info["link"] == "/files/ws-1/reports/may.txt"
    assert not {"id", "object_id", "workspace_id"} & set(info)

    top = (await ann.get(FILES)).json()
    assert top == {"folders": ["reports"], "files": [], "next_cursor": None}
    assert (await ann.get(FILES, params={"under": "reports"})).json()["files"] == [info]
    assert (await ann.get(FILES, params={"recursive": True})).json()["files"] == [info]
    assert (await ann.get(f"{FILES}/usage")).json() == {"files": 1, "bytes": 5}

    got = await _get(ann, "reports/may.txt")
    assert (got.status_code, got.content) == (200, b"hello")
    assert got.headers["content-length"] == "5"
    assert got.headers["content-disposition"].startswith("attachment;")

    moved = await ann.post(f"{FILES}/move", json={"src": "reports", "dst": "old/reports"})
    assert (moved.status_code, moved.json()) == (200, {"moved": 1})
    assert (await _get(ann, "reports/may.txt")).status_code == 404
    assert (await _get(ann, "old/reports/may.txt")).content == b"hello"

    assert (await ann.delete(FILES, params={"path": "old"})).status_code == 400
    deleted = await ann.delete(FILES, params={"path": "old", "recursive": True})
    assert (deleted.status_code, deleted.json()) == (200, {"deleted": 1})
    assert (await _get(ann, "old/reports/may.txt")).status_code == 404


async def test_an_upload_may_come_in_pieces(people: People) -> None:
    async def pieces() -> AsyncIterator[bytes]:
        for n in range(48):
            yield bytes([n]) * 65_536

    assert (await _put(people.ann, "big.bin", pieces())).json()["size"] == 3 * 1024 * 1024
    assert (await _get(people.ann, "big.bin")).content == b"".join([bytes([n]) * 65_536 for n in range(48)])


async def test_an_upload_its_client_gives_up_keeps_nothing_and_is_no_server_error(
    app: FastAPI, people: People, caplog: pytest.LogCaptureFixture,
) -> None:
    cookies = "; ".join(f"{name}={value}" for name, value in people.ann.cookies.items())
    parts = iter([{"type": "http.request", "body": b"half", "more_body": True}])
    sent: list[Any] = []

    async def receive() -> Any:
        return next(parts, {"type": "http.disconnect"})

    async def send(message: Any) -> None:
        sent.append(message)

    await app({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "PUT", "scheme": "http", "server": ("test", 80),
        "client": ("127.0.0.1", 1), "root_path": "", "path": CONTENT, "raw_path": CONTENT.encode(), "query_string": b"path=a.txt",
        "headers": [(b"host", b"test"), (b"cookie", cookies.encode())],
    }, receive, send)

    assert [message["status"] for message in sent if message["type"] == "http.response.start"] in ([], [499])
    assert not [record for record in caplog.records if record.levelname == "ERROR"]
    assert (await _get(people.ann, "a.txt")).status_code == 404


@pytest.mark.parametrize(
    ("wanted", "status", "data", "content_range"),
    [
        ("bytes=2-4", 206, b"234", "bytes 2-4/10"),
        ("bytes=7-", 206, b"789", "bytes 7-9/10"),
        ("bytes=-2", 206, b"89", "bytes 8-9/10"),
        ("bytes=0-99", 206, b"0123456789", "bytes 0-9/10"),
        ("bytes=4-2", 200, b"0123456789", None),
        ("nonsense", 200, b"0123456789", None),
        ("bytes=10-", 416, b"", "bytes */10"),
    ],
)
async def test_a_part_of_a_file(people: People, wanted: str, status: int, data: bytes, content_range: str | None) -> None:
    await _put(people.ann, "ten", b"0123456789")

    got = await _get(people.ann, "ten", range=wanted)

    assert (got.status_code, got.content, got.headers.get("content-range")) == (status, data, content_range)
    assert got.headers["content-length"] == str(len(data))
    assert got.headers["accept-ranges"] == "bytes"


async def test_a_copy_that_is_still_good_is_not_sent_again(people: People) -> None:
    await _put(people.ann, "a", b"one")
    old = (await _get(people.ann, "a")).headers["etag"]

    same = await _get(people.ann, "a", if_none_match=f'"other", W/{old}')
    assert (same.status_code, same.content, same.headers["etag"]) == (304, b"", old)
    assert (await _get(people.ann, "a", range="bytes=1-", if_range=old)).content == b"ne"

    await _put(people.ann, "a", b"two")
    assert (await _get(people.ann, "a", if_none_match=old)).content == b"two"
    changed = await _get(people.ann, "a", range="bytes=1-", if_range=old)
    assert (changed.status_code, changed.content) == (200, b"two")

    before = (await _get(people.ann, "a")).headers["etag"]
    await _put(people.ann, "a", b"two", "image/png")   # the same bytes under their real type
    assert (await _get(people.ann, "a", if_none_match=before)).headers["content-type"] == "image/png"


@pytest.mark.parametrize("name", ["a b#c?d.txt", "100%2Fe.txt", 'say "hi".txt', "\U0001F600.txt", "über; x=1.txt"])
async def test_any_name_comes_back_as_it_was_given(people: People, name: str) -> None:
    info = (await _put(people.ann, f"dir {name}/{name}", b"x")).json()
    assert info["path"] == f"dir {name}/{name}"

    got = await people.ann.get(info["link"])

    assert (got.status_code, got.content) == (200, b"x")
    plain, real = re.fullmatch(r"inline; filename=\"([A-Za-z0-9._ -]+)\"; filename\*=UTF-8''(\S+)", got.headers["content-disposition"]).groups()
    assert unquote(real) == name
    assert plain.endswith("txt")


CALLS: dict[str, Callable[[httpx.AsyncClient], Any]] = {
    "list": lambda c: c.get(FILES),
    "usage": lambda c: c.get(f"{FILES}/usage"),
    "read": lambda c: _get(c, "a.txt"),
    "write": lambda c: _put(c, "b.txt"),
    "move": lambda c: c.post(f"{FILES}/move", json={"src": "a.txt", "dst": "c.txt"}),
    "delete": lambda c: c.delete(FILES, params={"path": "a.txt"}),
}


@pytest.mark.parametrize("call", CALLS)
async def test_who_may_do_what(people: People, call: str) -> None:
    await _put(people.ann, "a.txt")

    assert (await CALLS[call](people.bob)).status_code == (200 if call in ("list", "usage", "read") else 403)
    assert (await CALLS[call](people.eve)).status_code == 404
    assert (await CALLS[call](people.rita)).status_code == 403
    assert (await CALLS[call](people.nobody)).status_code == 401
    assert [row["path"] for row in (await people.ann.get(FILES)).json()["files"]] == ["a.txt"]


async def test_what_an_upload_refuses(people: People) -> None:
    form = await people.ann.put(CONTENT, params={"path": "a"}, files={"file": b"x"})
    assert (form.status_code, (await _put(people.ann, "../a")).status_code) == (400, 400)
    assert (await _put(people.ann, "a.png", mime="application/x-www-form-urlencoded")).json()["mime_type"] == "image/png"
    assert (await _put(people.ann, "a.png", overwrite=False)).status_code == 409
    assert (await _put(people.ann, "a.png/b")).status_code == 409


async def test_a_file_is_never_compressed(people: People) -> None:
    gzip = {"accept-encoding": "gzip"}
    for n in range(8):
        link = (await _put(people.ann, f"{n}.txt", b"z" * 100_000)).json()["link"]

    assert (await people.ann.get(FILES, headers=gzip)).headers["content-encoding"] == "gzip"
    for url in (link, f"{CONTENT}?path=7.txt"):
        got = await people.ann.get(url, headers=gzip)
        assert "content-encoding" not in got.headers
        assert got.headers["content-length"] == "100000"


async def test_bytes_missing_from_the_store_are_a_404(app: FastAPI, people: People) -> None:
    link = (await _put(people.ann, "a.txt")).json()["link"]
    row = await app.state.storage_provider.get_storage(StoredFile).get(stored_file_id("ws-1", "a.txt"))
    await (await app.state.object_store_registry.get_files()).delete(row.object_id)

    for url in (link, f"{CONTENT}?path=a.txt"):
        gone = await people.ann.get(url)
        assert gone.status_code == 404
        assert "missing from the store" in gone.json()["detail"]


@pytest.mark.parametrize(
    ("mime", "shown", "sandbox"),
    [
        ("image/png", True, True),
        ("text/plain", True, True),
        ("application/pdf", True, False),
        ("audio/wav", True, False),
        ("video/mp4", True, False),
        ("video/x+xml", False, True),
        ("text/html", False, True),
        ("image/svg+xml", False, True),
        ("application/xhtml+xml", False, True),
        ("text/xml", False, True),
        ("application/octet-stream", False, True),
    ],
)
async def test_what_a_link_shows_in_the_browser(people: People, mime: str, shown: bool, sandbox: bool) -> None:
    link = (await _put(people.ann, "file", mime=mime)).json()["link"]

    for url, inline in ((link, shown), (f"{CONTENT}?path=file", False)):
        got = await people.ann.get(url, headers=BROWSER)
        policy = [part.strip() for part in got.headers["content-security-policy"].split(";")]
        assert got.headers["content-disposition"].startswith("inline;" if inline else "attachment;")
        sent = "text/plain; charset=utf-8" if mime == "text/plain" else mime
        assert got.headers["content-type"] == (sent if shown else "application/octet-stream")
        assert got.headers["x-content-type-options"] == "nosniff"
        assert policy[0] == "default-src 'none'"
        assert not [part for part in policy if part.startswith("script-src")]
        assert ("sandbox" in policy) is (sandbox or not inline)


async def test_a_pdf_cannot_act_as_the_person_who_has_it_open(people: People) -> None:
    """A form in a PDF posts with the session cookie. Browsers name the viewer in a header, over HTTPS and on this machine only."""
    link = (await _put(people.ann, "a.pdf")).json()["link"]
    body = {"src": "a.pdf", "dst": "b.pdf"}

    for viewer in ("embed", "object", "document", "iframe"):
        assert (await people.ann.post(f"{FILES}/move", json=body, headers={"sec-fetch-dest": viewer})).status_code == 401
        assert (await people.ann.get(link, headers={"sec-fetch-dest": viewer})).status_code == 200
    assert (await people.ann.get(link, headers={"accept": "text/html"})).headers["content-disposition"].startswith("attachment;")
    assert (await people.ann.post(f"{FILES}/move", json=body, headers={"sec-fetch-dest": "empty"})).status_code == 200


@pytest.mark.parametrize("path", ["ws-1/a%20b%23.txt", "ws-gone/a%20b%23.txt"])
async def test_a_browser_without_a_session_is_sent_to_sign_in_whatever_exists(people: People, path: str) -> None:
    await _put(people.ann, "a b#.txt")

    sent = await people.nobody.get(f"/files/{path}?x=1", headers=BROWSER)

    assert (sent.status_code, sent.headers["cache-control"]) == (302, "no-store")
    where = urlsplit(sent.headers["location"])
    assert (where.scheme, where.netloc, where.path) == ("", "", "/console/")
    assert parse_qs(where.query) == {"return_to": [f"/files/{path}?x=1"]}
    assert (await people.nobody.get(f"/files/{path}")).status_code == 401


async def test_a_link_opens_for_those_who_may_read_the_workspace_only(people: People) -> None:
    link = (await _put(people.ann, "a.txt")).json()["link"]

    assert (await people.bob.get(link, headers=BROWSER)).content == b"hello"
    answers = [
        await people.eve.get(link, headers=BROWSER),
        await people.rita.get(link, headers=BROWSER),
        await people.eve.get("/files/ws-gone/a.txt", headers=BROWSER),
        await people.ann.get("/files/ws-1/b.txt", headers=BROWSER),
        await people.ann.get("/files/ws-1/a//b", headers=BROWSER),
    ]
    assert {(a.status_code, a.text) for a in answers} == {(404, "There is no such file, or you may not open it.")}
    assert (await people.eve.get(link)).status_code == 404
