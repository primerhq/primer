"""Spec 2.4 workspace template env: a template or override env value may be
``${secret:NAME}``, resolved when the workspace starts, for the creator; a
name the creator may not use fails closed, naming the secret. Only the live
backend gets the value - the template object the caller held (and with it
the durable row written from it) keeps the placeholder."""

import pytest
from pydantic import SecretStr

from primer.access.person import Person
from primer.api.registries.workspace_registry import WorkspaceRegistry
from primer.bootstrap.defaults import (
    RESERVED_LOCAL_WORKSPACE_PROVIDER,
    RESERVED_LOCAL_WORKSPACE_TEMPLATE,
    RESERVED_WORKSPACE_PROVIDERS,
    RESERVED_WORKSPACE_TEMPLATES,
)
from primer.int.secret_provider import SecretProvider
from primer.model.access import Access
from primer.model.except_ import ConfigError
from primer.model.workspace import WorkspaceProvider, WorkspaceTemplate

VALUE = "s3cr3t-value-42"


class _FakeSecretProvider(SecretProvider):
    def __init__(
        self, secrets: dict[str, str], *, denied: frozenset[str] = frozenset()
    ) -> None:
        self._secrets = secrets
        self._denied = denied
        self.calls: list[tuple[str, object]] = []

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def get_secret(self, name: str, *, identity=None) -> SecretStr | None:
        self.calls.append((name, identity))
        if name in self._denied:
            return None
        value = self._secrets.get(name)
        return SecretStr(value) if value is not None else None


class _CapturingBackend:
    """Records the template and overrides materialise hands to a backend."""

    def __init__(self, provider) -> None:
        self.created: list[tuple] = []

    async def initialize(self) -> None:
        return None

    async def create(
        self, template, *, overrides=None, workspace_id=None, resolvers=None
    ):
        self.created.append((template, overrides))
        return object()


async def _world(
    sp, secret
) -> tuple[WorkspaceRegistry, _CapturingBackend, WorkspaceTemplate]:
    from primer.api.registries.workspace_registry import WorkspaceRegistry as _WR

    template = WorkspaceTemplate(
        **{
            **RESERVED_WORKSPACE_TEMPLATES[RESERVED_LOCAL_WORKSPACE_TEMPLATE],
            "env": {"API_KEY": SecretStr("${secret:API_KEY}")},
        }
    )
    await sp.get_storage(WorkspaceProvider).create(
        WorkspaceProvider(
            **RESERVED_WORKSPACE_PROVIDERS[RESERVED_LOCAL_WORKSPACE_PROVIDER],
            access=Access(public=True),
        )
    )
    await sp.get_storage(WorkspaceTemplate).create(template)
    backend = _CapturingBackend(None)
    registry = _WR(sp, factory=lambda provider: backend, secret_provider=secret)
    return registry, backend, template


@pytest.mark.asyncio
async def test_a_template_env_placeholder_resolves_for_the_creator(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"API_KEY": VALUE})
    registry, backend, template = await _world(sp, secret)
    person = Person("u-ada", "user")

    await registry.materialise(template=template, person=person)

    built_template, _overrides = backend.created[0]
    # The backend got the RESOLVED env...
    assert built_template.env["API_KEY"].get_secret_value() == VALUE
    # ...resolved for the creator...
    assert secret.calls == [("API_KEY", person)]
    # ...and the caller's template (what a durable row would snapshot)
    # keeps the placeholder.
    assert template.env["API_KEY"].get_secret_value() == "${secret:API_KEY}"


@pytest.mark.asyncio
async def test_an_override_env_placeholder_resolves_for_the_creator(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({"API_KEY": VALUE})
    registry, backend, _template = await _world(sp, secret)
    from primer.model.workspace import WorkspaceTemplateOverrides

    overrides = WorkspaceTemplateOverrides(
        env={"EXTRA": SecretStr("${secret:API_KEY}"), "PLAIN": SecretStr("lit")}
    )
    person = Person("u-ada", "user")

    await registry.materialise(
        template=await sp.get_storage(WorkspaceTemplate).get(
            RESERVED_WORKSPACE_TEMPLATES[RESERVED_LOCAL_WORKSPACE_TEMPLATE]["id"]
        ),
        overrides=overrides,
        person=person,
    )

    built_template, built_overrides = backend.created[0]
    assert built_overrides.env["EXTRA"].get_secret_value() == VALUE
    assert built_overrides.env["PLAIN"].get_secret_value() == "lit"
    assert secret.calls == [("API_KEY", person)] * 2


@pytest.mark.asyncio
async def test_a_secret_the_creator_may_not_use_fails_closed_naming_it(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    secret = _FakeSecretProvider({}, denied=frozenset({"API_KEY"}))
    registry, backend, template = await _world(sp, secret)
    person = Person("u-ada", "user")

    with pytest.raises(ConfigError, match="API_KEY"):
        await registry.materialise(template=template, person=person)

    assert backend.created == []  # nothing was built
    assert secret.calls == [("API_KEY", person)]


@pytest.mark.asyncio
async def test_an_unwired_registry_leaves_placeholders_alone(
    fake_storage_provider,
) -> None:
    sp = fake_storage_provider
    registry, backend, template = await _world(sp, None)

    await registry.materialise(template=template, person=Person("u-ada", "user"))

    built_template, _overrides = backend.created[0]
    assert built_template.env["API_KEY"].get_secret_value() == "${secret:API_KEY}"
