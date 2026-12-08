"""The shared "rows that reference a secret" scan (spec 5.6; the invalidation caller's twin).

``rows_referencing`` walks every spec section 2 row kind's ``SecretStr`` credential fields and names
the rows that carry a ``${secret:NAME}`` placeholder - whole-value or mixed. With a person it is scoped
to the rows that person may see (the same visibility the row's own list serves); with ``None`` (the
invalidation caller) it scans every row.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import SecretStr

from primer.access.person import Person
from primer.model.access import Access
from primer.model.provider import (
    AnthropicConfig,
    Limits,
    LLMProvider,
    LLMProviderType,
    McpConfig,
    StdioConfig,
    Toolset,
    ToolsetProviderType,
    TransportType,
)
from primer.model.workspace import (
    Workspace,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.secret.usage import rows_referencing


async def _add_llm(sp, row_id: str, api_key: str, access: Access) -> None:
    await sp.get_storage(LLMProvider).create(
        LLMProvider(
            id=row_id,
            provider=LLMProviderType.ANTHROPIC,
            config=AnthropicConfig(api_key=SecretStr(api_key)),
            limits=Limits(max_concurrency=2),
            access=access,
        )
    )


async def _add_toolset(sp, row_id: str, env: dict, access: Access) -> None:
    await sp.get_storage(Toolset).create(
        Toolset(
            id=row_id,
            provider=ToolsetProviderType.MCP,
            config=McpConfig(
                transport=TransportType.STDIO,
                config=StdioConfig(command=["echo"], env={k: SecretStr(v) for k, v in env.items()}),
            ),
            access=access,
        )
    )


async def _add_template(sp, row_id: str, env: dict, access: Access) -> None:
    await sp.get_storage(WorkspaceTemplate).create(
        WorkspaceTemplate(
            id=row_id,
            provider_id="wp-1",
            description="t",
            env={k: SecretStr(v) for k, v in env.items()},
            access=access,
        )
    )


async def _add_workspace(sp, row_id: str, env: dict, access: Access, snapshot_env: dict | None = None) -> None:
    # The runtime token is a live credential on the row on purpose: the scan must
    # not count it (it is a connection coordinate, not a spec section 2 field).
    snapshot = None
    if snapshot_env is not None:
        snapshot = WorkspaceTemplate(
            id="wt-1",
            provider_id="wp-1",
            description="t",
            env={k: SecretStr(v) for k, v in snapshot_env.items()},
        )
    await sp.get_storage(Workspace).create(
        Workspace(
            id=row_id,
            template_id="wt-1",
            provider_id="wp-1",
            template_snapshot=snapshot,
            overrides=WorkspaceTemplateOverrides(env={k: SecretStr(v) for k, v in env.items()}),
            created_at=datetime.now(timezone.utc),
            runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token=SecretStr("${secret:RT_TOKEN}")),
            access=access,
        )
    )


@pytest.mark.asyncio
async def test_a_whole_value_reference_is_named_with_its_field(fake_storage_provider) -> None:
    sp = fake_storage_provider
    await _add_llm(sp, "llm-1", "${secret:OPENAI_KEY}", Access(public=True))
    usages = await rows_referencing("OPENAI_KEY", storage_provider=sp, person=None)
    assert [(u.kind, u.id, u.field) for u in usages] == [("llm_providers", "llm-1", "config.api_key")]


@pytest.mark.asyncio
async def test_a_dict_field_reference_names_the_keyed_path(fake_storage_provider) -> None:
    sp = fake_storage_provider
    await _add_toolset(sp, "ts-1", {"GITHUB_TOKEN": "${secret:GH_TOKEN}"}, Access(public=True))
    usages = await rows_referencing("GH_TOKEN", storage_provider=sp, person=None)
    assert [(u.kind, u.id, u.field) for u in usages] == [
        ("toolsets", "ts-1", "config.config.env.GITHUB_TOKEN")
    ]


@pytest.mark.asyncio
async def test_a_mixed_literal_and_reference_is_counted(fake_storage_provider) -> None:
    sp = fake_storage_provider
    # A field that mixes a literal with a placeholder still names the secret.
    await _add_template(sp, "wt-1", {"K": "pre-${secret:MIXED}-post"}, Access(public=True))
    usages = await rows_referencing("MIXED", storage_provider=sp, person=None)
    assert [(u.kind, u.id, u.field) for u in usages] == [
        ("workspace_templates", "wt-1", "env.K")
    ]


@pytest.mark.asyncio
async def test_a_literal_field_is_not_counted(fake_storage_provider) -> None:
    sp = fake_storage_provider
    await _add_llm(sp, "llm-lit", "sk-real-literal-4242", Access(public=True))
    usages = await rows_referencing("NOT_THERE", storage_provider=sp, person=None)
    assert usages == []


@pytest.mark.asyncio
async def test_none_person_scans_every_row_including_private(fake_storage_provider) -> None:
    sp = fake_storage_provider
    # A private row of another user that the invalidation caller (person=None) must still see.
    await _add_llm(sp, "llm-private", "${secret:ROTATED}", Access(owners=["someone-else"]))
    usages = await rows_referencing("ROTATED", storage_provider=sp, person=None)
    assert [(u.kind, u.id) for u in usages] == [("llm_providers", "llm-private")]


@pytest.mark.asyncio
async def test_an_admin_sees_every_row(fake_storage_provider) -> None:
    sp = fake_storage_provider
    await _add_llm(sp, "llm-a", "${secret:ADMIN_KEY}", Access(owners=["someone-else"]))
    admin = Person(None, "admin")
    usages = await rows_referencing("ADMIN_KEY", storage_provider=sp, person=admin)
    assert [(u.kind, u.id) for u in usages] == [("llm_providers", "llm-a")]


@pytest.mark.asyncio
async def test_a_user_sees_only_the_rows_they_may_see(fake_storage_provider) -> None:
    sp = fake_storage_provider
    await _add_llm(sp, "llm-own", "${secret:USER_KEY}", Access(owners=["u1"]))
    await _add_llm(sp, "llm-shared", "${secret:USER_KEY}", Access(grants={"u1": "read"}))
    await _add_llm(sp, "llm-public", "${secret:USER_KEY}", Access(public=True))
    await _add_llm(sp, "llm-other", "${secret:USER_KEY}", Access(owners=["u2"]))
    user = Person("u1", "user")
    usages = await rows_referencing("USER_KEY", storage_provider=sp, person=user)
    ids = sorted(u.id for u in usages)
    assert ids == ["llm-own", "llm-public", "llm-shared"]


@pytest.mark.asyncio
async def test_a_restricted_person_sees_nothing(fake_storage_provider) -> None:
    sp = fake_storage_provider
    await _add_llm(sp, "llm-p", "${secret:RESTRICTED_KEY}", Access(public=True))
    restricted = Person(None, "restricted")
    usages = await rows_referencing("RESTRICTED_KEY", storage_provider=sp, person=restricted)
    assert usages == []


@pytest.mark.asyncio
async def test_a_workspace_override_env_reference_is_named_with_its_env_key(fake_storage_provider) -> None:
    sp = fake_storage_provider
    await _add_workspace(sp, "ws-1", {"API_KEY": "${secret:WS_KEY}"}, Access(owners=["u1"]))
    usages = await rows_referencing("WS_KEY", storage_provider=sp, person=None)
    assert [(u.kind, u.id, u.field) for u in usages] == [("workspaces", "ws-1", "env.API_KEY")]
    # The runtime token carries a placeholder on purpose: it is not a spec section 2
    # credential field, so it is never counted.
    assert await rows_referencing("RT_TOKEN", storage_provider=sp, person=None) == []


@pytest.mark.asyncio
async def test_a_workspace_override_reference_is_scoped_by_workspace_visibility(fake_storage_provider) -> None:
    sp = fake_storage_provider
    await _add_workspace(sp, "ws-own", {"API_KEY": "${secret:WS_VIS}"}, Access(owners=["u1"]))
    await _add_workspace(sp, "ws-other", {"API_KEY": "${secret:WS_VIS}"}, Access(owners=["u2"]))
    usages = await rows_referencing("WS_VIS", storage_provider=sp, person=Person("u1", "user"))
    assert [(u.kind, u.id) for u in usages] == [("workspaces", "ws-own")]
    usages = await rows_referencing("WS_VIS", storage_provider=sp, person=Person("u2", "user"))
    assert [(u.kind, u.id) for u in usages] == [("workspaces", "ws-other")]
    # The invalidation caller (person=None) sees both.
    usages = await rows_referencing("WS_VIS", storage_provider=sp, person=None)
    assert sorted(u.id for u in usages) == ["ws-other", "ws-own"]


@pytest.mark.asyncio
async def test_a_workspace_template_snapshot_is_not_walked_by_the_workspaces_kind(fake_storage_provider) -> None:
    sp = fake_storage_provider
    # The reference lives only in the embedded template snapshot: the template half is
    # the workspace_templates kind's (the template row), so the workspaces kind must not
    # count the snapshot's copy.
    await _add_workspace(sp, "ws-snap", {}, Access(owners=["u1"]), snapshot_env={"T": "${secret:SNAP_KEY}"})
    assert await rows_referencing("SNAP_KEY", storage_provider=sp, person=None) == []
