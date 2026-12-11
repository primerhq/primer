"""The draft-probe system tools resolve ``${secret:NAME}`` as the acting person (spec 2.4).

``test_embedding_provider`` and ``test_cross_encoder_provider`` are how Primer drafts a provider: the call carries no live request, only the run's person. The draft's typed credentials resolve as that person before the probe (the same identity the REST draft route takes from its request), so the upstream gets the key, a name the person may not use is the same refusal the REST path gives (naming the secret, nothing sent), and a call with no person reads only public secrets. The upstream is a respx stub; nothing reaches a real provider.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
import respx
from pydantic import SecretStr

from primer.access.person import Person
from primer.api.registries import ProviderRegistry
from primer.common.secret_box import SecretBox
from primer.model.access import Access
from primer.model.except_ import ConfigError
from primer.model.principal import PrincipalRef
from primer.model.providers.cross_encoder import CrossEncoderProvider
from primer.model.providers.embedding import EmbeddingProvider
from primer.model.secret import Secret
from primer.model.user import User
from primer.model.yield_ import ToolContext
from primer.llm.gemini import GEMINI_BASE_URL
from primer.secret.placeholders import resolve_row
from primer.secret.store import StoreSecretProvider
from primer.toolset.system import build_system_toolset

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")
KEY = "sk-draft-probe-0123456789"
EMB_URL = "http://emb.test/v1"
HUB = "https://hub.test"
MODEL = "BAAI/bge-small-en-v1.5"
DRAFTS = {
    "test_embedding_provider": {"provider": "openai", "config": {"url": EMB_URL, "api_key": "${secret:MINE_KEY}"}},
    "test_cross_encoder_provider": {"provider": "huggingface", "config": {"token": "${secret:MINE_KEY}"}, "models": [{"name": MODEL}]},
}


async def _seed(sp) -> None:
    for uid in ("u1", "u2"):
        await sp.get_storage(User).create(
            User(id=uid, username=uid, password_hash=None, created_at=datetime.now(UTC), role="user")
        )
    await sp.get_storage(Secret).create(Secret(
        name="MINE_KEY", description="a planted dummy secret",
        value=SecretStr(BOX.encrypt(KEY)), access=Access(owners=["u1"]),
    ))
    await sp.get_storage(Secret).create(Secret(
        name="PUBLIC_KEY", description="a planted dummy secret",
        value=SecretStr(BOX.encrypt(KEY)), access=Access(public=True),
    ))


def _toolset(sp) -> object:
    registry = ProviderRegistry(
        sp, llm_factory=lambda p: object(), embedder_factory=lambda p: object(),
        cross_encoder_factory=lambda p: object(), toolset_factory=lambda p: object(),
    )
    return build_system_toolset(storage_provider=sp, provider_registry=registry, secret_provider=StoreSecretProvider(sp, BOX))


def _ctx(uid: str) -> ToolContext:
    return ToolContext(
        tool_call_id="t1", session_id=None, workspace_id=None,
        initiated_by=PrincipalRef(type="user", id=uid, display=uid, source="local", user_id=uid, role="user"),
    )


@pytest.fixture(autouse=True)
def _hub_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HF_ENDPOINT", HUB)


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("tool", DRAFTS)
async def test_the_draft_probed_over_the_tool_sends_the_resolved_key(fake_storage_provider, tool: str) -> None:
    """The call's person owns the secret, so the probe goes out with the value, not the placeholder."""
    sp = fake_storage_provider
    await _seed(sp)
    stub = respx.get(f"{EMB_URL}/models").mock(return_value=httpx.Response(200, json={"data": [{"id": "m1"}]}))
    if tool == "test_cross_encoder_provider":
        stub = respx.get(f"{HUB}/api/models/{MODEL}/auth-check").mock(return_value=httpx.Response(200))

    result = await _toolset(sp).call(tool_name=tool, arguments=DRAFTS[tool], ctx=_ctx("u1"))

    assert result.is_error is False, result.output
    assert stub.calls.call_count == 1
    assert stub.calls.last.request.headers["Authorization"] == f"Bearer {KEY}"
    assert "${secret:MINE_KEY}" not in result.output


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("tool", DRAFTS)
async def test_a_name_the_person_may_not_use_is_the_rest_refusal_and_sends_nothing(fake_storage_provider, tool: str) -> None:
    """u2 calls with u1's private secret: the tool answers with exactly the error the REST draft route raises (the resolution's ConfigError message) and the upstream is never asked."""
    sp = fake_storage_provider
    await _seed(sp)
    site = "the draft embedding provider" if tool == "test_embedding_provider" else "the draft cross-encoder provider"
    cls = EmbeddingProvider if tool == "test_embedding_provider" else CrossEncoderProvider
    row = cls.model_validate({
        "id": "_probe", "provider": DRAFTS[tool]["provider"], "config": DRAFTS[tool]["config"],
        "models": DRAFTS[tool].get("models") or [{"name": "_probe"}], "limits": {"max_concurrency": 1},
    })

    with pytest.raises(ConfigError) as rest_err:
        await resolve_row(row, StoreSecretProvider(sp, BOX), identity=Person("u2", "user"), site=site)

    result = await _toolset(sp).call(tool_name=tool, arguments=DRAFTS[tool], ctx=_ctx("u2"))

    assert result.is_error is True
    assert json.loads(result.output)["message"] == rest_err.value.message
    assert "MINE_KEY" in result.output and KEY not in result.output
    assert respx.calls.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_the_key_never_reaches_the_tool_result_when_the_upstream_quotes_it(fake_storage_provider) -> None:
    """The upstream fails and its error body quotes the resolved key (Gemini's failure text carries the response body): the probe's answer is an error envelope with the configured secret scrubbed out of it, never a leak."""
    sp = fake_storage_provider
    await _seed(sp)
    respx.get(f"{GEMINI_BASE_URL}/models").mock(
        return_value=httpx.Response(502, text=f"upstream rejected: bad key {KEY}"),
    )

    result = await _toolset(sp).call(
        tool_name="test_embedding_provider",
        arguments={"provider": "gemini", "config": {"api_key": "${secret:MINE_KEY}"}},
        ctx=_ctx("u1"),
    )

    assert result.is_error is False  # a failed probe is an answer, not a tool error
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert KEY not in result.output


@pytest.mark.asyncio
@respx.mock
async def test_a_call_with_no_person_reads_only_public_secrets(fake_storage_provider) -> None:
    """No context, no actor: the call holds nobody (``Person(None, "user")``). u1's private secret is the same refusal as for the stranger, and the public one resolves."""
    sp = fake_storage_provider
    await _seed(sp)

    refused = await _toolset(sp).call(
        tool_name="test_embedding_provider",
        arguments={"provider": "openai", "config": {"url": EMB_URL, "api_key": "${secret:MINE_KEY}"}},
    )
    assert refused.is_error is True
    assert "MINE_KEY" in refused.output and respx.calls.call_count == 0

    stub = respx.get(f"{EMB_URL}/models").mock(return_value=httpx.Response(200, json={"data": [{"id": "m1"}]}))
    granted = await _toolset(sp).call(
        tool_name="test_embedding_provider",
        arguments={"provider": "openai", "config": {"url": EMB_URL, "api_key": "${secret:PUBLIC_KEY}"}},
    )
    assert granted.is_error is False, granted.output
    assert stub.calls.last.request.headers["Authorization"] == f"Bearer {KEY}"
