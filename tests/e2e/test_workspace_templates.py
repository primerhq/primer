"""E2E: what a workspace template may say, and what still holds when a template or provider is removed."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest

from tests._support.e2e_bodies import local_workspace_provider_body
from tests._support.workspace_rows import made_template, made_workspace, put_file, template_body


@pytest.fixture(scope="module")
def provider(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with made_template(shared_client, tmp_path_factory.mktemp("template-rows")) as (provider_id, _):
        yield provider_id


_PARENTS = {"parent": "..", "up-and-out": "../escape", "twice-up": "../../escape", "down-then-up": "foo/../.."}
_STATE_ABSOLUTE = {"posix": "/tmp/escape", "etc": "/etc/escape", "windows": "C:\\escape"}
_TMP_ABSOLUTE = {"posix": "/tmp/x", "windows": "C:\\tmp", "windows-slash": "C:/tmp", "share": "//server/share"}

# a value of None leaves the field out
REFUSED = [
    pytest.param({"provider_id": None}, id="no-provider"),
    pytest.param({"state_path": ""}, id="empty-state-path"),
    pytest.param({"tmp_path": ""}, id="empty-tmp-path"),
    *(pytest.param({"state_path": v}, id=f"state-path-{k}") for k, v in _PARENTS.items()),
    *(pytest.param({"tmp_path": v}, id=f"tmp-path-{k}") for k, v in _PARENTS.items()),
    *(pytest.param({"state_path": v}, id=f"state-path-absolute-{k}") for k, v in _STATE_ABSOLUTE.items()),
    *(pytest.param({"tmp_path": v}, id=f"tmp-path-absolute-{k}") for k, v in _TMP_ABSOLUTE.items()),
]


@pytest.mark.parametrize("fields", REFUSED)
async def test_a_template_with_a_bad_field_is_refused_and_not_stored(
    client: httpx.AsyncClient, provider: str, unique_suffix: str, fields: dict,
) -> None:
    template_id = f"wt-bad-{unique_suffix}"
    body = {k: v for k, v in {**template_body(template_id, provider), **fields}.items() if v is not None}
    try:
        r = await client.post("/v1/workspace_templates", json=body)

        assert r.status_code == 422, r.text
        assert r.json()["type"] == "/errors/validation-error"
        assert (await client.get(f"/v1/workspace_templates/{template_id}")).status_code == 404
    finally:
        await client.delete(f"/v1/workspace_templates/{template_id}")


@pytest.mark.parametrize(
    "fields",
    [
        {"state_path": ".primer-state"},
        {"state_path": "/".join(["a"] * 50)},
        {"packages": []},
        {"files": []},
        {"init_commands": []},
    ],
    ids=["own-state-path", "fifty-segment-state-path", "no-packages", "no-files", "no-init-commands"],
)
async def test_a_template_field_that_is_allowed_gives_a_working_workspace(
    client: httpx.AsyncClient, shared_client: httpx.Client, tmp_path, fields: dict,
) -> None:
    with made_workspace(shared_client, tmp_path, **fields) as box:
        if "state_path" in fields:
            template = await client.get(f"/v1/workspace_templates/{box.template_id}")
            assert template.json()["state_path"] == fields["state_path"], template.text
        log = await client.get(f"{box.url}/log", params={"limit": 5})
        assert log.status_code == 200, log.text
        assert isinstance(log.json()["commits"], list)
        listing = await client.get(box.files)
        assert listing.status_code == 200, listing.text
        assert isinstance(listing.json()["items"], list)
        await put_file(client, box, "user-file.txt", "hello")
        read = await client.get(f"{box.files}/read", params={"path": "user-file.txt"})
        assert read.status_code == 200, read.text
        assert read.json()["content"] == "hello"


async def test_a_long_description_is_stored_and_can_be_replaced(
    client: httpx.AsyncClient, shared_client: httpx.Client, tmp_path,
) -> None:
    first, second = "first-" + "X" * 10_000, "second-" + "Y" * 10_000
    with made_template(shared_client, tmp_path, description=first) as (_, template_id):
        url = f"/v1/workspace_templates/{template_id}"
        got = await client.get(url)
        assert got.status_code == 200, got.text
        assert got.json()["description"] == first

        put = await client.put(url, json={**got.json(), "description": second})

        assert put.status_code == 200, put.text
        assert put.json()["description"] == second
        assert (await client.get(url)).json()["description"] == second
        workspace = await client.post("/v1/workspaces", json={"template_id": template_id})
        assert workspace.status_code == 201, workspace.text
        await client.delete(f"/v1/workspaces/{workspace.json()['id']}")


async def test_a_deleted_provider_id_can_be_used_again(
    client: httpx.AsyncClient, unique_suffix: str, tmp_path,
) -> None:
    provider_id = f"wp-again-{unique_suffix}"
    body = local_workspace_provider_body(provider_id, tmp_path)
    url = f"/v1/workspace_providers/{provider_id}"
    try:
        assert (await client.post("/v1/workspace_providers", json=body)).status_code == 201
        assert (await client.delete(url)).status_code == 204
        again = await client.post("/v1/workspace_providers", json=body)
        assert again.status_code == 201, again.text
        got = await client.get(url)
        assert got.status_code == 200, got.text
        assert got.json()["id"] == provider_id
    finally:
        await client.delete(url)


async def _refused_as_in_use(client: httpx.AsyncClient, url: str) -> None:
    r = await client.delete(url)
    assert r.status_code == 409, r.text
    assert r.json()["type"] == "/errors/conflict"


async def test_a_provider_in_use_cannot_be_deleted(
    client: httpx.AsyncClient, shared_client: httpx.Client, tmp_path,
) -> None:
    with made_workspace(shared_client, tmp_path) as box:
        provider_url = f"/v1/workspace_providers/{box.provider_id}"
        await _refused_as_in_use(client, provider_url)
        template = await client.get(f"/v1/workspace_templates/{box.template_id}")
        assert template.status_code == 200, template.text
        assert template.json()["provider_id"] == box.provider_id
        await put_file(client, box, "after.txt", "x")

        assert (await client.delete(box.url)).status_code == 204
        await _refused_as_in_use(client, provider_url)  # the template still points at it


async def test_deleting_a_template_leaves_its_workspace_working(
    client: httpx.AsyncClient, shared_client: httpx.Client, tmp_path,
) -> None:
    with made_workspace(shared_client, tmp_path) as box:
        template_url = f"/v1/workspace_templates/{box.template_id}"
        assert (await client.delete(template_url)).status_code == 204
        assert (await client.get(template_url)).status_code == 404

        got = await client.get(box.url)
        assert got.status_code == 200, got.text
        assert got.json()["template_snapshot"]["id"] == box.template_id
        await put_file(client, box, "after_template_delete.txt", "still works")
        read = await client.get(f"{box.files}/read", params={"path": "after_template_delete.txt"})
        assert read.status_code == 200, read.text
        assert read.json()["content"] == "still works"

        again = await client.post("/v1/workspaces", json={"template_id": box.template_id})
        assert again.status_code == 404, again.text
        assert again.json()["type"] == "/errors/not-found"
        assert (await client.delete(box.url)).status_code == 204


@pytest.mark.parametrize(
    ("template_id", "status", "error"),
    [("no-such-template", 404, "/errors/not-found"), ("", 422, "/errors/validation-error")],
    ids=["missing", "empty"],
)
async def test_a_workspace_from_no_template_is_refused(
    client: httpx.AsyncClient, template_id: str, status: int, error: str,
) -> None:
    r = await client.post("/v1/workspaces", json={"template_id": template_id})

    assert r.status_code == status, r.text
    assert r.json()["type"] == error
    assert r.json()["status"] == status
