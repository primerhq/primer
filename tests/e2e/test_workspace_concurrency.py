"""E2E: requests that race on a local workspace answer cleanly and lose no file.

Where two requests can win either way, the statuses allowed are the ones either order gives.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass, field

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


@pytest.fixture
def box(shared_client: httpx.Client, tmp_path) -> Iterator[Made]:
    with made_workspace(shared_client, tmp_path) as made:
        yield made


def _clean(r: httpx.Response, allowed: set[int] | None = None) -> None:
    """``allowed=None`` is any answer below 500; a refusal is always a problem document."""
    assert r.status_code < 500, r.text
    if allowed is not None:
        assert r.status_code in allowed, r.text
    if r.status_code >= 400 and r.content:
        assert r.json()["type"].startswith("/errors/"), r.text
        assert r.json()["type"] != "/errors/internal", r.text


@dataclass(frozen=True)
class Racer:
    id: str
    method: str
    suffix: str
    allowed: set[int] | None
    deleted: set[int] | None = field(default_factory=lambda: {204, 404})  # what the DELETE may answer
    after: set[int] | None = None  # what a later GET of the workspace may answer
    count: int = 1


RACERS = [
    Racer("one-put", "PUT", "/files", None, deleted=None, after={200, 404}),
    Racer("ten-puts", "PUT", "/files", {204, 404, 409}, after={200, 404}, count=10),
    Racer("another-delete", "DELETE", "", {204, 404}, after={404}),
    Racer("list", "GET", "/files", {200, 404}, after={404}),
    Racer("log", "GET", "/log", {200, 404}),
    Racer("five-logs", "GET", "/log", {200, 404}, count=5),
]


@pytest.mark.parametrize("row", RACERS, ids=lambda row: row.id)
async def test_destroy_racing_other_requests(client: httpx.AsyncClient, box: Made, row: Racer) -> None:
    for name in ("seed_a.txt", "seed_b.txt"):
        await put_file(client, box, name, "x")

    def _other(number: int):
        if row.method == "PUT":
            body = {"content": f"burst-{number}", "encoding": "text"}
            return client.put(f"{box.url}{row.suffix}", params={"path": f"burst-{number}.txt"}, json=body)
        return client.request(row.method, f"{box.url}{row.suffix}")

    rivals = [_other(n) for n in range(row.count)]
    if row.count == 1:  # the delete starts first, so the rival can meet a workspace that is half gone
        delete, *others = await asyncio.gather(client.delete(box.url), *rivals)
    else:
        *others, delete = await asyncio.gather(*rivals, client.delete(box.url))

    _clean(delete, row.deleted)
    for r in others:
        _clean(r, row.allowed)
        if row.suffix == "/log" and r.status_code == 200:
            assert "commits" in r.json(), r.text
    if row.method == "DELETE":
        assert 204 in {delete.status_code, *(r.status_code for r in others)}, "neither delete won"
    if row.after is not None:
        gone = await client.get(box.url)
        assert gone.status_code in row.after, gone.text


async def test_destroy_racing_a_steer(client: httpx.AsyncClient, box: Made) -> None:
    async with made_agent(client) as agent_id:
        session_id = await made_session(client, box, agent_id)

        delete, steer = await asyncio.gather(
            client.delete(box.url),
            client.post(f"{box.url}/sessions/{session_id}/steer", json={"instruction": "race"}),
        )

        _clean(delete, {204, 404})
        _clean(steer, {200, 204, 400, 404, 409, 422})


async def test_the_log_racing_a_resume(client: httpx.AsyncClient, box: Made) -> None:
    async with made_agent(client) as agent_id:
        session_id = await made_session(client, box, agent_id)
        session = f"{box.url}/sessions/{session_id}"
        try:
            resume, log = await asyncio.gather(client.post(f"{session}/resume"), client.get(f"{box.url}/log"))
            _clean(resume, {200, 404, 409})
            _clean(log, {200, 404})
        finally:
            await client.post(f"{session}/cancel")


async def test_put_and_delete_of_one_file(client: httpx.AsyncClient, box: Made) -> None:
    await put_file(client, box, "raced.txt", "seed")

    put, delete = await asyncio.gather(
        client.put(box.files, params={"path": "raced.txt"}, json={"content": "after-race", "encoding": "text"}),
        client.delete(box.files, params={"path": "raced.txt"}),
    )

    _clean(put, {204, 404})
    _clean(delete, {204, 404})
    final = await client.get(f"{box.files}/read", params={"path": "raced.txt"})
    assert final.status_code in (200, 404), final.text
    if final.status_code == 200:
        assert final.json()["content"] == "after-race", final.text


async def test_a_put_beside_a_delete_in_the_same_folder(client: httpx.AsyncClient, box: Made) -> None:
    await put_file(client, box, "mydir/file.txt", "seed")

    put, delete = await asyncio.gather(
        client.put(box.files, params={"path": "mydir/another.txt"}, json={"content": "raced", "encoding": "text"}),
        client.delete(box.files, params={"path": "mydir/file.txt"}),
    )

    assert (put.status_code, delete.status_code) == (204, 204), f"{put.text} / {delete.text}"
    assert [item["path"] for item in await listed(client, box, "mydir")] == ["mydir/another.txt"]


async def test_ten_writes_at_once_are_all_kept(client: httpx.AsyncClient, box: Made) -> None:
    names = [f"concurrent_{i:02d}.txt" for i in range(10)]

    await asyncio.gather(*(put_file(client, box, name, f"body-{name}") for name in names))

    assert set(names) <= {item["path"] for item in await listed(client, box)}


async def test_reads_during_an_overwrite_see_one_of_the_two(client: httpx.AsyncClient, box: Made) -> None:
    await put_file(client, box, "race.txt", "pre")
    read = f"{box.files}/read"

    _, *reads = await asyncio.gather(
        put_file(client, box, "race.txt", "post"),
        *(client.get(read, params={"path": "race.txt"}) for _ in range(5)),
    )

    for r in reads:
        assert r.status_code == 200, r.text
        assert r.json()["content"] in ("pre", "post"), r.text
    assert (await client.get(read, params={"path": "race.txt"})).json()["content"] == "post"


async def test_concurrent_writes_then_deletes_keep_only_the_survivors(client: httpx.AsyncClient, box: Made) -> None:
    names = [f"churn_{i:02d}.txt" for i in range(20)]
    await asyncio.gather(*(put_file(client, box, name, "x" * 4096) for name in names))

    deletes = await asyncio.gather(*(client.delete(box.files, params={"path": name}) for name in names[:10]))

    assert [r.status_code for r in deletes] == [204] * 10, [r.text for r in deletes if r.status_code != 204]
    left = {item["path"] for item in await listed(client, box, limit=200)}
    assert set(names[10:]) <= left and not set(names[:10]) & left, left


async def test_workspaces_made_while_the_template_is_deleted_work(
    client: httpx.AsyncClient, shared_client: httpx.Client, tmp_path,
) -> None:
    with made_template(shared_client, tmp_path) as (_, template_id):
        ids: list[str] = []
        try:
            *made, delete = await asyncio.gather(
                *(client.post("/v1/workspaces", json={"template_id": template_id}) for _ in range(5)),
                client.delete(f"/v1/workspace_templates/{template_id}"),
            )
            ids.extend(r.json()["id"] for r in made if r.status_code == 201)
            _clean(delete, {204, 404, 409})
            for r in made:
                _clean(r, {201, 400, 404, 409, 422})
            for workspace_id in ids:
                put = await client.put(
                    f"/v1/workspaces/{workspace_id}/files", params={"path": "smoke.txt"},
                    json={"content": "ok", "encoding": "text"},
                )
                assert put.status_code == 204, put.text
        finally:
            for workspace_id in ids:
                await client.delete(f"/v1/workspaces/{workspace_id}")


async def test_making_workspaces_beside_writes_and_a_log_loses_nothing(
    client: httpx.AsyncClient, box: Made,
) -> None:
    await put_file(client, box, "seed.txt", "baseline")
    names = [f"ws-a-file-{i}.txt" for i in range(5)]
    ids: list[str] = []
    try:
        results = await asyncio.gather(
            *(put_file(client, box, name, f"racing-{name}") for name in names),
            client.get(f"{box.url}/log"),
            *(client.post("/v1/workspaces", json={"template_id": box.template_id}) for _ in range(5)),
        )
        log, made = results[5], results[6:]
        ids.extend(r.json()["id"] for r in made if r.status_code == 201)

        assert [r.status_code for r in made] == [201] * 5, [r.text for r in made if r.status_code != 201]
        _clean(log, {200, 404})
        if log.status_code == 200:
            assert "commits" in log.json(), log.text
        assert {"seed.txt", *names} <= {item["path"] for item in await listed(client, box)}
        for workspace_id in ids:
            listing = await client.get(f"/v1/workspaces/{workspace_id}/files", params={"path": "."})
            assert listing.status_code == 200, listing.text
            leaked = [item["path"] for item in listing.json()["items"] if not item["path"].startswith(".")]
            assert leaked == [], "a write reached another workspace"
    finally:
        for workspace_id in ids:
            await client.delete(f"/v1/workspaces/{workspace_id}")
