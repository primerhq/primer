"""Provider credentials: every provider row's ``SecretStr`` field may
hold ``${secret:NAME}``; the registry resolves it when the provider is built
(a process-level build holds no run identity, so only public and env secrets
read), and a name it may not use fails closed with a ``ConfigError`` naming
the secret."""

import pytest
from pydantic import SecretStr

from primer.api.app import create_app
from primer.api.config import AppConfig
from primer.api.registries._per_row import PerRowRegistry
from primer.api.registries.artifact_storage_registry import ArtifactStorageRegistry
from primer.api.registries.provider_registry import ProviderRegistry
from primer.api.registries.web_fetch_registry import WebFetchRegistry
from primer.api.registries.web_search_registry import WebSearchRegistry
from primer.model.except_ import ConfigError
from primer.model.model_profile import ModelProfileConfig
from primer.model.provider import (
    AnthropicConfig,
    ArtifactStorageProvider,
    ArtifactStorageProviderType,
    Limits,
    LLMProvider,
    LLMProviderType,
    S3ArtifactConfig,
    Toolset,
)
from primer.model.providers.toolset import (
    HttpConfig,
    McpConfig,
    ToolsetProviderType,
    TransportType,
)
from primer.model.scheduler import RuntimeMode
from primer.model.web_fetch import (
    FirecrawlFetchConfig,
    WebFetchProvider,
    WebFetchProviderType,
)
from primer.model.web_search import (
    ExaConfig,
    WebSearchProvider,
    WebSearchProviderType,
)
from primer.model_profile import ResolvedModel
from tests._support.fake_secrets import RecordingSecretProvider as _FakeSecretProvider
from tests._support.secret_rows import KINDS, MODELS, Built, build, credential_of, credential_row

VALUE = "s3cr3t-value-42"


def _llm_row(api_key: str) -> LLMProvider:
    return LLMProvider(
        id="p1",
        provider=LLMProviderType.ANTHROPIC,
        models=[
            ResolvedModel(
                profile_id="test-profile",
                provider_id="test-provider",
                model_name="claude-sonnet-4-5",
                context_length=200_000,
                config=ModelProfileConfig(),
            )
        ],
        config=AnthropicConfig(api_key=SecretStr(api_key)),
        limits=Limits(max_concurrency=4),
    )


@pytest.mark.asyncio
async def test_an_llm_api_key_placeholder_resolves_at_build(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"LLM_KEY": "llm-1"})
    sp.get_storage(LLMProvider)._data["p1"] = _llm_row("${secret:LLM_KEY}")

    llm = await ProviderRegistry(sp, secret_provider=secret).get_llm("p1")

    # The built adapter holds the RESOLVED credential...
    assert llm._provider.config.api_key.get_secret_value() == "llm-1"
    # ...resolved for no identity (a process-level build)...
    assert secret.calls == [("LLM_KEY", None)]
    # ...and the stored row still holds the placeholder.
    assert (
        await sp.get_storage(LLMProvider).get("p1")
    ).config.api_key.get_secret_value() == "${secret:LLM_KEY}"


@pytest.mark.asyncio
async def test_an_unknown_llm_secret_fails_closed_naming_it(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    sp.get_storage(LLMProvider)._data["p1"] = _llm_row("${secret:NOPE}")
    registry = ProviderRegistry(sp, secret_provider=_FakeSecretProvider({}))

    with pytest.raises(ConfigError, match="NOPE"):
        await registry.get_llm("p1")


@pytest.mark.asyncio
async def test_an_llm_row_without_placeholders_never_touches_the_provider(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({})
    sp.get_storage(LLMProvider)._data["p1"] = _llm_row("sk-literal")

    llm = await ProviderRegistry(sp, secret_provider=secret).get_llm("p1")

    assert llm._provider.config.api_key.get_secret_value() == "sk-literal"
    assert secret.calls == []


def _toolset_row(header: str) -> Toolset:
    return Toolset(
        id="ts1",
        provider=ToolsetProviderType.MCP,
        config=McpConfig(
            transport=TransportType.HTTP,
            config=HttpConfig(
                url="https://mcp.example/mcp",
                headers={"Authorization": SecretStr(header)},
            ),
        ),
    )


@pytest.mark.asyncio
async def test_an_mcp_toolset_header_placeholder_resolves_at_build(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"H_KEY": VALUE})
    sp.get_storage(Toolset)._data["ts1"] = _toolset_row("Bearer ${secret:H_KEY}")

    provider = await ProviderRegistry(sp, secret_provider=secret).get_toolset("ts1")

    assert provider is not None
    assert secret.calls == [("H_KEY", None)]
    # The stored row keeps the placeholder (provider rows are cached and
    # served on read paths).
    assert (await sp.get_storage(Toolset).get("ts1")).config.config.headers[
        "Authorization"
    ].get_secret_value() == "Bearer ${secret:H_KEY}"


@pytest.mark.asyncio
async def test_an_unknown_toolset_secret_fails_closed_naming_it(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    sp.get_storage(Toolset)._data["ts1"] = _toolset_row("${secret:NOPE}")
    registry = ProviderRegistry(sp, secret_provider=_FakeSecretProvider({}))

    with pytest.raises(ConfigError, match="NOPE"):
        await registry.get_toolset("ts1")


@pytest.mark.asyncio
async def test_a_web_fetch_api_key_placeholder_resolves_at_build(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"WF_KEY": "fc-1"})
    sp.get_storage(WebFetchProvider)._data["wf1"] = WebFetchProvider(
        id="wf1",
        provider_type=WebFetchProviderType.FIRECRAWL,
        config=FirecrawlFetchConfig(api_key=SecretStr("${secret:WF_KEY}")),
    )

    adapter = await WebFetchRegistry(
        storage=sp.get_storage(WebFetchProvider), secret_provider=secret
    ).get("wf1")

    assert adapter._config.api_key.get_secret_value() == "fc-1"
    assert secret.calls == [("WF_KEY", None)]


@pytest.mark.asyncio
async def test_a_web_search_api_key_placeholder_resolves_at_build(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"WS_KEY": "exa-1"})
    sp.get_storage(WebSearchProvider)._data["ws1"] = WebSearchProvider(
        id="ws1",
        provider_type=WebSearchProviderType.EXA,
        config=ExaConfig(api_key=SecretStr("${secret:WS_KEY}")),
    )

    adapter = await WebSearchRegistry(
        storage=sp.get_storage(WebSearchProvider), secret_provider=secret
    ).get("ws1")

    assert adapter._config.api_key.get_secret_value() == "exa-1"
    assert secret.calls == [("WS_KEY", None)]


class _NoopStorage:
    """A stand-in artifact store: get_provider only builds, initialises and caches."""

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_an_artifact_storage_credential_placeholder_resolves_at_build(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"AK": "ak-1", "SK": "sk-1"})
    sp.get_storage(ArtifactStorageProvider)._data["s3-1"] = ArtifactStorageProvider(
        id="s3-1",
        provider=ArtifactStorageProviderType.S3,
        config=S3ArtifactConfig(
            bucket="b",
            access_key=SecretStr("${secret:AK}"),
            secret_key=SecretStr("${secret:SK}"),
        ),
    )
    captured: list[ArtifactStorageProvider] = []

    def factory(row, storage_provider) -> _NoopStorage:
        captured.append(row)
        return _NoopStorage()

    await ArtifactStorageRegistry(
        storage=sp.get_storage(ArtifactStorageProvider),
        storage_provider=sp,
        factory=factory,
        secret_provider=secret,
    ).get_provider("s3-1")

    # The factory (the provider build) received the RESOLVED row.
    assert captured[0].config.access_key.get_secret_value() == "ak-1"
    assert captured[0].config.secret_key.get_secret_value() == "sk-1"
    assert sorted(name for name, _ in secret.calls) == ["AK", "SK"]
    # The stored row keeps the placeholders.
    stored = await sp.get_storage(ArtifactStorageProvider).get("s3-1")
    assert stored.config.access_key.get_secret_value() == "${secret:AK}"


# Search and speech providers: the password or api key of the row, built through their own registries.


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_search_or_speech_credential_resolves_at_build(fake_storage_provider, kind: str) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"DB_KEY": VALUE})
    sp.get_storage(MODELS[kind])._data["row-1"] = credential_row(kind, "${secret:DB_KEY}")
    captured: list = []

    await build(kind, sp, secret_provider=secret, factory=lambda row: (captured.append(row), Built())[1])

    assert [credential_of(row) for row in captured] == [VALUE]
    assert secret.calls == [("DB_KEY", None)]
    assert credential_of(await sp.get_storage(MODELS[kind]).get("row-1")) == "${secret:DB_KEY}"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_an_unknown_search_or_speech_secret_fails_closed_before_the_build(fake_storage_provider, kind: str) -> None:
    sp = fake_storage_provider
    sp.get_storage(MODELS[kind])._data["row-1"] = credential_row(kind, "${secret:NOPE}")
    captured: list = []

    with pytest.raises(ConfigError, match="NOPE"):
        await build(kind, sp, secret_provider=_FakeSecretProvider({}), factory=lambda row: captured.append(row))

    assert captured == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_literal_search_or_speech_credential_never_touches_the_provider(fake_storage_provider, kind: str) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({})
    sp.get_storage(MODELS[kind])._data["row-1"] = credential_row(kind, "literal-value")
    captured: list = []

    await build(kind, sp, secret_provider=secret, factory=lambda row: (captured.append(row), Built())[1])

    assert [credential_of(row) for row in captured] == ["literal-value"]
    assert secret.calls == []


@pytest.mark.asyncio
async def test_every_per_row_registry_of_a_started_app_can_resolve_a_reference(fake_storage_provider, monkeypatch) -> None:
    monkeypatch.setattr("primer.api.app._build_storage_provider", lambda _cfg: fake_storage_provider)
    app = create_app(AppConfig(runtime_mode=RuntimeMode.API_PLUS_WORKER, scheduler=None))
    async with app.router.lifespan_context(app):
        registries = {n: v for n, v in app.state._state.items() if isinstance(v, PerRowRegistry)}  # noqa: SLF001
        unwired = [n for n, r in registries.items() if r._secret_provider is None or r._storage_provider is None]  # noqa: SLF001

    assert {"semantic_search_registry", "stt_registry", "tts_registry"} <= set(registries), sorted(registries)
    assert unwired == []
