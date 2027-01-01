"""A reference resolves as the row's accountable person.

The write surfaces stamp ``secret_referrer`` (a new or changed reference records the writer,
unchanged references keep the recorded person), and every build site resolves the row's
placeholders as that person's LIVE user row: an admin's rights hold, a user's ``read`` is
checked as of now, and a disabled or deleted referrer fails the build closed naming the
secret and the reason. A row without a referrer (written before this change) keeps today's
behaviour.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request
from pydantic import BaseModel, SecretStr

from primer.access.person import Person
from primer.api.errors import register_error_handlers
from primer.api.registries.provider_registry import ProviderRegistry
from primer.api.registries.workspace_registry import WorkspaceRegistry, new_workspace_row
from primer.api.routers.providers import toolset_router
from primer.api.routers.workspaces import template_router
from primer.common.secret_box import SecretBox
from primer.model.access import Access
from primer.common.entity_checks import EntityCheckError
from primer.model.except_ import ConfigError
from primer.model.model_profile import ModelProfileConfig
from primer.model.principal import Principal, PrincipalRef
from primer.model.provider import (
    AnthropicConfig,
    Limits,
    LLMProvider,
    LLMProviderType,
    Toolset,
)
from primer.model.providers.toolset import (
    HttpConfig,
    McpConfig,
    PythonConfig,
    ToolsetProviderType,
    TransportType,
)
from primer.model.secret import Secret
from primer.model.user import User
from primer.model.workspace import (
    Workspace,
    WorkspaceProvider,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.model.yield_ import ToolContext
from primer.secret.references import referrer_identity, referrer_to_record, secret_referrer_after_write
from primer.secret.store import StoreSecretProvider
from primer.storage.sqlite import SqliteStorageProvider
from primer.toolset.system import build_system_toolset
from tests._support.api_users import as_user as _as
from tests._support.fake_secrets import RecordingSecretProvider as _FakeSecretProvider
from tests._support.secret_rows import KINDS, MODELS, Built, build, credential_of, credential_row

BOX = SecretBox.from_key_material("test-encryption-key-0123456789")
VALUE = "planted-dummy-value"
MINE_REF = "${secret:MINE_KEY}"
BOB_REF = "${secret:OTHER_KEY}"


# ===========================================================================
# The stamp: a new or changed reference records the writer
# ===========================================================================


def _runtime_meta() -> WorkspaceRuntimeMeta:
    return WorkspaceRuntimeMeta(url="ws://runtime.local:5959", token=SecretStr("planted-dummy-token"))


class _StampRow(BaseModel):
    """A minimal row: one credential field and the server-set referrer."""

    key: SecretStr = SecretStr("")
    secret_referrer: str | None = None


def _row(key: str, referrer: str | None = None) -> _StampRow:
    return _StampRow(key=SecretStr(key), secret_referrer=referrer)


class TestTheReferrerStamp:
    def test_a_create_with_a_reference_records_the_writer(self) -> None:
        assert secret_referrer_after_write(_row(MINE_REF), None, "u1") == "u1"

    def test_a_create_without_references_records_nobody(self) -> None:
        assert secret_referrer_after_write(_row("literal"), None, "u1") is None

    def test_a_changed_reference_records_the_writer(self) -> None:
        assert secret_referrer_after_write(_row(BOB_REF), _row(MINE_REF, "u0"), "u1") == "u1"

    def test_unchanged_references_keep_the_recorded_person(self) -> None:
        assert secret_referrer_after_write(_row(MINE_REF), _row(MINE_REF, "u0"), "u1") == "u0"

    def test_removed_references_keep_the_recorded_person(self) -> None:
        assert secret_referrer_after_write(_row("literal"), _row(MINE_REF, "u0"), "u1") == "u0"

    def test_a_pre_change_row_without_a_referrer_keeps_none(self) -> None:
        # A reference written before this change is "unchanged" by a round trip: no person is recorded yet.
        assert secret_referrer_after_write(_row(MINE_REF), _row(MINE_REF), "u1") is None

    def test_a_principal_without_a_user_id_records_nobody(self) -> None:
        assert secret_referrer_after_write(_row(MINE_REF), None, None) is None
        assert secret_referrer_after_write(_row("literal"), _row("literal", "u0"), None) == "u0"


# ===========================================================================
# The identity: the live user row of the referrer
# ===========================================================================


async def _seed_users(sp, disabled: dict[str, bool] | None = None) -> None:
    for uid, role in [("u1", "user"), ("a1", "admin"), ("u2", "user")]:
        await sp.get_storage(User).create(
            User(id=uid, username=uid, password_hash=None, created_at=datetime.now(UTC),
                 role=role, disabled=(disabled or {}).get(uid, False))
        )


async def _seed_secret(sp, name: str, owner: str | None, *, public: bool = False) -> Secret:
    secret = Secret(name=name, description="A planted dummy secret",
                    value=SecretStr(BOX.encrypt(VALUE)),
                    access=Access(owners=[owner] if owner else [], public=public))
    await sp.get_storage(Secret).create(secret)
    return secret


class TestTheRecordedPerson:
    """``referrer_to_record``: who an admin-written row records when somebody acts on it."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("credential", "recorded", "acting", "expected"),
        [
            (MINE_REF, None, ("a1", "admin"), "a1"),       # nobody recorded
            (MINE_REF, "u1", ("a1", "admin"), None),       # a live reader is kept
            (MINE_REF, "gone", ("a1", "admin"), "a1"),     # deleted
            (MINE_REF, "off", ("a1", "admin"), "a1"),      # disabled
            (MINE_REF, "u2", ("a1", "admin"), "a1"),       # may no longer read it
            ("literal", None, ("a1", "admin"), None),      # no reference
            (MINE_REF, None, (None, "system"), None),      # no user behind the caller
        ],
    )
    async def test_the_recorded_person_is_kept_or_replaced(
        self, fake_storage_provider, credential: str, recorded: str | None, acting: tuple, expected: str | None,
    ) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        await sp.get_storage(User).create(
            User(id="off", username="off", password_hash=None, created_at=datetime.now(UTC), role="admin", disabled=True)
        )
        await _seed_secret(sp, "MINE_KEY", "u1")

        got = await referrer_to_record(
            _row(credential, recorded), Person(*acting), sp, StoreSecretProvider(sp, BOX),
        )

        assert got == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("credential", "name"), [(MINE_REF, "MINE_KEY"), ("${secret:NOPE}", "NOPE")])
    async def test_an_acting_person_who_may_not_use_the_secret_is_refused(
        self, fake_storage_provider, credential: str, name: str,
    ) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        await _seed_secret(sp, "MINE_KEY", "u1")
        row = _row(credential)

        with pytest.raises(EntityCheckError) as exc:
            await referrer_to_record(row, Person("u2", "user"), sp, StoreSecretProvider(sp, BOX))

        assert name in exc.value.tool_message()
        assert row.secret_referrer is None


class TestReferrerIdentity:
    @pytest.mark.asyncio
    async def test_a_set_referrer_resolves_as_the_live_user_row(self, fake_storage_provider) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        row = _row(MINE_REF, referrer="u1")
        assert await referrer_identity(row, sp, site="the row") == Person(user_id="u1", role="user")

    @pytest.mark.asyncio
    async def test_an_admin_referrer_keeps_the_admin_role(self, fake_storage_provider) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        row = _row(MINE_REF, referrer="a1")
        assert await referrer_identity(row, sp, site="the row") == Person(user_id="a1", role="admin")

    @pytest.mark.asyncio
    async def test_a_disabled_referrer_fails_closed_naming_the_secret(self, fake_storage_provider) -> None:
        sp = fake_storage_provider
        await _seed_users(sp, disabled={"u1": True})
        row = _row(MINE_REF, referrer="u1")
        with pytest.raises(ConfigError) as exc:
            await referrer_identity(row, sp, site="the row")
        assert "MINE_KEY" in str(exc.value)
        assert "disabled" in str(exc.value)

    @pytest.mark.asyncio
    async def test_a_deleted_referrer_fails_closed_naming_the_secret(self, fake_storage_provider) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        row = _row(MINE_REF, referrer="u9")
        with pytest.raises(ConfigError) as exc:
            await referrer_identity(row, sp, site="the row")
        assert "MINE_KEY" in str(exc.value)
        assert "u9" in str(exc.value)

    @pytest.mark.asyncio
    async def test_a_row_without_a_referrer_never_loads_the_user(self, fake_storage_provider) -> None:
        sp = fake_storage_provider
        # No user rows at all: a row with no referrer (today's behaviour) must not touch them.
        assert await referrer_identity(_row(MINE_REF), sp, site="the row") is None

    @pytest.mark.asyncio
    async def test_a_referrer_on_a_row_without_references_loads_nothing(self, fake_storage_provider) -> None:
        sp = fake_storage_provider
        row = _row("literal", referrer="u1")
        assert await referrer_identity(row, sp, site="the row") is None


# ===========================================================================
# The build sites: a reference resolves as the referrer
# ===========================================================================


def _llm_row_with_model(api_key: str, referrer: str | None = None) -> LLMProvider:
    from primer.model_profile import ResolvedModel

    row = LLMProvider(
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
    if referrer is not None:
        row.secret_referrer = referrer
    return row


def _toolset_row(header: str, referrer: str | None = None) -> Toolset:
    row = Toolset(
        id="ts1",
        provider=ToolsetProviderType.MCP,
        config=McpConfig(
            transport=TransportType.HTTP,
            config=HttpConfig(url="https://mcp.example/mcp", headers={"Authorization": SecretStr(header)}),
        ),
    )
    if referrer is not None:
        row.secret_referrer = referrer
    return row


def _ws_provider_row(token: str, referrer: str | None = None) -> WorkspaceProvider:
    row = WorkspaceProvider.model_validate(
        {
            "id": "wp1",
            "provider": "kubernetes",
            "config": {
                "kind": "kubernetes",
                "connection": {
                    "kind": "service_account_token",
                    "apiserver_url": "https://127.0.0.1:6443",
                    "ca_data": "FAKE-CA-PEM",
                    "token": token,
                    "namespace": "ns",
                },
                "namespace": "ns",
                "reachability": {"kind": "in_cluster"},
            },
            "access": Access(owners=["u1"]),
        }
    )
    if referrer is not None:
        row.secret_referrer = referrer
    return row


class TestTheBuildSites:
    @pytest.mark.asyncio
    async def test_a_toolset_resolves_its_reference_as_its_referrer(self, fake_storage_provider) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        await _seed_secret(sp, "MINE_KEY", "u1")
        sp.get_storage(Toolset)._data["ts1"] = _toolset_row(MINE_REF, referrer="u1")
        captured: list[Toolset] = []

        provider = await ProviderRegistry(
            sp, toolset_factory=lambda r: (captured.append(r), r)[1],
            secret_provider=StoreSecretProvider(sp, BOX),
        ).get_toolset("ts1")

        # A private secret resolves ONLY for its reader: the build succeeding as the referrer is the proof.
        assert provider is not None
        assert captured[0].config.config.headers["Authorization"].get_secret_value() == VALUE
        assert (await sp.get_storage(Toolset).get("ts1")).config.config.headers[
            "Authorization"
        ].get_secret_value() == MINE_REF

    @pytest.mark.asyncio
    async def test_a_python_toolset_keeps_its_reference_for_each_call(self, fake_storage_provider) -> None:
        """Its code runs for whoever calls it, who must not get what its writer may read."""
        sp = fake_storage_provider
        await _seed_users(sp)
        await _seed_secret(sp, "MINE_KEY", "u1")
        config = PythonConfig(source="", source_version=1, env={"KEY": SecretStr(MINE_REF)})
        sp.get_storage(Toolset)._data["ts1"] = Toolset(
            id="ts1", provider=ToolsetProviderType.PYTHON, config=config, secret_referrer="u1",
        )
        built = await ProviderRegistry(
            sp, toolset_factory=lambda row: row, secret_provider=StoreSecretProvider(sp, BOX),
        ).get_toolset("ts1")

        assert built.config.env["KEY"].get_secret_value() == MINE_REF

    @pytest.mark.asyncio
    async def test_a_provider_resolves_its_reference_as_its_referrer(self, fake_storage_provider) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        await _seed_secret(sp, "MINE_KEY", "u1")
        sp.get_storage(LLMProvider)._data["p1"] = _llm_row_with_model(MINE_REF, referrer="u1")

        llm = await ProviderRegistry(sp, secret_provider=StoreSecretProvider(sp, BOX)).get_llm("p1")

        assert llm._provider.config.api_key.get_secret_value() == VALUE

    @pytest.mark.asyncio
    async def test_after_the_referrer_loses_access_the_next_build_fails_closed_naming_the_secret(
        self, fake_storage_provider
    ) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        secret = await _seed_secret(sp, "MINE_KEY", "u1")
        secret_id = secret.id
        sp.get_storage(Toolset)._data["ts1"] = _toolset_row(MINE_REF, referrer="u1")
        registry = ProviderRegistry(sp, secret_provider=StoreSecretProvider(sp, BOX))
        await registry.get_toolset("ts1")  # the first build sends the value

        # Unshared after the fact: the cached build is evicted, the next build re-checks as the referrer - and fails.
        secret = await sp.get_storage(Secret).get(secret_id)
        await sp.get_storage(Secret).update(secret.model_copy(update={"access": Access()}))
        await registry.invalidate_toolset("ts1")

        with pytest.raises(ConfigError, match="MINE_KEY"):
            await registry.get_toolset("ts1")

    @pytest.mark.asyncio
    async def test_a_disabled_referrer_fails_the_build_closed_naming_the_secret_and_the_reason(
        self, fake_storage_provider
    ) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        await _seed_secret(sp, "MINE_KEY", "u1")
        sp.get_storage(Toolset)._data["ts1"] = _toolset_row(MINE_REF, referrer="u1")
        registry = ProviderRegistry(sp, secret_provider=StoreSecretProvider(sp, BOX))
        await registry.get_toolset("ts1")

        user = await sp.get_storage(User).get("u1")
        await sp.get_storage(User).update(user.model_copy(update={"disabled": True}))
        await registry.invalidate_toolset("ts1")

        with pytest.raises(ConfigError) as exc:
            await registry.get_toolset("ts1")
        assert "MINE_KEY" in str(exc.value)
        assert "disabled" in str(exc.value)

    @pytest.mark.asyncio
    async def test_a_pre_change_row_with_a_private_secret_fails_closed_as_nobody(
        self, fake_storage_provider
    ) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        await _seed_secret(sp, "MINE_KEY", "u1")
        sp.get_storage(LLMProvider)._data["p1"] = _llm_row_with_model(MINE_REF)  # no referrer: today's row

        with pytest.raises(ConfigError, match="MINE_KEY"):
            await ProviderRegistry(sp, secret_provider=StoreSecretProvider(sp, BOX)).get_llm("p1")

    @pytest.mark.asyncio
    async def test_a_pre_change_row_with_a_public_secret_still_resolves(self, fake_storage_provider) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        await _seed_secret(sp, "PUBLIC_KEY", None, public=True)
        sp.get_storage(LLMProvider)._data["p1"] = _llm_row_with_model("${secret:PUBLIC_KEY}")

        llm = await ProviderRegistry(sp, secret_provider=StoreSecretProvider(sp, BOX)).get_llm("p1")

        assert llm._provider.config.api_key.get_secret_value() == VALUE

    @pytest.mark.asyncio
    async def test_review_focus_4_a_pre_change_row_with_a_literal_key_is_unchanged(
        self, fake_storage_provider
    ) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        sp.get_storage(LLMProvider)._data["p1"] = _llm_row_with_model("sk-literal")
        secret = _FakeSecretProvider({})

        llm = await ProviderRegistry(sp, llm_factory=None, secret_provider=secret).get_llm("p1")

        # No placeholder, no referrer: the literal builds as before and never touches a secret.
        assert llm._provider.config.api_key.get_secret_value() == "sk-literal"
        assert secret.calls == []
        assert (await sp.get_storage(LLMProvider).get("p1")).secret_referrer is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", KINDS)
    async def test_a_search_or_speech_row_resolves_as_its_referrer(self, fake_storage_provider, kind: str) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        await _seed_secret(sp, "MINE_KEY", "u1")
        sp.get_storage(MODELS[kind])._data["row-1"] = credential_row(kind, MINE_REF, referrer="u1")
        captured: list = []

        await build(kind, sp, secret_provider=StoreSecretProvider(sp, BOX), factory=lambda row: (captured.append(row), Built())[1])

        assert [credential_of(row) for row in captured] == [VALUE]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("referrer", ["off", "gone"])
    async def test_a_disabled_or_deleted_referrer_fails_a_search_or_speech_build(
        self, fake_storage_provider, kind: str, referrer: str,
    ) -> None:
        sp = fake_storage_provider
        await sp.get_storage(User).create(
            User(id="off", username="off", password_hash=None, created_at=datetime.now(UTC), role="admin", disabled=True)
        )
        await _seed_secret(sp, "MINE_KEY", "u1", public=True)
        sp.get_storage(MODELS[kind])._data["row-1"] = credential_row(kind, MINE_REF, referrer=referrer)

        with pytest.raises(ConfigError, match="MINE_KEY"):
            await build(kind, sp, secret_provider=StoreSecretProvider(sp, BOX), factory=lambda row: Built())

    @pytest.mark.asyncio
    async def test_a_workspace_provider_builds_as_its_referrer(self, fake_storage_provider) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        await _seed_secret(sp, "MINE_KEY", "u1")
        sp.get_storage(WorkspaceProvider)._data["wp1"] = _ws_provider_row(MINE_REF, referrer="u1")
        captured: list[WorkspaceProvider] = []

        class _StubBackend:
            def __init__(self, row) -> None:
                self._row = row

            async def initialize(self) -> None:
                return None

            async def aclose(self) -> None:
                return None

        await WorkspaceRegistry(
            sp, factory=lambda row: (captured.append(row), _StubBackend(row))[1],
            secret_provider=StoreSecretProvider(sp, BOX),
        ).get_backend("wp1")

        # The NEW seam: the provider build resolves as the referrer, not as nobody.
        assert captured[0].config.connection.token.get_secret_value() == VALUE

    @pytest.mark.asyncio
    async def test_a_workspace_provider_without_a_referrer_fails_closed_on_a_private_secret(
        self, fake_storage_provider
    ) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        await _seed_secret(sp, "MINE_KEY", "u1")
        sp.get_storage(WorkspaceProvider)._data["wp1"] = _ws_provider_row(MINE_REF)
        registry = WorkspaceRegistry(sp, factory=lambda row: object(), secret_provider=StoreSecretProvider(sp, BOX))

        with pytest.raises(ConfigError, match="MINE_KEY"):
            await registry.get_backend("wp1")

    @pytest.mark.asyncio
    async def test_a_workspace_row_created_with_override_references_records_the_creator(
        self, fake_storage_provider
    ) -> None:
        sp = fake_storage_provider
        template = WorkspaceTemplate.model_validate(
            {"id": "tpl1", "description": "t", "provider_id": "wp1",
             "backend": {"kind": "local"}, "env": {"BASE": "1"}, "access": Access(owners=["u1"])}
        )
        overrides = WorkspaceTemplateOverrides(env={"API_KEY": SecretStr(MINE_REF)})
        row = new_workspace_row(
            workspace_id="ws1", template=template, overrides=overrides,
            live=SimpleNamespace(runtime_meta=_runtime_meta()),
            person=Person(user_id="u1", role="user"),
        )
        assert row.secret_referrer == "u1"

    @pytest.mark.asyncio
    async def test_a_workspace_row_created_without_references_records_nobody(
        self, fake_storage_provider
    ) -> None:
        sp = fake_storage_provider
        template = WorkspaceTemplate.model_validate(
            {"id": "tpl1", "description": "t", "provider_id": "wp1",
             "backend": {"kind": "local"}, "env": {"BASE": "1"}, "access": Access(owners=["u1"])}
        )
        row = new_workspace_row(
            workspace_id="ws1", template=template, overrides=None,
            live=SimpleNamespace(runtime_meta=_runtime_meta()),
            person=Person(user_id="u1", role="user"),
        )
        assert row.secret_referrer is None


# ===========================================================================
# The re-attach resolves the two env halves as their own referrers
# ===========================================================================


TPL_KEY_REF = "${secret:TPL_KEY}"


def _re_attach_row(sp) -> None:
    """The seed of the re-attach tests: the template's references belong to u2 (the template's
    recorded referrer), the overrides' to u1 (the person new_workspace_row records on the row),
    and neither user may read the other's secret - so a single identity cannot resolve both halves."""
    template = WorkspaceTemplate.model_validate(
        {"id": "tpl1", "description": "t", "provider_id": "wp1",
         "backend": {"kind": "local"}, "env": {"TPL_VAR": TPL_KEY_REF},
         "access": Access(owners=["u2"]), "secret_referrer": "u2"}
    )
    overrides = WorkspaceTemplateOverrides(env={"OVR_VAR": SecretStr(MINE_REF)})
    row = new_workspace_row(
        workspace_id="ws1", template=template, overrides=overrides,
        live=SimpleNamespace(runtime_meta=_runtime_meta()),
        person=Person(user_id="u1", role="user"),
        access=Access(owners=["u2"]),
    )
    sp.get_storage(Workspace)._data["ws1"] = row


def _re_attach_registry(sp, captured: list) -> WorkspaceRegistry:
    class _StubBackend:
        def __init__(self, _provider) -> None:
            pass

        async def check_reachable(self):
            return

        async def initialize(self) -> None:
            return None

        async def aclose(self) -> None:
            return None

        async def get(self, workspace_id, *, template=None):
            captured.append(template)
            return object()

    return WorkspaceRegistry(sp, factory=lambda row: _StubBackend(row), secret_provider=StoreSecretProvider(sp, BOX))


class TestTheReAttachResolvesEachHalfAsItsOwnReferrer:
    @pytest.mark.asyncio
    async def test_the_re_attach_resolves_the_overrides_as_the_workspaces_referrer(
        self, fake_storage_provider
    ) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        await _seed_secret(sp, "MINE_KEY", "u1")
        await _seed_secret(sp, "TPL_KEY", "u2")
        sp.get_storage(WorkspaceProvider)._data["wp1"] = WorkspaceProvider.model_validate(
            {"id": "wp1", "provider": "local", "config": {"kind": "local"}, "access": Access(public=True)}
        )
        _re_attach_row(sp)
        captured: list = []

        await _re_attach_registry(sp, captured).get_workspace("ws1")

        # The template half resolved as the template's referrer (u2) and the overrides half as the
        # row's referrer (u1): one identity (the merged copy used to resolve as) cannot read both.
        env = captured[0].env
        assert env["TPL_VAR"].get_secret_value() == VALUE
        assert env["OVR_VAR"].get_secret_value() == VALUE

    @pytest.mark.asyncio
    async def test_a_disabled_workspace_referrer_fails_the_re_attach_closed_naming_the_secret(
        self, fake_storage_provider
    ) -> None:
        sp = fake_storage_provider
        await _seed_users(sp, disabled={"u1": True})
        await _seed_secret(sp, "MINE_KEY", "u1")
        await _seed_secret(sp, "TPL_KEY", "u2")
        sp.get_storage(WorkspaceProvider)._data["wp1"] = WorkspaceProvider.model_validate(
            {"id": "wp1", "provider": "local", "config": {"kind": "local"}, "access": Access(public=True)}
        )
        _re_attach_row(sp)
        captured: list = []

        with pytest.raises(ConfigError) as exc:
            await _re_attach_registry(sp, captured).get_workspace("ws1")
        assert "MINE_KEY" in str(exc.value)
        assert "disabled" in str(exc.value)
        assert not captured, "nothing reached the backend"

    @pytest.mark.asyncio
    async def test_a_deleted_workspace_referrer_fails_the_re_attach_closed_naming_the_secret(
        self, fake_storage_provider
    ) -> None:
        sp = fake_storage_provider
        await _seed_users(sp)
        await sp.get_storage(User).delete("u1")
        await _seed_secret(sp, "MINE_KEY", "u1")
        await _seed_secret(sp, "TPL_KEY", "u2")
        sp.get_storage(WorkspaceProvider)._data["wp1"] = WorkspaceProvider.model_validate(
            {"id": "wp1", "provider": "local", "config": {"kind": "local"}, "access": Access(public=True)}
        )
        _re_attach_row(sp)
        captured: list = []

        with pytest.raises(ConfigError) as exc:
            await _re_attach_registry(sp, captured).get_workspace("ws1")
        assert "MINE_KEY" in str(exc.value)
        # The reason is the deleted row, not a read refusal: the pre-fix re-attach resolved the merged
        # copy as the template's referrer and failed on the read, so it never names the deletion.
        assert "no longer exists" in str(exc.value)
        assert not captured, "nothing reached the backend"


# ===========================================================================
# The write surfaces stamp the field (REST and system tools)
# ===========================================================================


@pytest.fixture
async def client(tmp_path: Path) -> httpx.AsyncClient:
    from primer.model.workspace import WorkspaceProvider as WP

    provider = SqliteStorageProvider(config=_sqlite_config(tmp_path))
    await provider.initialize()
    try:
        users = provider.get_storage(User)
        for uid, name, role in [("a1", "admin", "admin"), ("u1", "alice", "user"), ("u2", "bob", "user")]:
            await users.create(
                User(id=uid, username=name, password_hash=None, created_at=datetime.now(UTC), role=role, disabled=False)
            )
        secrets = provider.get_storage(Secret)
        for name, owner in [("OTHER_KEY", "u2"), ("MINE_KEY", "u1")]:
            await secrets.create(
                Secret(name=name, description="A planted dummy secret",
                       value=SecretStr(BOX.encrypt(VALUE)), access=Access(owners=[owner]))
            )
        await provider.get_storage(WP).create(
            WP.model_validate({"id": "wp1", "provider": "local", "config": {"kind": "local"},
                               "access": Access(public=True)})
        )

        app = FastAPI()
        register_error_handlers(app)
        app.state.storage_provider = provider
        app.state.provider_registry = ProviderRegistry(provider)
        app.state.secret_box = BOX
        app.state.secret_provider = StoreSecretProvider(provider, BOX)
        app.state.scheduler = object()
        app.state.event_bus = object()
        app.state.workspace_registry = object()

        @app.middleware("http")
        async def _actor(request: Request, call_next):
            raw = request.headers.get("X-Test-User")
            if raw:
                uid, role = raw.split(":")
                request.state.user = await provider.get_storage(User).get(uid)
                request.state.actor = Principal(type="user", id=uid, display=uid, role=role, source="local", user_id=uid)
            else:
                request.state.user = None
                request.state.actor = None
            return await call_next(request)

        for router in (toolset_router, template_router):
            app.include_router(router, prefix="/v1")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            c.provider = provider
            yield c
    finally:
        await provider.aclose()


def _sqlite_config(tmp_path: Path):
    from primer.model.provider import SqliteConfig

    return SqliteConfig(path=tmp_path / "sref-resolve.sqlite")


def _toolset_body(id: str = "ts1", header: str = MINE_REF) -> dict:
    return {"id": id, "provider": "mcp",
            "config": {"transport": "http",
                       "config": {"url": "http://mcp.example.com/mcp",
                                  "headers": {"Authorization": header}}}}


class TestTheRestSurfacesStampTheReferrer:
    @pytest.mark.asyncio
    async def test_a_toolset_saved_with_a_reference_records_the_writer(self, client) -> None:
        resp = await client.post("/v1/toolsets?allow_unreachable=true", headers=_as("u1"), json=_toolset_body())
        assert resp.status_code == 201, resp.text
        row = await client.provider.get_storage(Toolset).get("ts1")
        assert row.secret_referrer == "u1"

    @pytest.mark.asyncio
    async def test_a_client_sent_referrer_never_survives_a_write(self, client) -> None:
        body = _toolset_body()
        body["secret_referrer"] = "u2"  # the field is server-set; a client value is overwritten.
        resp = await client.post("/v1/toolsets?allow_unreachable=true", headers=_as("u1"), json=body)
        assert resp.status_code == 201, resp.text
        row = await client.provider.get_storage(Toolset).get("ts1")
        assert row.secret_referrer == "u1"

    @pytest.mark.asyncio
    async def test_an_update_that_keeps_the_reference_keeps_the_recorded_person(self, client) -> None:
        await client.post("/v1/toolsets?allow_unreachable=true", headers=_as("u1"), json=_toolset_body())
        row = await client.provider.get_storage(Toolset).get("ts1")
        # The description changes, the reference goes back exactly as served.
        sent = row.model_dump(mode="json")
        sent["config"]["config"]["headers"]["Authorization"] = MINE_REF
        sent["secret_referrer"] = "u1"
        resp = await client.put("/v1/toolsets/ts1", headers=_as("u1"), json=sent)
        assert resp.status_code == 200, resp.text
        assert (await client.provider.get_storage(Toolset).get("ts1")).secret_referrer == "u1"

    @pytest.mark.asyncio
    async def test_an_update_that_changes_the_reference_records_the_new_writer(self, client) -> None:
        await client.post("/v1/toolsets?allow_unreachable=true", headers=_as("u1"), json=_toolset_body())
        body = _toolset_body(header=BOB_REF)
        body["secret_referrer"] = "u1"  # the writer is the admin; the client hint must not win.
        resp = await client.put("/v1/toolsets/ts1", headers=_as("a1", "admin"), json=body)
        assert resp.status_code == 200, resp.text
        assert (await client.provider.get_storage(Toolset).get("ts1")).secret_referrer == "a1"

    @pytest.mark.asyncio
    async def test_a_template_saved_with_a_reference_records_the_writer(self, client) -> None:
        resp = await client.post(
            "/v1/workspace_templates", headers=_as("u1"),
            json={"id": "tpl2", "description": "t", "provider_id": "wp1", "backend": {"kind": "local"},
                  "env": {"API_KEY": MINE_REF}},
        )
        assert resp.status_code == 201, resp.text
        row = await client.provider.get_storage(WorkspaceTemplate).get("tpl2")
        assert row.secret_referrer == "u1"


def _ctx_as(uid: str, role: str) -> ToolContext:
    return ToolContext(
        tool_call_id="tc", session_id="s", workspace_id="w",
        initiated_by=PrincipalRef(type="user", id=uid, display=uid, role=role, source="local"),
    )


def _system_toolset(sp) -> object:
    """The system toolset on the fake storage, with a real secret provider."""
    registry = ProviderRegistry(
        sp, llm_factory=lambda p: object(), embedder_factory=lambda p: object(),
        cross_encoder_factory=lambda p: object(), toolset_factory=lambda p: object(),
    )
    return build_system_toolset(storage_provider=sp, provider_registry=registry, secret_provider=StoreSecretProvider(sp, BOX))


class TestTheSystemToolsStampTheReferrer:
    @pytest.mark.asyncio
    async def test_the_create_tool_records_the_writer_as_referrer(self) -> None:
        from tests.conftest import _FakeStorageProvider

        sp = _FakeStorageProvider()
        await _seed_secret(sp, "MINE_KEY", "user-1")
        toolset = _system_toolset(sp)

        result = await toolset.call(
            tool_name="create_toolset", arguments={"entity": _toolset_body()},
            principal=None, ctx=_ctx_as("user-1", "user"),
        )
        assert not result.is_error, result.output
        row = await sp.get_storage(Toolset).get("ts1")
        assert row.secret_referrer == "user-1"

    @pytest.mark.asyncio
    async def test_an_update_that_changes_the_reference_records_the_new_writer(self) -> None:
        from tests.conftest import _FakeStorageProvider

        sp = _FakeStorageProvider()
        await _seed_secret(sp, "MINE_KEY", "user-1")
        await _seed_secret(sp, "OTHER_KEY", "user-2")
        toolset = _system_toolset(sp)

        created = await toolset.call(
            tool_name="create_toolset", arguments={"entity": _toolset_body()},
            principal=None, ctx=_ctx_as("user-1", "user"),
        )
        assert not created.is_error, created.output

        swapped = await toolset.call(
            tool_name="update_toolset",
            arguments={"id": "ts1", "entity": _toolset_body(header=BOB_REF)},
            principal=None, ctx=_ctx_as("user-3", "admin"),
        )
        assert not swapped.is_error, swapped.output
        row = await sp.get_storage(Toolset).get("ts1")
        assert row.secret_referrer == "user-3"

    @pytest.mark.asyncio
    async def test_an_update_that_keeps_the_reference_keeps_the_recorded_person(self) -> None:
        from tests.conftest import _FakeStorageProvider

        sp = _FakeStorageProvider()
        await _seed_secret(sp, "MINE_KEY", "user-1")
        toolset = _system_toolset(sp)

        await toolset.call(
            tool_name="create_toolset", arguments={"entity": _toolset_body()},
            principal=None, ctx=_ctx_as("user-1", "user"),
        )
        row = await sp.get_storage(Toolset).get("ts1")
        body = row.model_dump(mode="json")
        body["config"]["config"]["headers"]["Authorization"] = MINE_REF
        body["secret_referrer"] = "user-1"

        kept = await toolset.call(
            tool_name="update_toolset", arguments={"id": "ts1", "entity": body},
            principal=None, ctx=_ctx_as("user-2", "user"),
        )
        # The row is owned by user-1: user-2 cannot write it at all - the door answers before any stamp.
        assert kept.is_error
        assert (await sp.get_storage(Toolset).get("ts1")).secret_referrer == "user-1"
