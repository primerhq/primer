"""How primer uses a machine (spec 5.4 to 5.6): the remote backend over the machine link.

The primer API, the hub, the runner's control and stream code and the workspace runtime are the real ones; only the
machine's Docker workspaces are a stand-in.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from primer.api.registries.workspace_registry import WorkspaceRegistry
from primer.model.except_ import ConfigError, NotFoundError, WorkspaceUnreachableError
from primer.model.runner import RECONNECT_WAIT_SECONDS, RunnerMachine
from primer.model.workspace import (
    DOCKER_RUNTIME_IMAGE,
    OLD_DOCKER_RUNTIME_IMAGE,
    ContainerTemplateConfig,
    FileMount,
    LocalTemplateConfig,
    MachineKind,
    RemoteWorkspaceConfig,
    WorkspaceProvider,
    WorkspaceProviderType,
    WorkspaceResourceOverrides,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.model.workspace_refusal import MachineOfflineError
from primer.runner.policy import KindUnavailable, PolicyRefusal
from primer.workspace.factory import RemoteDeps, WorkspaceBackendFactory
from primer.workspace.remote import link as link_module
from primer.workspace.remote.backend import RemoteWorkspaceBackend

from tests._support.remote_machine import RUNTIME_TOKEN as TOKEN, MachineStandIn, runtime_server
from tests.api._machines import database, eventually, machine, primer, running

ENV_VALUE = "made-up-env-value"
NOWHERE = "http://127.0.0.1:1"  # a port nothing listens on


@pytest.fixture
async def storage(tmp_path):
    async with database(tmp_path) as provider:
        yield provider


@contextlib.asynccontextmanager
async def _joined(
    storage, tmp_path: Path, *, owner_url: Callable[[str], str] | None = None, kinds: list[MachineKind] | None = None,
    hello_root: Any = ...,
) -> AsyncIterator[Any]:
    """A primer API with one machine connected to it: ``(api, the machine's workspaces, their folder)``.

    ``hello_root`` passes through to ``runtime_server``: the one word the machine's runtime says its workspace
    root is in its hello answer (the default: the real runtime, which says its own folder)."""
    root = tmp_path / "ws"
    root.mkdir(exist_ok=True)
    server_kwargs = {} if hello_root is ... else {"hello_root": hello_root}
    async with runtime_server(root, **server_kwargs) as runtime_url, primer(storage, owner_url=owner_url) as api:
        key = await machine(storage)
        workspaces = MachineStandIn(runtime_url)
        if kinds is not None:
            workspaces.machine_kinds = kinds
        async with running(api, key, tmp_path, workspaces):
            yield api, workspaces, root


async def _report_sandbox(storage, level: str | None) -> None:
    """The machine's row reports its confinement level (what the runner sends as ``report.sandbox``)."""
    row = await storage.get_storage(RunnerMachine).get("remote-1")
    assert row is not None
    report = row.report.model_copy(update={"sandbox": level}) if row.report is not None else None
    await storage.get_storage(RunnerMachine).update(row.model_copy(update={"report": report}))


def _deps(api, *, own_url: str = "http://this-process.invalid", local: str | None = NOWHERE) -> RemoteDeps:
    return RemoteDeps(storage_provider=api.storage, secret=api.hub.secret, owner_url=lambda: own_url, local_url=local)


def _provider() -> WorkspaceProvider:
    return WorkspaceProvider(
        id="remote-1", provider=WorkspaceProviderType.REMOTE, config=RemoteWorkspaceConfig(machine_name="mac-mini")
    )


@contextlib.asynccontextmanager
async def _backend(api, **deps: Any) -> AsyncIterator[RemoteWorkspaceBackend]:
    backend = WorkspaceBackendFactory.create(_provider(), remote=_deps(api, **deps))
    await backend.initialize()
    try:
        yield backend
    finally:
        await backend.aclose()


def _template(root: Path, **changes: Any) -> WorkspaceTemplate:
    fields: dict[str, Any] = {
        "id": "t-1",
        "provider_id": "remote-1",
        "description": "t",
        "backend": ContainerTemplateConfig(workdir=str(root), cpu_cores=1),
        "env": {"SECRET_VALUE": ENV_VALUE},
    }
    return WorkspaceTemplate(**{**fields, **changes})


def _seeded(root: Path) -> WorkspaceTemplate:
    return _template(
        root,
        files=[FileMount(path="seed.txt", source={"kind": "inline", "content": "seed"})],
        init_commands=['printf %s "$SECRET_VALUE" > init.txt'],
    )


async def test_create_sends_a_bare_template_and_does_the_rest_over_the_link(storage, tmp_path) -> None:
    async with _joined(storage, tmp_path) as (api, workspaces, root), _backend(api) as backend:
        template = _seeded(root)
        overrides = WorkspaceTemplateOverrides(
            env={"EXTRA": "made-up-extra"}, resources=WorkspaceResourceOverrides(memory_bytes=1024**3)
        )
        made = await backend.create(template, overrides=overrides, workspace_id="ws-1")

        sent = workspaces.created[0]
        assert (sent.template.files, sent.template.init_commands, sent.template.env) == ([], [], {})
        assert sent.template.backend.image == DOCKER_RUNTIME_IMAGE
        assert sent.env == {"SECRET_VALUE": ENV_VALUE, "EXTRA": "made-up-extra"}
        assert (sent.resources.cpu_cores, sent.resources.memory_bytes) == (None, 1024**3)
        assert (root / "seed.txt").read_text() == "seed"
        assert (root / "init.txt").read_text() == ENV_VALUE
        assert made.runtime_meta.url == "remote://remote-1/ws-1"
        assert made.runtime_meta.token.get_secret_value() == ""
        assert await backend.get("ws-1", template=template) is made
        assert await backend.list() == ["ws-old"]

        await backend.destroy("ws-1")
        assert workspaces.events[-1] == "destroyed ws-1"
        assert await made.ping() is False, "a destroyed handle's connection is closed"


@pytest.mark.parametrize(
    ("named", "sent"),
    [
        (OLD_DOCKER_RUNTIME_IMAGE, DOCKER_RUNTIME_IMAGE),
        ("", DOCKER_RUNTIME_IMAGE),
        ("registry.local/team/runtime:7", "registry.local/team/runtime:7"),
    ],
)
async def test_the_machine_is_sent_the_image_it_should_judge(storage, tmp_path, named, sent) -> None:
    async with _joined(storage, tmp_path) as (api, workspaces, root), _backend(api) as backend:
        template = _template(root, backend=ContainerTemplateConfig(image=named, workdir=str(root)))

        await backend.create(template, workspace_id="ws-1")

        assert workspaces.created[0].template.backend.image == sent


async def test_a_create_size_reaches_the_machine_including_the_disk(storage, tmp_path) -> None:
    """A disk chosen at create is part of the size on the wire: ``overrides.resources`` reaches the machine's
    ``CreateParams.resources`` (the machine's policy caps it there; see tests/runner/test_kubernetes_workspaces.py
    for the claim it lands in)."""
    async with _joined(storage, tmp_path) as (api, workspaces, root), _backend(api) as backend:
        template = _template(root)
        overrides = WorkspaceTemplateOverrides(
            resources=WorkspaceResourceOverrides(cpu_cores=2, memory_bytes=2 * 1024**3, disk_bytes=20 * 1024**3)
        )
        await backend.create(template, overrides=overrides, workspace_id="ws-1")
        sent = workspaces.created[0]
        assert (sent.resources.cpu_cores, sent.resources.memory_bytes, sent.resources.disk_bytes) == (
            2, 2 * 1024**3, 20 * 1024**3,
        )


async def test_a_kind_the_machine_does_not_offer_is_refused_without_a_call(storage, tmp_path) -> None:
    """The kind gate still stands: a machine whose report does not offer ``local`` refuses the create before any
    call is made."""
    async with _joined(storage, tmp_path) as (api, workspaces, root), _backend(api) as backend:
        template = _template(root, backend=LocalTemplateConfig())
        with pytest.raises(ConfigError, match="mac-mini.*Not supported by this version"):
            await backend.create(template, workspace_id="ws-1")
        assert workspaces.created == []


async def test_a_container_workspace_stays_container_whatever_the_machine_reports(storage, tmp_path) -> None:
    """A container or k8s sandbox IS the boundary: the machine's ``report.sandbox`` speaks only about the
    machine's LOCAL kind, so it never rides onto a container-kind workspace's sandbox. The field stays None (the
    python toolset then labels it ``container``, the true word) through the create AND the re-attach."""
    async with _joined(storage, tmp_path) as (api, _workspaces, root), _backend(api) as backend:
        await _report_sandbox(storage, "bwrap")
        made = await backend.create(_template(root), workspace_id="ws-1")
        assert made.sandbox.machine_isolation_level is None

        async with _backend(api) as second:
            again = await second.get("ws-1", template=_template(root))
            assert again is not None
            assert again.sandbox.machine_isolation_level is None


_KINDS_LOCAL = [MachineKind(kind="local", available=True), MachineKind(kind="container", available=True)]


async def test_a_local_workspace_lives_where_the_runtime_says(storage, tmp_path) -> None:
    """A LOCAL workspace's folder is the machine runtime's own: the runtime names it in its hello answer, and the
    backend never asks the machine where it put things. The template's file lands under that root and the init
    command runs in it, both over the stream, exactly as for a container."""
    kinds = _KINDS_LOCAL
    async with _joined(storage, tmp_path, kinds=kinds) as (api, _workspaces, root), _backend(api) as backend:
        template = _template(
            root,
            backend=LocalTemplateConfig(),
            files=[FileMount(path="seed.txt", source={"kind": "inline", "content": "seed"})],
            init_commands=['printf %s "$SECRET_VALUE" > init.txt'],
        )
        made = await backend.create(template, workspace_id="ws-1")
        assert made.sandbox.workspace_root == str(root)  # what the runtime said, not a default
        assert (root / "seed.txt").read_text() == "seed"
        assert (root / "init.txt").read_text() == ENV_VALUE
        assert (await made.status()).backend == "local"


async def test_a_second_process_reattaches_a_local_workspace_to_the_same_folder(storage, tmp_path) -> None:
    """A restarted primer (a SECOND backend object, nothing cached) re-attaches the same local workspace and
    lands on the same folder: the runtime's hello answer is the one source, and the row stores no root."""
    kinds = _KINDS_LOCAL
    async with _joined(storage, tmp_path, kinds=kinds) as (api, _workspaces, root), _backend(api) as backend:
        await backend.create(_template(root, backend=LocalTemplateConfig()), workspace_id="ws-1")
        async with _backend(api) as second:
            again = await second.get("ws-1", template=_template(root, backend=LocalTemplateConfig()))
            assert again is not None
            assert again.sandbox.workspace_root == str(root)
            assert (await again.ping()) is True


async def test_a_local_workspace_carries_the_level_its_machine_reported(storage, tmp_path) -> None:
    """A LOCAL workspace runs on the machine's own confinement, so the backend (the one who knows the template)
    passes the machine's reported level onto its sandbox. The re-attach carries the SAME word: the level comes
    from the machine's report, not from the create."""
    kinds = _KINDS_LOCAL
    async with _joined(storage, tmp_path, kinds=kinds) as (api, _workspaces, root), _backend(api) as backend:
        await _report_sandbox(storage, "bwrap")
        made = await backend.create(_template(root, backend=LocalTemplateConfig()), workspace_id="ws-1")
        assert made.sandbox.machine_isolation_level == "bwrap"
        assert (await made.status()).backend == "local"

        async with _backend(api) as second:
            again = await second.get("ws-1", template=_template(root, backend=LocalTemplateConfig()))
            assert again is not None
            assert again.sandbox.machine_isolation_level == "bwrap"


@pytest.mark.parametrize("reported", ["firejail", None], ids=["unknown-word", "no-report"])
async def test_a_local_workspace_on_a_machine_that_never_reported_a_level_carries_unavailable(
    storage, tmp_path, reported: str | None
) -> None:
    """The label must never claim more than is true: a LOCAL workspace on a machine whose report names no level,
    or a level primer does not know, carries ``unavailable``, never ``container`` -- its commands run under the
    machine's own confinement, which primer cannot name."""
    kinds = _KINDS_LOCAL
    async with _joined(storage, tmp_path, kinds=kinds) as (api, _workspaces, root), _backend(api) as backend:
        await _report_sandbox(storage, reported)  # the row's report: None when the machine never reported a level
        made = await backend.create(_template(root, backend=LocalTemplateConfig()), workspace_id="ws-1")
        assert made.sandbox.machine_isolation_level == "unavailable"


async def test_a_privileged_local_workspace_does_not_carry_the_machines_level(storage, tmp_path) -> None:
    """A privileged local template runs unwrapped: the machine's confinement does not apply to it, so its sandbox
    never claims the machine's level. The row's exec-isolation answers ``privileged``; the sandbox label names
    ``unavailable``, the least-false word: primer cannot name an enforced confinement here."""
    kinds = _KINDS_LOCAL
    async with _joined(storage, tmp_path, kinds=kinds) as (api, _workspaces, root), _backend(api) as backend:
        await _report_sandbox(storage, "bwrap")
        made = await backend.create(
            _template(root, backend=LocalTemplateConfig(privileged=True)), workspace_id="ws-1"
        )
        assert made.sandbox.machine_isolation_level == "unavailable"


@pytest.mark.parametrize(
    "said",
    ["relative/path", "/workspace/../../etc", "/workspace/\nelsewhere", "/" + "x" * 4096, ""],
    ids=["relative", "traversal", "control", "too-long", "empty"],
)
async def test_a_runtime_that_does_not_name_a_sane_root_is_refused_and_rolled_back(
    storage, tmp_path, said: str
) -> None:
    """The runtime's hello word for its folder is untrusted (a machine is another process on someone else's
    host): a relative path, one that escapes with ``..``, one with a control character, an over-long one, or an
    empty one is refused in plain words naming the machine, and the create path runs the rollback -- the machine
    has already made the workspace when the hello comes."""
    kinds = _KINDS_LOCAL
    async with _joined(
        storage, tmp_path, kinds=kinds, hello_root=said
    ) as (api, workspaces, root), _backend(api) as backend:
        with pytest.raises(ConfigError) as refused:
            await backend.create(_template(root, backend=LocalTemplateConfig()), workspace_id="ws-1")
        assert "mac-mini" in refused.value.message and "update primer-runner" in refused.value.message
        await eventually(lambda: _seen(workspaces, "destroyed ws-1"))


@pytest.mark.parametrize("said", ["/machine/says/other", None], ids=["runtime-says-other", "runtime-says-none"])
async def test_a_container_workspace_keeps_its_own_workdir_what_the_runtime_says(
    storage, tmp_path, said: str | None
) -> None:
    """A container or k8s workspace's root is the TEMPLATE's ``workdir`` (the machine ran inside it), never the
    machine runtime's hello word: the template decides, whatever the machine says."""
    kinds = _KINDS_LOCAL
    async with _joined(storage, tmp_path, kinds=kinds, hello_root=said) as (api, _workspaces, root), _backend(api) as backend:
        made = await backend.create(_template(root), workspace_id="ws-1")
        assert made.sandbox.workspace_root == str(root), "the template's own"


@pytest.mark.parametrize(
    ("raised", "said"),
    [
        (PolicyRefusal("container.enabled", "This machine does not allow Docker workspaces"), "does not allow"),
        (KindUnavailable("Docker is not running on this machine"), "Docker is not running"),
        (ConfigError("x" * 1000), "x" * 500),
    ],
    ids=["refused", "unavailable", "failed"],
)
async def test_a_create_the_machine_turns_down_is_a_config_error(storage, tmp_path, raised, said) -> None:
    async with _joined(storage, tmp_path) as (api, workspaces, root), _backend(api) as backend:
        workspaces.create_raises = raised
        with pytest.raises(ConfigError) as refused:
            await backend.create(_template(root), workspace_id="ws-1")
        assert "mac-mini" in refused.value.message and said in refused.value.message
        assert "x" * 501 not in refused.value.message
        await eventually(lambda: _seen(workspaces, "destroyed ws-1"))


async def _seen(workspaces: MachineStandIn, event: str) -> bool:
    return event in workspaces.events


async def test_a_failed_init_command_destroys_the_workspace(storage, tmp_path) -> None:
    async with _joined(storage, tmp_path) as (api, workspaces, root), _backend(api) as backend:
        with pytest.raises(ConfigError, match=r"init command failed \(rc=3\)"):
            await backend.create(_template(root, init_commands=["exit 3"]), workspace_id="ws-1")
        await eventually(lambda: _seen(workspaces, "destroyed ws-1"))


async def test_a_cancelled_create_asks_for_the_destroy_and_keeps_the_link(storage, tmp_path) -> None:
    async with _joined(storage, tmp_path) as (api, workspaces, root), _backend(api) as backend:
        making = asyncio.create_task(backend.create(_template(root), workspace_id="slow-1"))
        await eventually(lambda: _seen(workspaces, "creating slow-1"))
        making.cancel()
        with pytest.raises(asyncio.CancelledError):
            await making
        await eventually(lambda: _seen(workspaces, "destroyed slow-1"))
        workspaces.release.set()
        assert api.hub.connected("remote-1")
        await backend.create(_template(root), workspace_id="ws-2")


async def test_a_machine_client_waits_a_limited_time_for_its_connection(storage, tmp_path) -> None:
    async with _joined(storage, tmp_path) as (api, _workspaces, _root), _backend(api) as backend:
        assert backend._client("ws-1", {})._connect_wait_s == RECONNECT_WAIT_SECONDS


async def test_an_offline_machine_is_refused_even_with_a_cached_handle(storage, tmp_path) -> None:
    async with _joined(storage, tmp_path) as (api, _workspaces, root), _backend(api) as backend:
        template = _template(root)
        await backend.create(template, workspace_id="ws-1")
        rows = storage.get_storage(RunnerMachine)
        row = await rows.get("remote-1")
        await rows.update(row.model_copy(update={"last_seen_at": datetime.now(UTC) - timedelta(minutes=5)}))

        await backend.initialize()  # never refuses: a refusal here would read as "drop the row"
        for use in (
            backend.get("ws-1", template=template),
            backend.destroy("ws-1"),
            backend.create(template, workspace_id="ws-2"),
        ):
            with pytest.raises(MachineOfflineError, match="mac-mini") as offline:
                await use
        for use in (backend.list(), backend.check_reachable()):
            with pytest.raises(MachineOfflineError):
                await use


async def test_an_offline_refusal_names_the_workspace(storage, tmp_path) -> None:
    async with primer(storage) as api, _backend(api) as backend:
        await machine(storage)  # joined, never connected
        for use in (backend.get("ws-9"), backend.destroy("ws-9")):
            with pytest.raises(MachineOfflineError) as offline:
                await use
            assert offline.value.workspace_id == "ws-9" and "ws-9" in offline.value.message


async def test_a_machine_that_drops_during_a_destroy_is_offline_not_gone(storage, tmp_path) -> None:
    async with _joined(storage, tmp_path) as (api, workspaces, root), _backend(api) as backend:
        await backend.create(_template(root), workspace_id="ws-1")
        workspaces.destroy_waits.clear()
        destroying = asyncio.create_task(backend.destroy("ws-1"))
        await eventually(lambda: _seen(workspaces, "destroying ws-1"))
        await api.hub.drop("remote-1", 1001)
        async with asyncio.timeout(10):
            with pytest.raises(MachineOfflineError, match="mac-mini"):
                await destroying
        workspaces.destroy_waits.set()


async def test_a_destroy_of_an_id_the_machine_does_not_know_is_not_found(storage, tmp_path) -> None:
    async with _joined(storage, tmp_path) as (api, workspaces, _root), _backend(api) as backend:
        workspaces.destroy_raises = NotFoundError("workspace 'ws-7' not found on this machine")
        with pytest.raises(NotFoundError):
            await backend.destroy("ws-7")


async def test_another_process_re_attaches_to_a_workspace(storage, tmp_path) -> None:
    async with _joined(storage, tmp_path) as (api, _workspaces, root), _backend(api) as first:
        template = _template(root)
        made = await first.create(template, workspace_id="ws-1")
        await made.write_file("note.txt", b"kept")
        async with _backend(api) as second:
            again = await second.get("ws-1", template=template)
            assert again is not None and again is not made
            assert await again.read_file("note.txt") == b"kept"
            assert await second.get("ws-1", template=template) is again


async def test_a_re_attach_is_gone_only_when_the_machine_says_so(storage, tmp_path) -> None:
    async with _joined(storage, tmp_path) as (api, workspaces, root), _backend(api) as backend:
        template = _template(root)
        assert await backend.get("ws-1") is None, "no template to build the handle from"

        workspaces.runtime_raises = NotFoundError("workspace 'ws-1' not found on this machine")
        assert await backend.get("ws-1", template=template) is None

        workspaces.runtime_raises = ConfigError("The workspace's container does not answer on this machine")
        with pytest.raises(WorkspaceUnreachableError, match="does not answer"):
            await backend.get("ws-1", template=template)

        workspaces.runtime_raises = KindUnavailable("Docker is not running on this machine")
        with pytest.raises(MachineOfflineError, match="cannot be used now: Docker is not running") as away:
            await backend.get("ws-1", template=template)
        assert away.value.workspace_id == "ws-1" and away.value.reason == "Docker is not running on this machine"


async def test_a_handle_the_machine_no_longer_knows_is_dropped(storage, tmp_path) -> None:
    async with _joined(storage, tmp_path) as (api, workspaces, root), _backend(api) as backend:
        template = _template(root)
        made = await backend.create(template, workspace_id="ws-1")
        workspaces.runtime_raises = NotFoundError("workspace 'ws-1' not found on this machine")
        await made.sandbox._client._ws.close()  # the link drops; the reconnect is told the workspace is not there

        async def gone() -> bool:
            return made.gone

        await eventually(gone, seconds=10)
        assert await backend.get("ws-1", template=template) is None


async def test_an_owner_that_cannot_be_reached_is_named_without_its_password(storage, tmp_path) -> None:
    owner = lambda _url: "http://admin:made-up-password@127.0.0.1:1"  # noqa: E731
    async with _joined(storage, tmp_path, owner_url=owner) as (api, _workspaces, root), _backend(api) as backend:
        template = _template(root)
        for use in (backend.get("ws-1", template=template), backend.destroy("ws-1")):
            with pytest.raises(MachineOfflineError, match="127.0.0.1:1.*advertise_url") as unreachable:
                await use
            assert "made-up-password" not in unreachable.value.message


async def test_the_process_that_holds_the_machine_dials_itself_on_its_local_address(storage, tmp_path) -> None:
    advertised = "http://10.255.255.1:9"  # an outside address this machine cannot reach
    async with _joined(storage, tmp_path, owner_url=lambda _url: advertised) as (api, _workspaces, root):
        async with _backend(api, own_url=advertised, local=api.url) as backend:
            async with asyncio.timeout(15):
                made = await backend.create(_template(root), workspace_id="ws-1")
            await made.write_file("here.txt", b"yes")
            assert (root / "here.txt").read_bytes() == b"yes"


async def test_no_ticket_token_or_env_value_reaches_the_log(
    storage, tmp_path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    tickets: list[str] = []
    mint = link_module.mint_internal_ticket
    monkeypatch.setattr(link_module, "mint_internal_ticket", lambda *a, **k: tickets.append(mint(*a, **k)) or tickets[-1])
    caplog.set_level(logging.DEBUG)
    async with _joined(storage, tmp_path) as (api, workspaces, root), _backend(api) as backend:
        template = _template(root)
        await backend.create(template, workspace_id="ws-1")
        workspaces.runtime_raises = ConfigError("not now")
        async with _backend(api) as second:
            with pytest.raises(WorkspaceUnreachableError) as unreachable:
                await second.get("ws-1", template=template)
        workspaces.create_raises = PolicyRefusal("container.enabled", "no")
        with pytest.raises(ConfigError) as refused:
            await backend.create(template, workspace_id="ws-2")
    assert len(tickets) >= 3
    # websockets logs frame contents at DEBUG; configure_logging drops those in a deployment.
    logged = "\n".join(r.getMessage() for r in caplog.records if r.name != "uvicorn.error")
    said = logged + unreachable.value.message + refused.value.message
    for secret in (ENV_VALUE, TOKEN, *tickets):
        assert secret not in said


async def test_the_registry_builds_a_remote_backend_from_its_dependencies(storage, tmp_path) -> None:
    async with primer(storage) as api:
        await machine(storage)
        wired = WorkspaceRegistry(storage, remote=_deps(api))
        try:
            assert isinstance(await wired.get_backend("remote-1"), RemoteWorkspaceBackend)
        finally:
            await wired.aclose()
        with pytest.raises(ConfigError, match="remote"):
            await WorkspaceRegistry(storage).get_backend("remote-1")
