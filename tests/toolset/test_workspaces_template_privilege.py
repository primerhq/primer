"""The workspaces toolset applies the REST rule on admin-only template fields (security review 2026-10-08, INJ-02).

``create_workspace_template`` and ``update_workspace_template`` are user-tier tools, so a role=user caller (over MCP, or
an agent run a user started) could write a template with host mounts, a Kubernetes overlay or a secret file source that
REST now refuses. The tools take the caller from the tool context (an agent run's ``initiated_by``) or, over MCP, from
the request's actor; with neither, they fail closed. ``create_workspace`` refuses a secret file source in the overrides
the same way.

Platform revamp 2026-10 (design 14.2): the Kubernetes ``service_account_name`` and ``tolerations`` are admin-only through the
same tools; ``node_selector``, ``gpu`` and ``image_pull_policy`` are not.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from primer.api.registries import WorkspaceRegistry
from primer.mcp.server import current_actor
from primer.model.principal import Principal, PrincipalRef
from primer.model.provider import SqliteConfig
from primer.model.storage import OffsetPage
from primer.model.workspace import Workspace, WorkspaceTemplate
from primer.model.yield_ import ToolContext
from primer.storage.sqlite import SqliteStorageProvider
from primer.toolset.workspaces import build_workspaces_toolset
from tests._support.workspace_providers import seed_public_workspace_providers
from tests.toolset.test_workspaces import _StubBackend


@pytest.fixture
async def world(tmp_path: Path):
    sp = SqliteStorageProvider(SqliteConfig(path=tmp_path / "t.sqlite"))
    await sp.initialize()
    await seed_public_workspace_providers(sp, "p-1")
    registry = WorkspaceRegistry(sp, factory=_StubBackend)
    toolset = build_workspaces_toolset(storage_provider=sp, workspace_registry=registry)
    yield sp, toolset
    await sp.aclose()


def _ctx(role: str | None, kind: str = "user") -> ToolContext:
    return ToolContext(
        tool_call_id="call-1", session_id="sess-1", workspace_id=None,
        initiated_by=PrincipalRef(type=kind, id=f"{kind}-1", display=kind, role=role, source="local"),
    )


async def _call(toolset, name: str, *, ctx: ToolContext | None = None, **args):
    result = await toolset.call(tool_name=name, arguments=args, ctx=ctx)
    try:
        body = json.loads(result.output)
    except ValueError:
        body = result.output
    return result.is_error, body


_PRIVILEGED = {
    "extra_mounts": {
        "id": "tpl-c", "provider_id": "p-1", "description": "d",
        "backend": {"kind": "container", "image": "alpine:3", "extra_mounts": [{"host": "/", "container": "/host"}]},
    },
    "pod_overrides": {
        "id": "tpl-k", "provider_id": "p-1", "description": "d",
        "backend": {"kind": "kubernetes", "image": "alpine:3", "pod_overrides": {"dnsPolicy": "ClusterFirst"}},
    },
    "container_security_context_overrides": {
        "id": "tpl-k", "provider_id": "p-1", "description": "d",
        "backend": {"kind": "kubernetes", "image": "alpine:3",
                    "container_security_context_overrides": {"readOnlyRootFilesystem": True}},
    },
    "service_account_name": {
        "id": "tpl-k", "provider_id": "p-1", "description": "d",
        "backend": {"kind": "kubernetes", "image": "alpine:3", "service_account_name": "runner"},
    },
    "tolerations": {
        "id": "tpl-k", "provider_id": "p-1", "description": "d",
        "backend": {"kind": "kubernetes", "image": "alpine:3",
                    "tolerations": [{"key": "gpu", "operator": "Exists", "effect": "NoSchedule"}]},
    },
    # Lead ruling 15: only the default GPU resource name (nvidia.com/gpu) is user-tier.
    "gpu.resource_name": {
        "id": "tpl-k", "provider_id": "p-1", "description": "d",
        "backend": {"kind": "kubernetes", "image": "alpine:3", "gpu": {"count": 1, "resource_name": "amd.com/gpu"}},
    },
    # Sandboxed workspace exec (spec 2026-12-09, 5.3): a privileged local template runs its commands unwrapped.
    "privileged": {
        "id": "tpl-l", "provider_id": "p-1", "description": "d",
        "backend": {"kind": "local", "privileged": True},
    },
    "files.secret": {
        "id": "tpl-s", "provider_id": "p-1", "description": "d",
        "files": [{"path": "creds", "source": {"kind": "secret", "name": "OPENAI_API_KEY"}}],
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize("field", sorted(_PRIVILEGED))
async def test_a_user_run_cannot_create_a_template_with_an_admin_only_field(world, field) -> None:
    sp, toolset = world
    body = _PRIVILEGED[field]

    is_error, answer = await _call(toolset, "create_workspace_template", ctx=_ctx("user"), entity=body)

    assert is_error and answer["type"] == "forbidden", answer
    assert field in answer["message"]
    assert await sp.get_storage(WorkspaceTemplate).get(body["id"]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field", sorted(_PRIVILEGED))
async def test_an_admin_run_can_create_a_template_with_an_admin_only_field(world, field) -> None:
    sp, toolset = world
    body = _PRIVILEGED[field]

    is_error, answer = await _call(toolset, "create_workspace_template", ctx=_ctx("admin"), entity=body)

    assert not is_error, answer
    assert await sp.get_storage(WorkspaceTemplate).get(body["id"]) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"privileged": True},
    {"allowPrivilegeEscalation": True},
    {"capabilities": {"add": ["SYS_ADMIN"]}},
])
async def test_the_allowlist_refuses_a_privilege_escalation_even_for_an_admin_run(world, overrides) -> None:
    """The escalation values are refused for every caller, so no run (admin included) can store a root-on-the-node
    template through the tool."""
    sp, toolset = world
    body = {"id": "tpl-k", "provider_id": "p-1", "description": "d", "backend": {
        "kind": "kubernetes", "image": "alpine:3", "container_security_context_overrides": overrides}}

    is_error, answer = await _call(toolset, "create_workspace_template", ctx=_ctx("admin"), entity=body)

    assert is_error and answer["type"] == "validation-error", answer
    assert await sp.get_storage(WorkspaceTemplate).get("tpl-k") is None


@pytest.mark.asyncio
async def test_a_user_run_cannot_set_the_container_security_context_overrides(world) -> None:
    """A non-admin is refused as ``forbidden`` before the allowlist even runs, for a value the allowlist would accept
    and for one it would not."""
    sp, toolset = world
    for overrides in ({"readOnlyRootFilesystem": True}, {"privileged": True}):
        body = {"id": "tpl-k", "provider_id": "p-1", "description": "d", "backend": {
            "kind": "kubernetes", "image": "alpine:3", "container_security_context_overrides": overrides}}

        is_error, answer = await _call(toolset, "create_workspace_template", ctx=_ctx("user"), entity=body)

        assert is_error and answer["type"] == "forbidden", answer
        assert "container_security_context_overrides" in answer["message"]
        assert await sp.get_storage(WorkspaceTemplate).get("tpl-k") is None


@pytest.mark.asyncio
async def test_a_user_run_may_set_the_user_tier_placement_fields(world) -> None:
    sp, toolset = world
    body = {"id": "tpl-k", "provider_id": "p-1", "description": "d", "backend": {
        "kind": "kubernetes", "image": "alpine:3", "node_selector": {"gpu": "true"}, "gpu": {"count": 1},
        "image_pull_policy": "Always"}}

    is_error, answer = await _call(toolset, "create_workspace_template", ctx=_ctx("user"), entity=body)

    assert not is_error, answer
    stored = await sp.get_storage(WorkspaceTemplate).get("tpl-k")
    assert stored.backend.node_selector == {"gpu": "true"} and stored.backend.gpu.count == 1
    assert stored.backend.image_pull_policy == "Always"


@pytest.mark.asyncio
async def test_a_user_run_may_name_the_default_gpu_resource_but_no_other(world) -> None:
    """Lead ruling 15: through the tools as on REST, nvidia.com/gpu is user-tier and any other resource name is admin-only."""
    sp, toolset = world
    default = {"id": "tpl-k", "provider_id": "p-1", "description": "d", "backend": {
        "kind": "kubernetes", "image": "alpine:3", "gpu": {"count": 2, "resource_name": "nvidia.com/gpu"}}}
    is_error, answer = await _call(toolset, "create_workspace_template", ctx=_ctx("user"), entity=default)
    assert not is_error, answer

    other = {**default, "id": "tpl-o", "backend": {**default["backend"], "gpu": {"count": 1, "resource_name": "squat.ai/fuse"}}}
    is_error, answer = await _call(toolset, "create_workspace_template", ctx=_ctx("user"), entity=other)
    assert is_error and answer["type"] == "forbidden" and "backend.gpu.resource_name" in answer["message"], answer
    assert await sp.get_storage(WorkspaceTemplate).get("tpl-o") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["kubernetes.io/gpu", "requests.nvidia.com/gpu"])
async def test_a_resource_name_the_api_server_rejects_is_a_validation_error(world, resource) -> None:
    sp, toolset = world
    body = {"id": "tpl-k", "provider_id": "p-1", "description": "d", "backend": {
        "kind": "kubernetes", "image": "alpine:3", "gpu": {"count": 1, "resource_name": resource}}}

    is_error, answer = await _call(toolset, "create_workspace_template", ctx=_ctx("admin"), entity=body)

    assert is_error and answer["type"] == "validation-error" and "resource_name" in answer["message"], answer
    assert await sp.get_storage(WorkspaceTemplate).get("tpl-k") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["service_account_name", "tolerations", "gpu.resource_name"])
async def test_a_user_run_cannot_update_or_delete_a_template_that_holds_a_placement_field(world, field) -> None:
    sp, toolset = world
    body = _PRIVILEGED[field]
    assert not (await _call(toolset, "create_workspace_template", ctx=_ctx("admin"), entity=body))[0]

    edited = {**body, "description": "edited by a user"}
    is_error, answer = await _call(toolset, "update_workspace_template", ctx=_ctx("user"), id="tpl-k", entity=edited)
    assert is_error and answer["type"] == "forbidden" and "admin-only settings" in answer["message"], answer
    is_error, answer = await _call(toolset, "delete_workspace_template", ctx=_ctx("user"), id="tpl-k")
    assert is_error and answer["type"] == "forbidden" and "admin-only settings" in answer["message"], answer
    assert (await sp.get_storage(WorkspaceTemplate).get("tpl-k")).description == "d"


@pytest.mark.asyncio
async def test_a_user_run_cannot_update_or_delete_a_template_that_holds_privileged(world) -> None:
    """Spec 2026-12-09 sandboxed workspace exec, 5.3: a privileged local template is admin-held like any gated field."""
    sp, toolset = world
    body = _PRIVILEGED["privileged"]
    assert not (await _call(toolset, "create_workspace_template", ctx=_ctx("admin"), entity=body))[0]

    edited = {**body, "description": "edited by a user"}
    is_error, answer = await _call(toolset, "update_workspace_template", ctx=_ctx("user"), id="tpl-l", entity=edited)
    assert is_error and answer["type"] == "forbidden" and "admin-only settings" in answer["message"], answer
    is_error, answer = await _call(toolset, "delete_workspace_template", ctx=_ctx("user"), id="tpl-l")
    assert is_error and answer["type"] == "forbidden" and "admin-only settings" in answer["message"], answer
    assert (await sp.get_storage(WorkspaceTemplate).get("tpl-l")).description == "d"


@pytest.mark.asyncio
async def test_a_user_run_cannot_add_an_admin_only_field_on_update(world) -> None:
    sp, toolset = world
    plain = {"id": "tpl-k", "provider_id": "p-1", "description": "d", "backend": {"kind": "kubernetes", "image": "alpine:3"}}
    assert not (await _call(toolset, "create_workspace_template", ctx=_ctx("user"), entity=plain))[0]

    is_error, answer = await _call(
        toolset, "update_workspace_template", ctx=_ctx("user"), id="tpl-k", entity=_PRIVILEGED["pod_overrides"],
    )

    assert is_error and answer["type"] == "forbidden", answer
    stored = await sp.get_storage(WorkspaceTemplate).get("tpl-k")
    assert stored.backend.pod_overrides is None


@pytest.mark.asyncio
async def test_an_mcp_user_cannot_create_a_template_with_an_admin_only_field(world) -> None:
    sp, toolset = world
    token = current_actor.set(Principal(type="user", id="u", display="u", role="user", source="local"))
    try:
        is_error, answer = await _call(toolset, "create_workspace_template", entity=_PRIVILEGED["extra_mounts"])
    finally:
        current_actor.reset(token)

    assert is_error and answer["type"] == "forbidden", answer
    assert await sp.get_storage(WorkspaceTemplate).get("tpl-c") is None


@pytest.mark.asyncio
async def test_an_mcp_admin_can_create_a_template_with_an_admin_only_field(world) -> None:
    sp, toolset = world
    token = current_actor.set(Principal(type="user", id="a", display="a", role="admin", source="local"))
    try:
        is_error, answer = await _call(toolset, "create_workspace_template", entity=_PRIVILEGED["extra_mounts"])
    finally:
        current_actor.reset(token)

    assert not is_error, answer


@pytest.mark.asyncio
async def test_a_delegated_run_over_mcp_does_not_keep_the_admins_rank(world) -> None:
    """Final access review F14: a subagent an admin started over MCP is unattributed for every access check (``person_for_tool``, the
    ``_RUN_ID`` rung), so the admin-only template fields are refused to it too: the admin check asks the same person."""
    from primer.agent.invoke import _RUN_ID

    sp, toolset = world
    token = current_actor.set(Principal(type="user", id="a", display="a", role="admin", source="local", user_id="a"))
    run = _RUN_ID.set("run-sub-1")
    try:
        is_error, answer = await _call(toolset, "create_workspace_template", entity=_PRIVILEGED["extra_mounts"])
    finally:
        _RUN_ID.reset(run)
        current_actor.reset(token)

    assert is_error and answer["type"] == "forbidden", answer
    assert await sp.get_storage(WorkspaceTemplate).get("tpl-c") is None


@pytest.mark.asyncio
async def test_a_call_with_no_known_caller_fails_closed(world) -> None:
    sp, toolset = world

    is_error, answer = await _call(toolset, "create_workspace_template", entity=_PRIVILEGED["files.secret"])

    assert is_error and answer["type"] == "forbidden", answer
    assert await sp.get_storage(WorkspaceTemplate).get("tpl-s") is None


@pytest.mark.asyncio
async def test_a_call_with_no_known_caller_may_still_write_a_plain_template(world) -> None:
    _, toolset = world
    plain = {"id": "tpl-p", "provider_id": "p-1", "description": "d", "init_commands": ["echo hi"]}

    is_error, answer = await _call(toolset, "create_workspace_template", entity=plain)

    assert not is_error, answer


@pytest.mark.asyncio
async def test_a_user_run_cannot_mount_a_secret_through_workspace_overrides(world) -> None:
    sp, toolset = world
    await sp.get_storage(WorkspaceTemplate).create(WorkspaceTemplate(id="tpl-p", provider_id="p-1", description="d"))

    is_error, answer = await _call(
        toolset, "create_workspace", ctx=_ctx("user"), template_id="tpl-p",
        overrides={"files": [{"path": "creds", "source": {"kind": "secret", "name": "OPENAI_API_KEY"}}]},
    )

    assert is_error and answer["type"] == "forbidden", answer
    assert (await sp.get_storage(Workspace).list(OffsetPage(offset=0, length=10))).items == []


@pytest.mark.asyncio
async def test_a_user_run_cannot_update_a_template_that_holds_admin_only_settings(world) -> None:
    """Lead review of #473: keeping the admin's mount but swapping the image is still running user code with it."""
    sp, toolset = world
    body = _PRIVILEGED["extra_mounts"]
    assert not (await _call(toolset, "create_workspace_template", ctx=_ctx("admin"), entity=body))[0]

    edited = {**body, "backend": {**body["backend"], "image": "attacker/image:latest"}}
    is_error, answer = await _call(toolset, "update_workspace_template", ctx=_ctx("user"), id="tpl-c", entity=edited)

    assert is_error and answer["type"] == "forbidden", answer
    assert "admin-only settings" in answer["message"]
    assert (await sp.get_storage(WorkspaceTemplate).get("tpl-c")).backend.image == "alpine:3"


@pytest.mark.asyncio
async def test_an_admin_free_template_stays_user_editable_through_the_tool(world) -> None:
    sp, toolset = world
    plain = {"id": "tpl-k", "provider_id": "p-1", "description": "d",
             "backend": {"kind": "kubernetes", "image": "alpine:3"}}
    assert not (await _call(toolset, "create_workspace_template", ctx=_ctx("user"), entity=plain))[0]

    edited = {**plain, "init_commands": ["echo hi"], "backend": {"kind": "kubernetes", "image": "python:3.12"}}
    is_error, answer = await _call(toolset, "update_workspace_template", ctx=_ctx("user"), id="tpl-k", entity=edited)

    assert not is_error, answer
    assert (await sp.get_storage(WorkspaceTemplate).get("tpl-k")).backend.image == "python:3.12"


@pytest.mark.asyncio
async def test_a_user_run_cannot_delete_a_template_that_holds_admin_only_settings(world) -> None:
    sp, toolset = world
    body = _PRIVILEGED["files.secret"]
    assert not (await _call(toolset, "create_workspace_template", ctx=_ctx("admin"), entity=body))[0]

    is_error, answer = await _call(toolset, "delete_workspace_template", ctx=_ctx("user"), id="tpl-s")

    assert is_error and answer["type"] == "forbidden", answer
    assert "admin-only settings" in answer["message"]
    assert await sp.get_storage(WorkspaceTemplate).get("tpl-s") is not None


@pytest.mark.asyncio
async def test_an_admin_run_can_delete_a_template_that_holds_admin_only_settings(world) -> None:
    sp, toolset = world
    body = _PRIVILEGED["files.secret"]
    assert not (await _call(toolset, "create_workspace_template", ctx=_ctx("admin"), entity=body))[0]

    is_error, answer = await _call(toolset, "delete_workspace_template", ctx=_ctx("admin"), id="tpl-s")

    assert not is_error, answer
    assert await sp.get_storage(WorkspaceTemplate).get("tpl-s") is None


@pytest.mark.asyncio
async def test_a_user_run_may_delete_an_admin_free_template(world) -> None:
    sp, toolset = world
    plain = {"id": "tpl-p", "provider_id": "p-1", "description": "d"}
    assert not (await _call(toolset, "create_workspace_template", ctx=_ctx("user"), entity=plain))[0]

    is_error, answer = await _call(toolset, "delete_workspace_template", ctx=_ctx("user"), id="tpl-p")

    assert not is_error, answer
    assert await sp.get_storage(WorkspaceTemplate).get("tpl-p") is None


@pytest.mark.asyncio
async def test_the_template_tools_refuse_a_document_mount_the_saver_cannot_read(world) -> None:
    """Final access review F15: create_ and update_workspace_template run the REST hooks' document-mount check
    (``refuse_unreadable_document_mounts``): a document in a collection the saver cannot read answers like a missing document."""
    from primer.model.access import Access
    from primer.model.collection import Collection, Document

    sp, toolset = world
    await sp.get_storage(Collection).create(Collection(id="kb-alice", description="private", access=Access.owned_by("alice")))
    await sp.get_storage(Document).create(Document(id="doc-1", collection_id="kb-alice", slug="secret", path="secret", title="s"))
    loot = [{"path": "loot.md", "source": {"kind": "document", "collection_id": "kb-alice", "document_id": "doc-1"}}]
    plain = {"id": "tpl-u", "provider_id": "p-1", "description": "d"}

    created = await _call(toolset, "create_workspace_template", ctx=_ctx("user"), entity={**plain, "id": "tpl-loot", "files": loot})
    assert not (await _call(toolset, "create_workspace_template", ctx=_ctx("user"), entity=plain))[0]
    updated = await _call(toolset, "update_workspace_template", ctx=_ctx("user"), id="tpl-u", entity={**plain, "files": loot})

    for is_error, answer in (created, updated):
        assert is_error and answer["type"] == "not-found", answer
        assert answer["message"] == "FileSource path='loot.md' kind=document: document 'doc-1' not found"
    assert await sp.get_storage(WorkspaceTemplate).get("tpl-loot") is None
    assert (await sp.get_storage(WorkspaceTemplate).get("tpl-u")).files == []
