"""``exec_isolation`` of a workspace that lives on a remote machine.

A workspace of a remote provider is built by the machine, so the level its commands achieve is the level the
MACHINE's runner reported (``RunnerReport.sandbox``), never the level this server achieves: before this change the
helper asked this host's boot policy, so a Linux server named ``bwrap`` for a macOS machine and a macOS server
named ``sandbox-exec`` for a Linux one. Unknown or absent (a machine that never reported, a report with no
sandbox field, a machine row that is gone) is ``null``; a privileged local template is ``privileged`` whatever
the machine reports; a container or Kubernetes template on a machine stays ``null`` (the container is the
boundary). The list route reads the machine rows in ONE query for the whole page (never one per row).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from primer.model.access import Access
from primer.model.runner import RunnerMachine, RunnerReport
from primer.model.storage import CursorPageResponse, OffsetPageResponse
from primer.model.workspace import (
    ContainerTemplateConfig,
    KubernetesTemplateConfig,
    LocalTemplateConfig,
    RemoteWorkspaceConfig,
    Workspace as WorkspaceRow,
    WorkspaceProvider,
    WorkspaceProviderType,
    WorkspaceTemplate,
)
from primer.workspace.local.confine import ConfinePolicy, ExecIsolation

import primer.api.routers.workspaces as rw

_REMOTE_URL = "remote://remote-1/ws-x"


def _template(backend: Any) -> WorkspaceTemplate:
    return WorkspaceTemplate(
        id="tpl-remote", provider_id="remote-1", description="on the machine", backend=backend,
    )


def _row(
    template: WorkspaceTemplate | None,
    workspace_id: str = "ws-remote-1",
    *,
    provider_id: str = "remote-1",
    url: str = _REMOTE_URL,
) -> WorkspaceRow:
    return WorkspaceRow(
        id=workspace_id,
        template_id=template.id if template is not None else "tpl-none",
        provider_id=provider_id,
        template_snapshot=template,
        created_at=datetime.now(UTC),
        phase="running",
        runtime_meta={"url": url, "token": ""},
        access=Access(public=True),
    )


def _host_policy(level: ExecIsolation) -> ConfinePolicy:
    return ConfinePolicy(
        user_home=Path("/h"), primer_home=Path("/h/.primer"), config_path=None, db_file=None,
        loopback_ports=(), toolchain_dirs=(), toolchain_roots=(), level=level,
    )


class _FakeSessions:
    async def count_by(self, field: str, ids: list[str]) -> dict[str, int]:
        return {}


class _MachineStore:
    """A ``Storage[RunnerMachine]`` stand-in that counts its queries: the list route must ask it ONCE per page."""

    def __init__(self, rows: dict[str, RunnerMachine]) -> None:
        self._rows = rows
        self.find_calls = 0
        self.get_calls = 0

    async def get(self, id: str) -> RunnerMachine | None:
        self.get_calls += 1
        return self._rows.get(id)

    async def find(self, predicate, page, *, order_by=None):
        self.find_calls += 1
        return CursorPageResponse(next_cursor=None, items=list(self._rows.values()))


class _FakeSP:
    def __init__(self, machines: _MachineStore) -> None:
        self._machines = machines

    def get_storage(self, cls):
        if cls is RunnerMachine:
            return self._machines
        return _FakeSessions()


def _request(monkeypatch: pytest.MonkeyPatch, machines: _MachineStore) -> Any:
    """A fake Request wired so ``_enrich_with_session_counts`` reads ``machines`` and nothing else."""
    sp = _FakeSP(machines)
    monkeypatch.setattr(rw, "get_storage_provider", lambda request: sp)
    monkeypatch.setattr(rw, "person_from_request", lambda request: None)

    async def _no_default(sp, person):
        return None

    monkeypatch.setattr(rw, "resolve_default_workspace_id", _no_default)
    return type("FakeRequest", (), {})()


def _machine(provider_id: str = "remote-1", *, sandbox: str | None = "bwrap") -> RunnerMachine:
    report = RunnerReport(runner_version="0.1.0", os="darwin", arch="arm64")
    if sandbox is not None:
        report = report.model_copy(update={"sandbox": sandbox})
    return RunnerMachine(
        id=provider_id, connection_id="conn-1", last_seen_at=datetime.now(UTC), report=report,
    )


@pytest.fixture
def host_bwrap(monkeypatch):
    """A boot policy of ``bwrap`` installed: the WRONG level for a macOS machine. A remote row must never
    answer from it; a local row must."""
    import primer.workspace.local.confine as confine

    monkeypatch.setattr(confine, "_POLICY", _host_policy(ExecIsolation.BWRAP))


# ---------------------------------------------------------------------------
# The detail row: the machine's reported level, never this host's
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["sandbox-exec", "bwrap", "unavailable"])
def test_a_remote_row_reports_the_machines_sandbox_level(level: str, host_bwrap) -> None:
    """The machine said what sandbox it runs commands under; the row says the same, and never this host's."""
    machine = _machine(sandbox=level)
    row = _row(_template(LocalTemplateConfig()))
    assert rw._workspace_exec_isolation(row, machine) == ExecIsolation(level)


def test_a_remote_row_of_a_machine_that_never_reported_is_null(host_bwrap) -> None:
    """No machine row at all (it never joined, or it is gone): null, not this host's level."""
    assert rw._workspace_exec_isolation(_row(_template(LocalTemplateConfig())), None) is None


def test_a_remote_row_of_a_report_without_a_sandbox_is_null(host_bwrap) -> None:
    machine = _machine(sandbox=None)
    assert rw._workspace_exec_isolation(_row(_template(LocalTemplateConfig())), machine) is None


def test_an_unknown_reported_level_is_null(host_bwrap) -> None:
    """A machine that reports a level primer does not know answers null, never a guess from this host."""
    machine = _machine(sandbox="firejail")
    assert rw._workspace_exec_isolation(_row(_template(LocalTemplateConfig())), machine) is None


def test_a_privileged_local_template_on_a_machine_is_privileged_whatever_the_machine_reports(host_bwrap) -> None:
    machine = _machine(sandbox="bwrap")
    row = _row(_template(LocalTemplateConfig(privileged=True)))
    assert rw._workspace_exec_isolation(row, machine) == ExecIsolation.PRIVILEGED


def test_a_container_template_on_a_machine_stays_null(host_bwrap) -> None:
    machine = _machine(sandbox="bwrap")
    row = _row(_template(ContainerTemplateConfig(image="python:3.13")))
    assert rw._workspace_exec_isolation(row, machine) is None


def test_a_kubernetes_template_on_a_machine_stays_null(host_bwrap) -> None:
    machine = _machine(sandbox="bwrap")
    row = _row(_template(KubernetesTemplateConfig(image="python:3.13")))
    assert rw._workspace_exec_isolation(row, machine) is None


def test_a_local_template_on_this_hosts_provider_keeps_the_host_policy(host_bwrap) -> None:
    """The control: a non-remote row still answers from the boot policy, as before."""
    row = _row(
        _template(LocalTemplateConfig()), workspace_id="ws-local-1",
        provider_id="local-1", url="file:///tmp/x",
    )
    assert rw._workspace_exec_isolation(row, None) == ExecIsolation.BWRAP


def test_a_remote_row_with_no_machine_row_is_null_not_the_host_policy(host_bwrap) -> None:
    """The machine row is gone (its key was removed): the workspace is unreachable, and its level is null,
    not the level of the server that can no longer reach it."""
    assert rw._workspace_exec_isolation(_row(_template(LocalTemplateConfig())), None) is None


def test_a_row_with_no_template_snapshot_is_null_not_the_host_policy(host_bwrap) -> None:
    """A snapshot-only row (a create still running, or one a failed create left) has no local snapshot to
    read: the answer is null, and this host's policy is never the guess for a row whose machine it cannot
    know. (A stored row always carries ``runtime_meta``: the model requires it.)"""
    assert rw._workspace_exec_isolation(_row(None), _machine(sandbox="bwrap")) is None


def test_recognition_is_the_url_scheme_not_the_provider_name(host_bwrap) -> None:
    """A row is remote when its runtime URL carries ``remote://``, never because its provider is named remote:
    the remote backend is the sole writer of that scheme, so a row it made always carries it. A row whose URL
    is host-shaped answers from this host's policy even when its provider id looks remote - the scheme is the
    only signal, and a row with no snapshot at all is refused above before any of this."""
    row = _row(
        _template(LocalTemplateConfig()), workspace_id="ws-weird",
        provider_id="remote-1", url="file:///tmp/x",
    )
    assert rw._workspace_exec_isolation(row, None) == ExecIsolation.BWRAP, "the host policy, as a host row"


# ---------------------------------------------------------------------------
# The list route: the machine's level, read in ONE query for the page
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_list_route_reports_the_machines_level_in_one_query(host_bwrap, monkeypatch) -> None:
    """Two remote rows on two machines: one machine read for the whole page, and each row carries its own
    machine's level."""
    machines = _MachineStore({
        "remote-1": _machine("remote-1", sandbox="bwrap"),
        "remote-2": _machine("remote-2", sandbox="sandbox-exec"),
    })
    rows = [
        _row(_template(LocalTemplateConfig()), workspace_id="ws-a"),
        _row(_template(LocalTemplateConfig()), workspace_id="ws-b", provider_id="remote-2",
             url="remote://remote-2/ws-b"),
    ]
    page = OffsetPageResponse(offset=0, length=2, total=2, items=rows)
    out = await rw._enrich_with_session_counts(page, _request(monkeypatch, machines))
    assert [item.exec_isolation for item in out.items] == [ExecIsolation.BWRAP, ExecIsolation.SANDBOX_EXEC]
    assert machines.find_calls == 1, "the machine rows are read in one query for the page, never one per row"


@pytest.mark.asyncio
async def test_the_list_route_of_local_rows_never_reads_the_machine_store(host_bwrap, monkeypatch) -> None:
    """A page with no remote row costs no machine query at all."""
    machines = _MachineStore({})
    row = _row(
        _template(LocalTemplateConfig()), workspace_id="ws-l",
        provider_id="local-1", url="file:///tmp/x",
    )
    page = OffsetPageResponse(offset=0, length=1, total=1, items=[row])
    out = await rw._enrich_with_session_counts(page, _request(monkeypatch, machines))
    assert out.items[0].exec_isolation == ExecIsolation.BWRAP, "the control: the local row still says the host's"
    assert machines.find_calls == 0 and machines.get_calls == 0