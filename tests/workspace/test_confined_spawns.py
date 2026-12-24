"""The three spawn points confine a non-privileged template's commands (plan Task 3).

Spec docs/superpowers/specs/2026-12-09-sandboxed-workspace-exec-design.md
sections 5.2-5.4. Every local spawn point (the ``exec`` tool, the template
init commands, the integrated terminal) reads the admin-only ``privileged``
flag from the STORED template at spawn time and wraps the command in
:func:`primer.workspace.local.confine.confine` unless the template opts
out; a host that cannot sandbox refuses a non-privileged command with the
named fix instead of running it unconfined.

These tests pin the wiring without running the platform sandbox (that is
``test_sandbox_live.py``): a recording fake stands in for ``confine`` where
the real one would spawn a sandbox binary the test host may lack, and a real
UNAVAILABLE policy pins the refusals. The policy is installed through
``monkeypatch`` so the module global never leaks into another test.
"""

from __future__ import annotations

import asyncio

import pytest

import primer.workspace.local.confine as confine_mod
from primer.model.except_ import BadRequestError
from primer.model.workspace import (
    ContainerTemplateConfig,
    LocalTemplateConfig,
    Workspace as WorkspaceRow,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
)
from pydantic import SecretStr
from primer.workspace.local.backend import LocalWorkspaceBackend
from primer.workspace.local.confine import (
    ConfinePolicy,
    ExecIsolation,
    ExecUnavailable,
    confinement_applies,
)
from primer.workspace.local.tools.exec_ import Exec, ExecArgs
from primer.workspace.local.pty_host import LocalPtySession


def _template(
    *,
    privileged: bool = False,
    init_commands: list[str] | None = None,
    backend: LocalTemplateConfig | ContainerTemplateConfig | None = None,
) -> WorkspaceTemplate:
    """A local template; ``backend`` overrides the whole config (a container one, say)."""
    return WorkspaceTemplate(
        description="local dev template",
        provider_id="local-1",
        init_commands=list(init_commands or []),
        backend=backend
        if backend is not None
        else LocalTemplateConfig(privileged=privileged),
    )


@pytest.fixture
def install_policy(monkeypatch, tmp_path):
    """Install a boot-time policy for one test (restored afterwards)."""
    home = tmp_path / "home"
    home.mkdir()

    def _install(level: ExecIsolation = ExecIsolation.SANDBOX_EXEC) -> ConfinePolicy:
        policy = ConfinePolicy(
            user_home=home,
            primer_home=home / ".primer",
            config_path=home / ".primer" / "config.yaml",
            db_file=home / ".primer" / "db" / "data.sqlite",
            loopback_ports=(),
            toolchain_dirs=(),
            toolchain_roots=(),
            level=level,
        )
        monkeypatch.setattr(confine_mod, "_POLICY", policy)
        return policy

    return _install


def _ctx():
    """A context with only the fields ``exec`` reads (as test_exec_check builds it)."""
    from primer.workspace.tool import ToolCallContext

    return ToolCallContext.model_construct(
        workspace_id="ws-1",
        session_id="s-1",
        agent_id="a-1",
        call_id="c-1",
        abort=asyncio.Event(),
        session=None,
    )


def _forbid_confine(monkeypatch, module: str):
    """A ``confine`` stand-in that fails the test if the spawn point calls it."""

    def _forbidden(*args, **kwargs):
        raise AssertionError("a privileged template must not be confined")

    monkeypatch.setattr(f"{module}.confine", _forbidden)


# ---- the exec tool ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_exec_tool_confines_a_non_privileged_template(
    tmp_path, monkeypatch, install_policy
) -> None:
    """The flag is read from the stored template at spawn time: the policy
    installed AFTER the tool was built is the one the spawn confines against."""
    root = tmp_path / "ws"
    root.mkdir()
    tool = Exec(root, template=_template())
    policy = install_policy()
    calls: list[tuple] = []

    def _recorder(command, *, workspace_root, policy, shell, state_path, env):
        assert state_path == ".state"
        calls.append((command, workspace_root, policy, shell))
        return ["/bin/echo", "wrapped"]

    monkeypatch.setattr("primer.workspace.local.tools.exec_.confine", _recorder)
    result = await tool.execute(
        ExecArgs(command="echo hi", description="d"), _ctx()
    )
    assert calls == [("echo hi", root, policy, True)]
    assert result.metadata["exit_code"] == 0
    assert "wrapped" in result.output


@pytest.mark.asyncio
async def test_the_exec_tool_leaves_a_privileged_template_unwrapped(
    tmp_path, monkeypatch, install_policy
) -> None:
    install_policy()
    _forbid_confine(monkeypatch, "primer.workspace.local.tools.exec_")
    root = tmp_path / "ws"
    root.mkdir()
    tool = Exec(root, template=_template(privileged=True))
    result = await tool.execute(
        ExecArgs(command="echo plain", description="d"), _ctx()
    )
    assert "plain" in result.output


@pytest.mark.asyncio
async def test_unavailable_exec_refuses_with_the_named_fix(
    tmp_path, install_policy
) -> None:
    """A host that cannot sandbox never runs the command unconfined
    (spec 5.4): the tool refuses with the message naming the fix."""
    install_policy(ExecIsolation.UNAVAILABLE)
    root = tmp_path / "ws"
    root.mkdir()
    tool = Exec(root, template=_template())
    with pytest.raises(BadRequestError) as ei:
        await tool.execute(ExecArgs(command="echo hi", description="d"), _ctx())
    message = str(ei.value)
    assert "bubblewrap" in message
    assert "privileged" in message


# ---- the template init commands --------------------------------------------------


@pytest.mark.asyncio
async def test_init_commands_are_confined_for_a_non_privileged_template(
    tmp_path, monkeypatch, install_policy
) -> None:
    policy = install_policy()
    calls: list[tuple] = []

    def _recorder(command, *, workspace_root, policy, shell, state_path, env):
        assert state_path == ".state"
        calls.append((command, workspace_root, policy, shell))
        return ["/bin/sh", "-c", f"echo init-ran > {workspace_root}/marker.txt"]

    monkeypatch.setattr("primer.workspace.local.backend.confine", _recorder)
    backend = LocalWorkspaceBackend(tmp_path / "provider_root")
    ws = await backend.create(_template(init_commands=["touch marker.txt"]))
    assert calls == [("touch marker.txt", ws.root, policy, True)]
    # The confined argv really ran: the marker it wrote is on disk.
    assert (ws.root / "marker.txt").read_text() == "init-ran\n"


@pytest.mark.asyncio
async def test_init_commands_are_not_confined_for_a_privileged_template(
    tmp_path, monkeypatch, install_policy
) -> None:
    install_policy()
    _forbid_confine(monkeypatch, "primer.workspace.local.backend")
    backend = LocalWorkspaceBackend(tmp_path / "provider_root")
    ws = await backend.create(
        _template(
            privileged=True,
            init_commands=['echo plain-ran > marker.txt'],
        )
    )
    assert (ws.root / "marker.txt").read_text() == "plain-ran\n"


@pytest.mark.asyncio
async def test_unavailable_create_refuses_a_template_with_init_commands_up_front(
    tmp_path, install_policy
) -> None:
    """Spec 5.4: the init commands would be refused at materialisation
    anyway, so the create fails BEFORE anything is materialised."""
    install_policy(ExecIsolation.UNAVAILABLE)
    backend = LocalWorkspaceBackend(tmp_path / "provider_root")
    with pytest.raises(BadRequestError) as ei:
        await backend.create(_template(init_commands=["echo hi"]))
    message = str(ei.value)
    assert "bubblewrap" in message
    assert "privileged" in message
    # Up front: nothing was materialised, no workspace directory left behind.
    assert list((tmp_path / "provider_root").iterdir()) == []


@pytest.mark.asyncio
async def test_unavailable_create_without_init_commands_succeeds(
    tmp_path, install_policy
) -> None:
    """Spec 5.4: a template without init commands creates normally; its
    exec and terminal are refused later with the same fix."""
    install_policy(ExecIsolation.UNAVAILABLE)
    backend = LocalWorkspaceBackend(tmp_path / "provider_root")
    ws = await backend.create(_template())
    assert ws.root.is_dir()


# ---- the integrated terminal -----------------------------------------------------


@pytest.mark.asyncio
async def test_the_terminal_confines_a_non_privileged_template(
    tmp_path, monkeypatch, install_policy
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    policy = install_policy()
    calls: list[tuple] = []

    def _recorder(cmd, *, workspace_root, policy, shell, state_path, env):
        assert state_path == ".state"
        calls.append((cmd, workspace_root, policy, shell))
        return list(cmd)

    monkeypatch.setattr("primer.workspace.local.pty_host.confine", _recorder)
    session = LocalPtySession(
        root=root, template=_template(), cmd=["/bin/echo", "pty-hi"]
    )
    await session.start()
    out = b""

    async def _drain() -> None:
        nonlocal out
        async for chunk in session.output():
            out += chunk

    try:
        await asyncio.wait_for(_drain(), timeout=10)
    finally:
        await session.close()
    assert calls == [(["/bin/echo", "pty-hi"], root, policy, False)]
    assert b"pty-hi" in out


@pytest.mark.asyncio
async def test_the_terminal_leaves_a_privileged_template_unwrapped(
    tmp_path, monkeypatch, install_policy
) -> None:
    install_policy()
    _forbid_confine(monkeypatch, "primer.workspace.local.pty_host")
    root = tmp_path / "ws"
    root.mkdir()
    session = LocalPtySession(
        root=root, template=_template(privileged=True), cmd=["/bin/echo", "plain"]
    )
    await session.start()
    out = b""

    async def _drain() -> None:
        nonlocal out
        async for chunk in session.output():
            out += chunk

    try:
        await asyncio.wait_for(_drain(), timeout=10)
    finally:
        await session.close()
    assert b"plain" in out


@pytest.mark.asyncio
async def test_unavailable_terminal_refuses_with_the_named_fix(
    tmp_path, install_policy
) -> None:
    install_policy(ExecIsolation.UNAVAILABLE)
    root = tmp_path / "ws"
    root.mkdir()
    session = LocalPtySession(root=root, template=_template(), cmd=["/bin/sh"])
    with pytest.raises(ExecUnavailable) as ei:
        await session.start()
    message = str(ei.value)
    assert "bubblewrap" in message
    assert "privileged" in message


# ---- the flag's reading rules -----------------------------------------------------


def test_a_legacy_template_without_the_field_is_sandboxed(
    install_policy,
) -> None:
    """Review Focus 5: a workspace created before the upgrade reads
    ``privileged`` as false (the model default) and is sandboxed on its
    next command, with no migration."""
    install_policy()
    legacy = WorkspaceTemplate.model_validate(
        {
            "description": "made before the sandbox",
            "provider_id": "local-1",
            "backend": {"kind": "local"},
        }
    )
    assert legacy.backend.privileged is False
    assert confinement_applies(legacy) is True
    # And a privileged template is the only way out.
    assert confinement_applies(_template(privileged=True)) is False


@pytest.mark.asyncio
async def test_without_an_installed_policy_commands_run_as_before(
    tmp_path, monkeypatch
) -> None:
    """The policy is installed once at boot (the API lifespan); a process
    without one keeps the pre-sandbox behaviour rather than breaking every
    command it runs. Existing workspaces and the test corpus ride on this."""
    monkeypatch.setattr(confine_mod, "_POLICY", None)
    root = tmp_path / "ws"
    root.mkdir()
    tool = Exec(root, template=_template())
    result = await tool.execute(
        ExecArgs(command="echo plain", description="d"), _ctx()
    )
    assert "plain" in result.output


# ---- the workspace detail's exec_isolation ----------------------------------------


def test_exec_isolation_reports_the_achieved_level(
    tmp_path, install_policy
) -> None:
    from datetime import datetime, timezone

    from primer.api.routers.workspaces import (
        WorkspaceRowOut,
        _workspace_exec_isolation,
    )

    def _row(snapshot) -> WorkspaceRow:
        return WorkspaceRow(
            id="ws-1",
            template_id="dev",
            provider_id="local-1",
            template_snapshot=snapshot,
            created_at=datetime.now(timezone.utc),
            runtime_meta=WorkspaceRuntimeMeta(
                url="local://ws-1", token=SecretStr("")
            ),
        )

    # A privileged template runs unwrapped whatever the host can do.
    assert (
        _workspace_exec_isolation(_row(_template(privileged=True)))
        is ExecIsolation.PRIVILEGED
    )
    # A non-privileged one reports the level the host achieves.
    policy = install_policy()
    assert _workspace_exec_isolation(_row(_template())) is policy.level
    install_policy(ExecIsolation.UNAVAILABLE)
    assert _workspace_exec_isolation(_row(_template())) is ExecIsolation.UNAVAILABLE
    # The platform sandbox does not apply to a container workspace, nor to a
    # legacy row with no snapshot: None, not a guess.
    assert (
        _workspace_exec_isolation(_row(_template(backend=ContainerTemplateConfig())))
        is None
    )
    assert _workspace_exec_isolation(_row(None)) is None
    # The response model carries the field.
    out = WorkspaceRowOut(
        **dict(_row(_template(privileged=True))),
        exec_isolation=ExecIsolation.PRIVILEGED,
    )
    assert out.exec_isolation is ExecIsolation.PRIVILEGED