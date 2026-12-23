"""``POST /v1/runners/join`` (spec 2026-12-22-remote-workspace-provider-design, 5.2 and 5.14)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import aiohttp
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from primer.model.runner import RunnerMachine
from primer.model.workspace import RemoteWorkspaceConfig, WorkspaceProvider, WorkspaceProviderType
from primer.workspace.remote.proof import join_token_hash, public_key_text

from tests.api._machines import database, primer, test_app

TOKEN = "made-up-join-token-0123456789abcdefghij"


@pytest.fixture
async def storage(tmp_path):
    async with database(tmp_path) as provider:
        yield provider


async def _waiting_machine(storage, *, token: str = TOKEN, expires_in: float = 3600, provider_row: bool = True):
    """A remote provider that was created and waits for its machine to join."""
    if provider_row:
        await storage.get_storage(WorkspaceProvider).create(
            WorkspaceProvider(
                id="remote-1",
                provider=WorkspaceProviderType.REMOTE,
                config=RemoteWorkspaceConfig(machine_name="mac-mini"),
            )
        )
    await storage.get_storage(RunnerMachine).create(
        RunnerMachine(
            id="remote-1",
            join_token_hash=join_token_hash(token),
            join_token_expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
        )
    )


def _key() -> str:
    return public_key_text(Ed25519PrivateKey.generate())


async def _join(url: str, token: str, public_key: str) -> tuple[int, dict]:
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{url}/v1/runners/join", json={"token": token, "public_key": public_key}) as answer:
            return answer.status, await answer.json()


def _refusal(body: dict) -> tuple:
    return body.get("type"), body.get("title"), body.get("status"), body.get("detail")


async def test_a_token_stores_the_key_and_is_used_up(storage) -> None:
    await _waiting_machine(storage)
    public_key = _key()
    async with primer(storage) as api:
        status, body = await _join(api.url, TOKEN, public_key)
        assert (status, body) == (200, {"provider_id": "remote-1", "machine_name": "mac-mini"})
        row = await api.row()
    assert row.public_key == public_key
    assert (row.join_token_hash, row.join_token_expires_at) == (None, None)


async def test_wrong_used_and_expired_tokens_answer_the_same(storage) -> None:
    await _waiting_machine(storage, expires_in=-60)
    async with primer(storage) as api:
        expired = await _join(api.url, TOKEN, _key())
        wrong = await _join(api.url, "made-up-other-token", _key())
        await storage.get_storage(RunnerMachine).patch_if(
            "remote-1",
            {"join_token_expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
            where={"join_token_hash": [join_token_hash(TOKEN)]},
        )
        assert (await _join(api.url, TOKEN, _key()))[0] == 200
        used = await _join(api.url, TOKEN, _key())
    assert {status for status, _ in (expired, wrong, used)} == {401}
    assert _refusal(expired[1]) == _refusal(wrong[1]) == _refusal(used[1])


async def test_one_token_used_twice_at_once_works_once(storage) -> None:
    await _waiting_machine(storage)
    async with primer(storage) as api:
        answers = await asyncio.gather(*(_join(api.url, TOKEN, _key()) for _ in range(5)))
    assert sorted(status for status, _ in answers) == [200, 401, 401, 401, 401]


async def test_a_clock_a_few_seconds_behind_does_not_refuse_a_good_token(storage) -> None:
    await _waiting_machine(storage, expires_in=-5)
    async with primer(storage) as api:
        assert (await _join(api.url, TOKEN, _key()))[0] == 200


async def test_a_token_for_a_provider_that_is_gone_is_refused(storage) -> None:
    await _waiting_machine(storage, provider_row=False)
    async with primer(storage) as api:
        assert (await _join(api.url, TOKEN, _key()))[0] == 401


@pytest.mark.parametrize("public_key", ["not base64 at all", "c2hvcnQ="])
async def test_a_key_that_is_none_leaves_the_token_usable(storage, public_key) -> None:
    await _waiting_machine(storage)
    async with primer(storage) as api:
        status, body = await _join(api.url, TOKEN, public_key)
        assert status == 422
        assert TOKEN not in str(body)
        assert (await _join(api.url, TOKEN, _key()))[0] == 200


async def test_the_token_is_in_no_log_line_and_no_answer(storage, caplog) -> None:
    await _waiting_machine(storage)
    caplog.set_level(logging.DEBUG)
    async with primer(storage) as api:
        too_long = TOKEN * 20
        status, body = await _join(api.url, too_long, _key())
        assert status == 422
        assert TOKEN not in str(body)
        await _join(api.url, "made-up-wrong-token", _key())
        assert (await _join(api.url, TOKEN, _key()))[0] == 200
        await _join(api.url, TOKEN, _key())
    logged = "\n".join(record.getMessage() for record in caplog.records) + caplog.text
    assert "/v1/runners/join" in logged, "the access log was not captured"
    assert TOKEN not in logged
    assert "made-up-wrong-token" not in logged


async def test_no_runner_route_is_a_tool_or_in_the_api_document(storage) -> None:
    app = test_app(storage)
    assert not [path for path in app.openapi()["paths"] if "runners" in path]
    names = [
        f"{provider_id} {tool.id}"
        for provider_id, provider in app.state.generated_route_toolsets.providers.items()
        async for tool in provider.list_tools()
    ]
    assert names, "no generated tools to look at"
    assert not [name for name in names if "runner" in name]
    # ...and the factory wires a hub, as the lifespan does.
    assert app.state.machine_hub is not None
