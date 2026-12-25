"""E2E: making, finding and deleting local workspaces, their log, and what is left once one is gone."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest

from tests._support.workspace_rows import (
    Made,
    listed,
    made_agent,
    made_session,
    made_template,
    made_workspace,
    put_file,
)


@pytest.fixture(scope="module")
def shared(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Made]:
    """A workspace the rows only read."""
    with made_workspace(shared_client, tmp_path_factory.mktemp("read-only")) as made:
        yield made


@pytest.fixture(scope="module")
def destroyed(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Made]:
    with made_workspace(shared_client, tmp_path_factory.mktemp("destroyed")) as made:
        r = shared_client.delete(made.url)
        assert r.status_code == 204, r.text
        yield made


@pytest.fixture
def box(shared_client: httpx.Client, tmp_path) -> Iterator[Made]:
    with made_workspace(shared_client, tmp_path) as made:
        yield made


@pytest.fixture
def template(shared_client: httpx.Client, tmp_path) -> Iterator[str]:
    with made_template(shared_client, tmp_path) as (_, template_id):
        yield template_id


@pytest.fixture
async def made_here(client: httpx.AsyncClient, template: str) -> AsyncIterator[list[str]]:
    """Ids of workspaces a test makes on ``template``; they are deleted before the template is."""
    ids: list[str] = []
    yield ids
    for workspace_id in ids:
        await client.delete(f"/v1/workspaces/{workspace_id}")


async def _create(client: httpx.AsyncClient, template_id: str, ids: list[str], **fields: str) -> str:
    r = await client.post("/v1/workspaces", json={"template_id": template_id, **fields})
    assert r.status_code == 201, r.text
    ids.append(r.json()["id"])
    return ids[-1]


def _by_template(template_id: str) -> dict:
    return {
        "kind": "predicate", "op": "=",
        "left": {"kind": "field", "name": "template_id"}, "right": {"kind": "value", "value": template_id},
    }


async def test_write_read_delete_the_file_then_the_workspace(client: httpx.AsyncClient, box: Made) -> None:
    await put_file(client, box, "hello.txt", "hello world")
    read = await client.get(f"{box.files}/read", params={"path": "hello.txt"})
    assert read.status_code == 200, read.text
    body = read.json()
    seen = (body["path"], body["content"], body["encoding"], body["size_bytes"])
    assert seen == ("hello.txt", "hello world", "text", 11)

    assert (await client.delete(box.files, params={"path": "hello.txt"})).status_code == 204
    assert (await client.delete(box.url)).status_code == 204


async def test_a_given_id_is_the_workspace_id(
    client: httpx.AsyncClient, template: str, made_here: list[str], unique_suffix: str,
) -> None:
    workspace_id = f"ws-explicit-{unique_suffix}"
    assert await _create(client, template, made_here, id=workspace_id) == workspace_id
    url = f"/v1/workspaces/{workspace_id}/files"

    put = await client.put(url, params={"path": "x.txt"}, json={"content": "noop", "encoding": "text"})

    assert put.status_code == 204, put.text
    read = await client.get(f"{url}/read", params={"path": "x.txt"})
    assert read.status_code == 200, read.text
    assert read.json()["content"] == "noop"


async def test_a_workspace_made_after_a_delete_is_new_and_empty(
    client: httpx.AsyncClient, template: str, made_here: list[str],
) -> None:
    first = await _create(client, template, made_here)
    put = await client.put(
        f"/v1/workspaces/{first}/files", params={"path": "carry_over.txt"},
        json={"content": "from-first", "encoding": "text"},
    )
    assert put.status_code == 204, put.text
    assert (await client.delete(f"/v1/workspaces/{first}")).status_code == 204

    second = await _create(client, template, made_here)

    assert second != first
    listing = await client.get(f"/v1/workspaces/{second}/files", params={"path": "."})
    assert listing.status_code == 200, listing.text
    assert not [i for i in listing.json()["items"] if "carry_over" in i["path"]], listing.text
    read = await client.get(f"/v1/workspaces/{second}/files/read", params={"path": "carry_over.txt"})
    assert read.status_code == 404, read.text


@pytest.mark.parametrize("same_template", [True, False], ids=["one-template", "two-templates-one-provider"])
async def test_two_workspaces_do_not_see_each_others_files(
    client: httpx.AsyncClient, shared_client: httpx.Client, box: Made, unique_suffix: str, same_template: bool,
) -> None:
    other_template = box.template_id
    if not same_template:
        other_template = f"wt-other-{unique_suffix}"
        r = await client.post("/v1/workspace_templates", json={
            "id": other_template, "description": "rows", "provider_id": box.provider_id, "backend": {"kind": "local"},
        })
        assert r.status_code == 201, r.text
    ids: list[str] = []
    try:
        other = await _create(client, other_template, ids)
        assert other != box.workspace_id
        await put_file(client, box, "only-in-the-first.txt", "for-the-first")

        other_files = await client.get(f"/v1/workspaces/{other}/files")
        assert other_files.status_code == 200, other_files.text
        assert "only-in-the-first.txt" not in [i["path"] for i in other_files.json()["items"]]
        read = await client.get(f"/v1/workspaces/{other}/files/read", params={"path": "only-in-the-first.txt"})
        assert read.status_code == 404, read.text
        assert "only-in-the-first.txt" in [i["path"] for i in await listed(client, box)]
    finally:
        for workspace_id in ids:
            await client.delete(f"/v1/workspaces/{workspace_id}")
        if not same_template:
            await client.delete(f"/v1/workspace_templates/{other_template}")


async def test_find_filters_by_template(
    client: httpx.AsyncClient, shared: Made, template: str, made_here: list[str],
) -> None:
    others = [await _create(client, template, made_here) for _ in range(2)]

    r = await client.post("/v1/workspaces/find", json={
        "predicate": _by_template(template), "page": {"kind": "offset", "offset": 0, "length": 50},
    })

    assert r.status_code == 200, r.text
    ids = {item["id"] for item in r.json()["items"]}
    assert set(others) <= ids and shared.workspace_id not in ids, ids


async def test_offset_pages_cover_every_workspace_once(
    client: httpx.AsyncClient, template: str, made_here: list[str],
) -> None:
    made = [await _create(client, template, made_here) for _ in range(5)]
    seen: list[str] = []
    for offset in (0, 2, 4):
        r = await client.post("/v1/workspaces/find", json={
            "predicate": _by_template(template), "page": {"kind": "offset", "offset": offset, "length": 2},
        })
        assert r.status_code == 200, r.text
        assert r.json()["length"] <= 2, r.text
        seen.extend(item["id"] for item in r.json()["items"])

    assert sorted(seen) == sorted(made)


async def test_a_cursor_walk_reaches_every_workspace(
    client: httpx.AsyncClient, template: str, made_here: list[str],
) -> None:
    made = [await _create(client, template, made_here) for _ in range(5)]
    seen: set[str] = set()
    cursor = None
    for _ in range(1000):
        r = await client.post("/v1/workspaces/find", json={
            "predicate": None, "page": {"kind": "cursor", "cursor": cursor, "length": 2},
        })
        assert r.status_code == 200, r.text
        assert r.json()["kind"] == "cursor", r.text
        seen.update(item["id"] for item in r.json()["items"])
        cursor = r.json().get("next_cursor")
        if cursor is None:
            break
    else:
        pytest.fail("the cursor walk did not end within 1000 pages")
    assert set(made) <= seen


async def test_ten_workspaces_made_at_once_get_ten_ids(
    client: httpx.AsyncClient, template: str, made_here: list[str],
) -> None:
    first = await _create(client, template, made_here)

    results = await asyncio.gather(*(
        client.post("/v1/workspaces", json={"template_id": template}) for _ in range(10)
    ))

    made_here.extend(r.json()["id"] for r in results if r.status_code == 201)
    assert [r.status_code for r in results] == [201] * 10, [r.text for r in results if r.status_code != 201]
    ids = [r.json()["id"] for r in results]
    assert len(set(ids)) == 10 and first not in ids, ids


_GONE_REQUESTS = {
    "list": ("GET", "/files", {"path": "."}, None),
    "info": ("GET", "/files/info", {"path": "foo"}, None),
    "read": ("GET", "/files/read", {"path": "foo"}, None),
    "download": ("GET", "/files/download", {"path": "foo"}, None),
    "write": ("PUT", "/files", {"path": "foo"}, {"content": "bar", "encoding": "text"}),
    "delete-file": ("DELETE", "/files", {"path": "foo"}, None),
    "log": ("GET", "/log", {}, None),
    "get": ("GET", "", {}, None),
    "delete": ("DELETE", "", {}, None),
}


@pytest.mark.parametrize("gone", ["destroyed", "never-made"])
@pytest.mark.parametrize("name", list(_GONE_REQUESTS))
async def test_a_workspace_that_is_gone_is_not_found(
    client: httpx.AsyncClient, destroyed: Made, gone: str, name: str, unique_suffix: str,
) -> None:
    method, suffix, params, body = _GONE_REQUESTS[name]
    workspace_id = destroyed.workspace_id if gone == "destroyed" else f"ws-not-real-{unique_suffix}"

    r = await client.request(method, f"/v1/workspaces/{workspace_id}{suffix}", params=params, json=body)

    assert r.status_code == 404, r.text
    assert r.json()["type"] == "/errors/not-found"
    assert r.json()["status"] == 404


@pytest.mark.parametrize(
    ("params", "most"),
    [({}, 50), ({"limit": 1}, 1), ({"limit": 5}, 5), ({"limit": 500}, 500)],
    ids=["default", "one", "five", "the-maximum"],
)
async def test_the_log_lists_commits_up_to_the_limit(
    client: httpx.AsyncClient, shared: Made, params: dict, most: int,
) -> None:
    r = await client.get(f"{shared.url}/log", params=params)

    assert r.status_code == 200, r.text
    assert isinstance(r.json()["commits"], list)
    assert len(r.json()["commits"]) <= most


@pytest.mark.parametrize("limit", [0, 501])
async def test_a_log_limit_outside_the_range_is_refused(client: httpx.AsyncClient, shared: Made, limit: int) -> None:
    r = await client.get(f"{shared.url}/log", params={"limit": limit})

    assert r.status_code == 422, r.text
    assert r.json()["type"] == "/errors/validation-error"


async def test_files_are_not_found_after_the_folder_is_removed_from_disk(
    client: httpx.AsyncClient, box: Made,
) -> None:
    await put_file(client, box, "marker.txt", "x")
    folder = box.root / box.workspace_id
    assert folder.is_dir()
    shutil.rmtree(folder)

    r = await client.get(box.files, params={"path": "."})

    assert r.status_code == 404, r.text
    assert r.json()["type"] == "/errors/not-found"


async def test_the_log_is_not_found_when_the_state_repo_is_not_one(client: httpx.AsyncClient, box: Made) -> None:
    state = box.root / box.workspace_id / ".state"
    assert state.is_dir()
    shutil.rmtree(state)
    state.write_bytes(b"this is not a git repo, this is a file\n")

    r = await client.get(f"{box.url}/log")

    assert r.status_code == 404, r.text
    assert r.json()["type"] == "/errors/not-found"


async def test_the_sessions_of_a_destroyed_workspace_are_not_found(client: httpx.AsyncClient, box: Made) -> None:
    async with made_agent(client) as agent_id:
        session_id = await made_session(client, box, agent_id)
        assert (await client.delete(box.url)).status_code == 204

        verbs = ("cancel", "pause", "resume")
        answers = [await client.post(f"{box.url}/sessions/{session_id}/{verb}") for verb in verbs]
        answers.append(await client.get(f"/v1/sessions/{session_id}"))

    for r in answers:
        assert r.status_code == 404, r.text
        assert r.json()["type"] == "/errors/not-found"


async def test_the_log_still_reads_right_after_a_session_is_cancelled(
    client: httpx.AsyncClient, box: Made,
) -> None:
    async with made_agent(client) as agent_id:
        session_id = await made_session(client, box, agent_id)
        cancel = await client.post(f"{box.url}/sessions/{session_id}/cancel")
        log = await client.get(f"{box.url}/log")

    assert cancel.status_code == 200, cancel.text
    assert log.status_code == 200, log.text
    assert "commits" in log.json()
