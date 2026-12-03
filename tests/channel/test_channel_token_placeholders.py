"""Spec 2.4 channel tokens: a value that is exactly one ``${secret:NAME}`` placeholder passes the model
validators, and the platform's prefix rule applies to the RESOLVED value at provider build - a wrong
prefix is a ``ConfigError`` naming the secret, never the value. A literal token keeps the model's
rule (a placeholder embedded in a longer value is judged on the value as written)."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from primer.api.registries.channel_registry import ChannelRegistry
from primer.int.secret_provider import SecretProvider
from primer.model.channel import (
    Channel,
    ChannelProvider,
    ChannelProviderType,
    DiscordChannelProviderConfig,
    SlackChannelProviderConfig,
    TelegramChannelProviderConfig,
    channel_token_problem,
    placeholder_token_violations,
)
from primer.model.except_ import ConfigError
from primer.secret.placeholders import is_placeholder, placeholder_name

VALUE = "s3cr3t-value-42"

_PLATFORM_CONFIGS = [
    pytest.param(
        ChannelProviderType.SLACK,
        {"app_token": "${secret:APP}", "bot_token": "${secret:BOT}"},
    ),
    pytest.param(ChannelProviderType.TELEGRAM, {"bot_token": "${secret:BOT}"}),
    pytest.param(ChannelProviderType.DISCORD, {"bot_token": "${secret:BOT}"}),
]


class _FakeSecretProvider(SecretProvider):
    """A secret provider over a fixed set; records ``(name, identity)`` per read."""

    def __init__(self, secrets: dict[str, str]) -> None:
        self._secrets = secrets
        self.calls: list[tuple[str, object]] = []

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def get_secret(self, name: str, *, identity=None) -> SecretStr | None:
        self.calls.append((name, identity))
        value = self._secrets.get(name)
        return SecretStr(value) if value is not None else None


# ---- the model seam -------------------------------------------------------------


@pytest.mark.parametrize("provider,config", _PLATFORM_CONFIGS)
def test_a_bare_placeholder_passes_the_model_validators(
    provider: ChannelProviderType, config: dict
) -> None:
    row = ChannelProvider(id="cp1", provider=provider, config=config)
    assert row.config  # constructed


@pytest.mark.parametrize(
    "provider,config",
    [
        pytest.param(
            ChannelProviderType.SLACK, {"app_token": "xapp-kept", "bot_token": "nope"}
        ),
        pytest.param(ChannelProviderType.TELEGRAM, {"bot_token": "x"}),
        pytest.param(ChannelProviderType.DISCORD, {"bot_token": "short"}),
    ],
)
def test_a_literal_token_still_needs_its_platform_shape(
    provider: ChannelProviderType, config: dict
) -> None:
    with pytest.raises(ValueError):
        ChannelProvider(id="cp1", provider=provider, config=config)


def test_an_embedded_placeholder_is_still_judged_as_written() -> None:
    # Not exactly ONE placeholder: the field validator's rule still applies to
    # the value as written (and the build-time re-check does not see it).
    assert not is_placeholder("xapp-${secret:APP}")
    assert is_placeholder("${secret:APP}")
    assert placeholder_name("${secret:APP}") == "APP"
    assert placeholder_name("xapp-${secret:APP}") is None


def test_the_rest_rule_skips_a_whole_placeholder_but_not_a_literal() -> None:
    config = SlackChannelProviderConfig(
        app_token=SecretStr("${secret:APP}"), bot_token=SecretStr("${secret:BOT}")
    )
    assert channel_token_problem(config) is None
    # model_copy (no re-validation) is how a resolved row with a wrong shape is
    # built: the rule sees it.
    broken = config.model_copy(update={"bot_token": SecretStr("bad")})
    field, message = channel_token_problem(broken)
    assert field == "bot_token" and "xoxb" in message


def test_the_violation_helper_names_the_secret_of_a_bad_resolution() -> None:
    raw = SlackChannelProviderConfig(
        app_token=SecretStr("${secret:APP}"), bot_token=SecretStr("${secret:BOT}")
    )
    resolved = raw.model_copy(
        update={"app_token": SecretStr("xapp-real"), "bot_token": SecretStr("bad")}
    )
    assert placeholder_token_violations(raw, resolved) == [
        ("BOT", "bot_token must start with 'xoxb-' (Slack bot token)")
    ]
    good = raw.model_copy(
        update={
            "app_token": SecretStr("xapp-real"),
            "bot_token": SecretStr("xoxb-real-bot"),
        }
    )
    assert placeholder_token_violations(raw, good) == []
    # A literal field (already judged by the model) is not re-judged here:
    # only the whole-placeholder field is, on its resolved value.
    literal = SlackChannelProviderConfig(
        app_token=SecretStr("xapp-real"), bot_token=SecretStr("${secret:BOT}")
    )
    bad = literal.model_copy(update={"bot_token": SecretStr("bad")})
    assert placeholder_token_violations(literal, bad) == [
        ("BOT", "bot_token must start with 'xoxb-' (Slack bot token)")
    ]
    good = literal.model_copy(update={"bot_token": SecretStr("xoxb-real-bot")})
    assert placeholder_token_violations(literal, good) == []


# ---- the provider build ----------------------------------------------------------


class _DummyAdapter:
    def __init__(self) -> None:
        self.stt_registry = None


class _CapturingFactory:
    """Stands in for ``primer.channel.factory.build_adapter``: records the rows it was given."""

    def __init__(self) -> None:
        self.rows: list[tuple[Channel, ChannelProvider]] = []

    async def __call__(self, provider, channel, inbox, **kwargs) -> _DummyAdapter:
        self.rows.append((channel, provider))
        return _DummyAdapter()


async def _world(
    sp, secret: _FakeSecretProvider
) -> tuple[ChannelRegistry, _CapturingFactory, Channel, ChannelProvider]:
    factory = _CapturingFactory()
    registry = ChannelRegistry(
        channel_storage=sp.get_storage(Channel),
        channel_provider_storage=sp.get_storage(ChannelProvider),
        inbox=None,
        secret_provider=secret,
    )
    provider = ChannelProvider(
        id="cp1",
        provider=ChannelProviderType.SLACK,
        config={"app_token": "${secret:APP}", "bot_token": "${secret:BOT}"},
    )
    channel = Channel(
        id="ch1",
        provider="slack",
        provider_id="cp1",
        external_id="ext-1",
        config={"chats": {"enabled": True}},
    )
    await sp.get_storage(ChannelProvider).create(provider)
    await sp.get_storage(Channel).create(channel)
    return registry, factory, channel, provider


@pytest.mark.asyncio
async def test_a_correct_resolution_builds_the_adapter_with_the_resolved_token(
    fake_storage_provider, monkeypatch
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"APP": "xapp-real", "BOT": f"xoxb-{VALUE}"})
    registry, factory, channel, provider = await _world(sp, secret)
    monkeypatch.setattr("primer.api.registries.channel_registry.build_adapter", factory)

    adapter = await registry._build_locked(channel, provider)

    assert isinstance(adapter, _DummyAdapter)
    built = factory.rows[0][1]
    assert built.config.bot_token.get_secret_value() == f"xoxb-{VALUE}"
    assert secret.calls == [("APP", None), ("BOT", None)]
    # The stored row keeps the placeholders.
    stored = await sp.get_storage(ChannelProvider).get("cp1")
    assert (
        stored is not None
        and stored.config.app_token.get_secret_value() == "${secret:APP}"
    )


@pytest.mark.asyncio
async def test_a_wrong_resolved_prefix_fails_closed_naming_the_secret(
    fake_storage_provider, monkeypatch
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"APP": "xapp-real", "BOT": "not-a-slack-bot-token"})
    registry, factory, channel, provider = await _world(sp, secret)
    monkeypatch.setattr("primer.api.registries.channel_registry.build_adapter", factory)

    with pytest.raises(ConfigError) as exc:
        await registry._build_locked(channel, provider)

    message = str(exc.value)
    assert "BOT" in message and "cp1" in message
    assert "not-a-slack-bot-token" not in message  # the value is never in the error
    assert factory.rows == []  # nothing was built
