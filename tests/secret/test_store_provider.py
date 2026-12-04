"""StoreSecretProvider: a name resolves from the Secret table first (the sealed value opened with SecretBox, under the access rule), then the process env (design 2026-12-03, section 2.3)."""

import pytest
from pydantic import SecretStr

from primer.access.person import Person
from primer.common.secret_box import SecretBox, is_sealed
from primer.model.access import Access
from primer.model.except_ import ConfigError
from primer.model.provider import SecretProviderConfig, SecretProviderType
from primer.model.providers.secret import StoreSecretConfig
from primer.model.secret import Secret
from primer.secret.env import EnvSecretProvider
from primer.secret.store import StoreSecretProvider

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")
PLAINTEXT = "s3cr3t-value-42"

OWNER = Person(user_id="u-1", role="user")
STRANGER = Person(user_id="u-2", role="user")
ADMIN = Person(user_id="u-3", role="admin")
RESTRICTED = Person(user_id="u-5", role="restricted")


async def _seed(
    sp,
    *,
    name: str = "deploy_key",
    value: str = PLAINTEXT,
    access: Access | None = None,
) -> Secret:
    doc = Secret(
        name=name,
        description="Deploy key for the CI runner",
        value=SecretStr(BOX.encrypt(value)),
        access=access or Access(owners=["u-1"]),
    )
    await sp.get_storage(Secret).create(doc)
    return doc


def _provider(sp) -> StoreSecretProvider:
    return StoreSecretProvider(sp, BOX)


@pytest.mark.asyncio
async def test_it_resolves_a_secret_the_identity_owns(fake_storage_provider) -> None:
    await _seed(fake_storage_provider)
    result = await _provider(fake_storage_provider).get_secret(
        "deploy_key", identity=OWNER
    )
    assert result is not None
    assert result.get_secret_value() == PLAINTEXT


@pytest.mark.asyncio
async def test_it_resolves_a_secret_the_identity_is_granted(
    fake_storage_provider,
) -> None:
    await _seed(fake_storage_provider, access=Access(grants={"u-2": "read"}))
    result = await _provider(fake_storage_provider).get_secret(
        "deploy_key", identity=STRANGER
    )
    assert result is not None
    assert result.get_secret_value() == PLAINTEXT


@pytest.mark.asyncio
async def test_it_resolves_an_admins_every_secret(fake_storage_provider) -> None:
    await _seed(fake_storage_provider, access=Access(owners=["u-9"]))
    result = await _provider(fake_storage_provider).get_secret(
        "deploy_key", identity=ADMIN
    )
    assert result is not None
    assert result.get_secret_value() == PLAINTEXT


@pytest.mark.asyncio
async def test_it_resolves_a_public_secret_for_any_full_user(
    fake_storage_provider,
) -> None:
    await _seed(fake_storage_provider, access=Access(public=True))
    result = await _provider(fake_storage_provider).get_secret(
        "deploy_key", identity=STRANGER
    )
    assert result is not None
    assert result.get_secret_value() == PLAINTEXT


@pytest.mark.asyncio
async def test_it_returns_none_for_a_secret_the_identity_may_not_use(
    fake_storage_provider, monkeypatch
) -> None:
    # The env holds the SAME name: an access refusal must not fall through to it.
    monkeypatch.setenv("PRIMER_SECRET_DEPLOY_KEY", "env-value-99")
    await _seed(fake_storage_provider)
    assert (
        await _provider(fake_storage_provider).get_secret(
            "deploy_key", identity=STRANGER
        )
        is None
    )
    assert (
        await _provider(fake_storage_provider).get_secret(
            "deploy_key", identity=RESTRICTED
        )
        is None
    )


@pytest.mark.asyncio
async def test_the_env_fallback_resolves_when_the_store_has_no_row(
    fake_storage_provider, monkeypatch
) -> None:
    monkeypatch.setenv("PRIMER_SECRET_FALLBACK_KEY", "env-value-99")
    provider = _provider(fake_storage_provider)
    result = await provider.get_secret("fallback_key", identity=OWNER)
    assert result is not None
    assert result.get_secret_value() == "env-value-99"


@pytest.mark.asyncio
async def test_none_when_the_name_is_nowhere(
    fake_storage_provider, monkeypatch
) -> None:
    monkeypatch.delenv("PRIMER_SECRET_NOWHERE", raising=False)
    assert (
        await _provider(fake_storage_provider).get_secret("nowhere", identity=OWNER)
        is None
    )


@pytest.mark.asyncio
async def test_a_resolution_without_an_identity_uses_only_public_secrets(
    fake_storage_provider,
) -> None:
    await _seed(fake_storage_provider)
    provider = _provider(fake_storage_provider)
    assert await provider.get_secret("deploy_key") is None
    await _seed(fake_storage_provider, name="public_key", access=Access(public=True))
    result = await provider.get_secret("public_key")
    assert result is not None
    assert result.get_secret_value() == PLAINTEXT


@pytest.mark.asyncio
async def test_last_used_at_moves_on_resolution(fake_storage_provider) -> None:
    doc = await _seed(fake_storage_provider)
    assert doc.last_used_at is None
    await _provider(fake_storage_provider).get_secret("deploy_key", identity=OWNER)
    stored = await fake_storage_provider.get_storage(Secret).get(doc.id)
    assert stored is not None
    assert stored.last_used_at is not None
    # The resolution stamped the row without touching the sealed value.
    assert stored.value.get_secret_value() == doc.value.get_secret_value()


@pytest.mark.asyncio
async def test_the_value_never_leaves_sealed_or_masked(fake_storage_provider) -> None:
    doc = await _seed(fake_storage_provider)
    storage = fake_storage_provider.get_storage(Secret)
    raw = storage._raw_doc(doc.id, doc)
    assert is_sealed(raw["value"])
    assert PLAINTEXT not in str(raw)

    provider = _provider(fake_storage_provider)
    result = await provider.get_secret("deploy_key", identity=OWNER)
    # A SecretStr never spells its value in str/repr, and the provider holds no plaintext of its own.
    assert PLAINTEXT not in str(result)
    assert PLAINTEXT not in repr(result)
    assert PLAINTEXT not in repr(provider)


@pytest.mark.asyncio
async def test_a_resolution_logs_no_value(fake_storage_provider, caplog) -> None:
    await _seed(fake_storage_provider)
    with caplog.at_level("DEBUG"):
        await _provider(fake_storage_provider).get_secret("deploy_key", identity=OWNER)
    assert PLAINTEXT not in caplog.text


def test_the_factory_builds_the_store_provider(fake_storage_provider) -> None:
    from primer.secret.factory import SecretProviderFactory

    cfg = SecretProviderConfig(provider=SecretProviderType.STORE)
    provider = SecretProviderFactory.create(
        cfg, storage_provider=fake_storage_provider, secret_box=BOX
    )
    assert isinstance(provider, StoreSecretProvider)


@pytest.mark.asyncio
async def test_the_default_config_is_the_store_backend(
    fake_storage_provider,
) -> None:
    """No input means the store backend (fix round 2): the Secrets page and the
    ${secret:NAME} placeholder work with no secrets: block in the config."""
    from primer.secret.factory import SecretProviderFactory

    cfg = SecretProviderConfig()
    assert cfg.provider is SecretProviderType.STORE
    assert isinstance(cfg.config, StoreSecretConfig)
    provider = SecretProviderFactory.create(
        cfg, storage_provider=fake_storage_provider, secret_box=BOX
    )
    assert isinstance(provider, StoreSecretProvider)


@pytest.mark.asyncio
async def test_the_default_config_resolves_a_stored_row_and_stamps_it(
    fake_storage_provider,
) -> None:
    """(a) through the DEFAULT config, a stored row resolves and stamps
    last_used_at - the e2e journey's assertion that the bug left unset."""
    from primer.secret.factory import SecretProviderFactory

    doc = await _seed(fake_storage_provider)
    assert doc.last_used_at is None
    provider = SecretProviderFactory.create(
        SecretProviderConfig(), storage_provider=fake_storage_provider, secret_box=BOX
    )
    result = await provider.get_secret("deploy_key", identity=OWNER)
    assert result is not None
    assert result.get_secret_value() == PLAINTEXT
    stored = await fake_storage_provider.get_storage(Secret).get(doc.id)
    assert stored is not None
    assert stored.last_used_at is not None


@pytest.mark.asyncio
async def test_the_default_config_falls_back_to_env_when_the_table_has_no_row(
    fake_storage_provider, monkeypatch,
) -> None:
    """(b) through the DEFAULT config, a name with no row resolves from
    PRIMER_SECRET_<NAME>: existing operator setups keep working."""
    from primer.secret.factory import SecretProviderFactory

    monkeypatch.setenv("PRIMER_SECRET_DEFAULT_FALLBACK", "env-default-1")
    provider = SecretProviderFactory.create(
        SecretProviderConfig(), storage_provider=fake_storage_provider, secret_box=BOX
    )
    result = await provider.get_secret("default_fallback", identity=OWNER)
    assert result is not None
    assert result.get_secret_value() == "env-default-1"


def test_the_factory_refuses_a_store_provider_without_its_backend(
    fake_storage_provider,
) -> None:
    from primer.secret.factory import SecretProviderFactory

    cfg = SecretProviderConfig(provider=SecretProviderType.STORE)
    with pytest.raises(ConfigError):
        SecretProviderFactory.create(cfg)
    with pytest.raises(ConfigError):
        SecretProviderFactory.create(cfg, storage_provider=fake_storage_provider)


@pytest.mark.asyncio
async def test_the_env_backend_is_unchanged_by_the_identity_parameter(
    fake_storage_provider, monkeypatch
) -> None:
    monkeypatch.setenv("PRIMER_SECRET_DEPLOY_KEY", "env-value-99")
    provider = EnvSecretProvider()
    result = await provider.get_secret("deploy_key", identity=OWNER)
    assert result is not None
    assert result.get_secret_value() == "env-value-99"
