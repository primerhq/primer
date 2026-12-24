"""The server follows no link that a workspace's own commands leave where it reads or writes.

Real local workspace, real sandbox where the host has one (the links are then made by a confined command, with a
control that the same command cannot write outside by itself). "Outside" is a folder of this test's own, neither in the
home nor in the workspace; every case asserts that nothing in it changed. Files elsewhere are never touched.
"""

from __future__ import annotations

import asyncio
import io
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import watchfiles

import primer.workspace.local.confine as confine_mod
from primer.agent.workspace_executor import WorkspaceAgentExecutor
from primer.api.config import AppConfig
from primer.graph.workspace_executor import WorkspaceGraphExecutor
from primer.model.except_ import BadRequestError, NotFoundError
from primer.bus.host_inotify_probe import HostInotifyProbe
from primer.model.workspace import FileMount, LocalTemplateConfig, WorkspaceTemplate
from primer.model.workspace_session import AgentBinding
from primer.workspace.local import rooted
from primer.workspace.local.backend import LocalWorkspaceBackend
from primer.workspace.local.confine import ExecIsolation, build_policy, confine, confined_env, prepare_workspace
from primer.workspace.local.workspace import LocalWorkspace
from primer.workspace.tool import ToolCallContext

pytestmark = pytest.mark.skipif(shutil.which("git") is None or not hasattr(os, "symlink"), reason="needs git and links")

_SESSION = "s-1"
_OTHER = "s-2"
_SECRET = "server-only text\n"


class _Env:
    def __init__(self, base: Path, policy) -> None:
        self.base = base
        self.home = base / "home"
        self.outside = base / "outside"
        self.sandboxed = policy.level is not ExecIsolation.UNAVAILABLE
        self.policy = policy
        self.home.mkdir()
        self.outside.mkdir()
        (self.outside / "victim").write_text(_SECRET)
        (self.outside / "dir").mkdir()
        (self.outside / "dir" / "victim").write_text(_SECRET)

    async def open(self) -> None:
        self.backend = LocalWorkspaceBackend(root=self.home / ".primer" / "workspaces")
        self.ws = await self.backend.create(
            WorkspaceTemplate(description="links", provider_id="local-1", backend=LocalTemplateConfig(privileged=not self.sandboxed)),
            workspace_id="ws-links",
        )
        self.root = self.ws.root.resolve()
        self.session = await self.ws.start_session(AgentBinding(agent_id="a-1", agent_name="A"), id=_SESSION)
        await self.ws.start_session(AgentBinding(agent_id="a-1", agent_name="A"), id=_OTHER)
        self.slot = self.root / ".state" / "sessions" / _SESSION

    def snapshot(self) -> dict[str, bytes | None]:
        """Everything in the outside folder: a changed byte, a new name or a missing one shows."""
        return {
            str(p.relative_to(self.outside)): (p.read_bytes() if p.is_file() else None)
            for p in sorted(self.outside.rglob("*"))
        }

    def plant(self, command: str) -> None:
        """Run ``command`` as the workspace's own command would (confined, in the workspace root)."""
        argv = ["/bin/sh", "-c", command]
        env = dict(os.environ)
        if self.sandboxed:
            prepare_workspace(self.root, self.policy)  # as the exec tool does before each command
            argv = confine(command, workspace_root=self.root, policy=self.policy, shell=True)
            env = confined_env(env, workspace_root=self.root, policy=self.policy)
        done = subprocess.run(argv, cwd=self.root, env=env, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, f"could not plant: {done.stderr}"

    def link(self, target: Path, at: str) -> None:
        self.plant(f"rm -rf {shlex.quote(at)} && ln -s {shlex.quote(str(target))} {shlex.quote(at)}")

    async def tool(self, tool_id: str, **args):
        tool = next(t for t in self.session.workspace_tools if t.id == tool_id)
        ctx = ToolCallContext.model_construct(
            workspace_id=self.ws.id, session_id=_SESSION, agent_id="a-1", call_id="c-1",
            abort=asyncio.Event(), session=self.session,
        )
        return await tool.execute(tool.parameters().model_validate(args), ctx)


@pytest.fixture
async def env(monkeypatch):
    # /var/tmp: outside the temp folder and outside the real home.
    base = Path(tempfile.mkdtemp(prefix="pln-", dir="/var/tmp")).resolve()
    monkeypatch.setattr(confine_mod, "_account_home", lambda: None)  # this world has one home
    monkeypatch.setenv("HOME", str(base / "home"))
    policy = build_policy(AppConfig(host="127.0.0.1", port=8123))
    monkeypatch.setattr(confine_mod, "_POLICY", policy)
    live = _Env(base, policy)
    try:
        await live.open()
        yield live
    finally:
        await live.backend.aclose()
        confine_mod.discard_workspace_temp(base / "home" / ".primer" / "workspaces" / "ws-links")
        shutil.rmtree(base, ignore_errors=True)


async def _attempt(awaitable) -> None:
    """The server may refuse or replace; what the test asserts is that nothing outside changed."""
    try:
        await asyncio.wait_for(awaitable, timeout=30)
    except TimeoutError:
        raise
    except Exception:  # noqa: BLE001, S110 - refusal is one of the two allowed outcomes
        pass


async def test_the_control_a_command_cannot_write_outside_by_itself(env) -> None:
    if not env.sandboxed:
        pytest.skip("this host cannot sandbox")
    before = env.snapshot()

    with pytest.raises(AssertionError):
        env.plant(f"echo x >> {shlex.quote(str(env.outside / 'victim'))}")

    assert env.snapshot() == before


# ---- the server's own files: session log, session files, graph log -----------


@pytest.mark.parametrize("where", ["file", "folder"])
async def test_an_event_row_is_not_appended_through_a_link(env, where) -> None:
    before = env.snapshot()
    if where == "file":
        env.link(env.outside / "victim", f".state/sessions/{_SESSION}/messages.jsonl")
    else:
        (env.outside / "dir" / "messages.jsonl").write_text(_SECRET)
        before = env.snapshot()
        env.link(env.outside / "dir", f".state/sessions/{_SESSION}")

    await _attempt(env.ws.append_message_line(_SESSION, b'{"agent":"text"}'))

    assert env.snapshot() == before


@pytest.mark.parametrize("where", ["file", "folder", "state"])
async def test_a_commit_does_not_write_through_a_link(env, where) -> None:
    if where == "file":
        env.link(env.outside / "victim", f".state/sessions/{_SESSION}/messages.jsonl")
    elif where == "folder":
        env.link(env.outside / "dir", f".state/sessions/{_SESSION}")
    else:
        env.link(env.outside / "dir", ".state/sessions")
    before = env.snapshot()

    await _attempt(env.ws.state_repo.commit(_SESSION, summary="m", op="message", appends={"messages.jsonl": b"agent text\n"}))
    await _attempt(env.ws.state_repo.commit(_SESSION, summary="m", op="message", files={"todos.json": "agent text"}))
    await _attempt(env.ws.state_repo.commit_arbitrary(summary="m", files={f"sessions/{_SESSION}/x/y.json": "agent text"}))

    assert env.snapshot() == before


async def test_a_link_at_a_file_the_server_owns_is_replaced(env) -> None:
    env.link(env.outside / "victim", f".state/sessions/{_SESSION}/session.json")
    before = env.snapshot()

    info = await env.session.info()
    await env.ws.state_repo.commit(_SESSION, summary="m", op="status_change", files={"session.json": info.model_dump_json()})

    assert env.snapshot() == before
    assert not (env.slot / "session.json").is_symlink()
    assert await env.ws.state_repo.load_session_info(_SESSION) is not None


async def test_state_is_not_read_through_a_link(env) -> None:
    info = (await env.session.info()).model_dump_json()
    (env.outside / "dir" / "session.json").write_text(info)
    env.link(env.outside / "dir" / "session.json", f".state/sessions/{_SESSION}/session.json")
    env.link(env.outside / "victim", f".state/sessions/{_SESSION}/messages.jsonl")

    assert await env.ws.state_repo.load_session_info(_SESSION) is None
    assert await env.ws.state_repo.read_state_file(f"sessions/{_SESSION}/messages.jsonl") is None
    assert await env.ws.state_repo.stat_state_file(f"sessions/{_SESSION}/messages.jsonl") is None
    assert "messages.jsonl" not in await env.ws.state_repo.list_state_dir(f"sessions/{_SESSION}")
    with pytest.raises(BadRequestError):
        await env.ws.read_file(f".state/sessions/{_SESSION}/messages.jsonl")


async def test_a_link_below_state_is_not_followed_even_when_it_stays_inside(env) -> None:
    env.plant("mkdir v2 && echo kept > v2/turns.jsonl && ln -s ../v2 .state/logs")

    with pytest.raises(BadRequestError):
        await env.ws.read_file(".state/logs/turns.jsonl")
    with pytest.raises(BadRequestError):
        await env.ws.append_state_line(".state/logs/turns.jsonl", b"agent text")
    with pytest.raises(BadRequestError):
        await env.ws.write_state_file(".state/logs/turns.jsonl", b"agent text")

    assert (env.root / "v2" / "turns.jsonl").read_text() == "kept\n"


async def test_a_session_file_with_bad_contents_does_not_stop_the_listing(env) -> None:
    env.plant(f"echo '{{' > .state/sessions/{_SESSION}/session.json")

    listed = await env.ws.list_sessions()

    assert {s.session_id for s in listed} == {_SESSION, _OTHER}


async def test_one_bad_session_does_not_stop_the_others(env) -> None:
    env.plant(f"rm .state/sessions/{_SESSION}/session.json && mkfifo .state/sessions/{_SESSION}/session.json")
    env.plant(f"rm .state/sessions/{_SESSION}/agent.json && mkfifo .state/sessions/{_SESSION}/agent.json")

    listed = await asyncio.wait_for(env.ws.list_sessions(), timeout=30)
    env.ws.state_repo._agent_by_session.clear()
    await asyncio.wait_for(env.ws.state_repo.commit(_OTHER, summary="m", op="message", files={"todos.json": "[]"}), timeout=30)

    assert _OTHER in {s.session_id for s in listed}


@pytest.mark.parametrize("name", ["messages.jsonl", ".log.lock"])
async def test_a_fifo_in_the_log_place_does_not_hang_the_server(env, name) -> None:
    env.plant(f"rm -f .state/sessions/{_SESSION}/{name} && mkfifo .state/sessions/{_SESSION}/{name}")
    try:
        await _attempt(env.ws.append_message_line(_SESSION, b"{}"))
        if name == ".log.lock":
            assert (env.slot / "messages.jsonl").read_bytes().endswith(b"{}\n"), "the lock file is the server's: replaced"
    finally:
        # Let a writer that did block go on, so a failure here does not hang the run.
        fd = os.open(env.slot / name, os.O_RDONLY | os.O_NONBLOCK) if (env.slot / name).is_fifo() else None
        if fd is not None:
            await asyncio.sleep(0.2)
            os.close(fd)


def _graph_executor(env) -> WorkspaceGraphExecutor:
    """A graph executor on the workspace's state repo; no model is ever called."""
    from primer.model.graph import Graph, _BeginNode, _EndNode, _StaticEdge

    graph = Graph(
        id="g", description="g",
        nodes=[_BeginNode(id="b"), _EndNode(id="e", output_template="x")],
        edges=[_StaticEdge(from_node="b", to_node="e")],
    )

    async def _never(*_):
        raise AssertionError("no model is called")

    return WorkspaceGraphExecutor(
        graph=graph, agent_resolver=_never, llm_resolver=_never, state_repo=env.ws.state_repo, graph_session_id="gs-1",
    )


async def test_the_turn_log_is_not_written_through_a_link(env) -> None:
    env.plant(f"mkdir -p .state/graphs/gs-1/nodes && ln -s {shlex.quote(str(env.outside / 'victim'))} .state/graphs/gs-1/turns.jsonl")
    env.link(env.outside / "dir", ".state/graphs/gs-1/nodes/n1")
    before = env.snapshot()
    executor = _graph_executor(env)

    await _attempt(executor._graph_turn_log._append(b"agent text\n"))
    await _attempt(executor._turn_log_factory("n1")._append(b"agent text\n"))

    assert env.snapshot() == before


async def test_the_turn_log_is_not_read_through_a_link(env) -> None:
    env.plant(f"mkdir -p .state/graphs/gs-1 && ln -s {shlex.quote(str(env.outside / 'victim'))} .state/graphs/gs-1/turns.jsonl")
    log = _graph_executor(env)._graph_turn_log

    with pytest.raises(OSError, match="refusing a link"):
        await log._read()
    with pytest.raises(OSError, match="refusing a link"):
        await log._read_tail(100)


async def test_a_state_line_is_not_appended_through_a_link(env) -> None:
    env.link(env.outside / "dir", ".state/logs")
    before = env.snapshot()

    await _attempt(env.ws.append_state_line(".state/logs/turns.jsonl", b"agent text"))
    await _attempt(env.ws.write_state_file(".state/logs/mounts.json", b"agent text"))

    assert env.snapshot() == before


async def test_the_error_for_a_replaced_log_names_the_file(env) -> None:
    env.link(env.outside / "victim", f".state/sessions/{_SESSION}/messages.jsonl")

    with pytest.raises(OSError, match=r"\.state/sessions/s-1/messages\.jsonl"):
        await env.ws.append_message_line(_SESSION, b"{}")


@pytest.mark.parametrize("place", ["outside", "shared_temp"])
async def test_a_command_cannot_hard_link_an_outside_file_in(env, place) -> None:
    """A hard link looks like any regular file, so the appends rest on the sandbox not letting one be made."""
    if not env.sandboxed:
        pytest.skip("this host cannot sandbox")
    holder = env.outside if place == "outside" else Path(tempfile.mkdtemp(prefix="pln-t-"))
    try:
        source = holder / "linked"
        source.write_text("before\n")
        link = env.slot / "extra"
        os.link(source, link)  # the control: without the sandbox the link can be made
        assert link.stat().st_nlink == 2
        link.unlink()

        with pytest.raises(AssertionError):
            env.plant(f"ln {shlex.quote(str(source))} .state/sessions/{_SESSION}/extra")

        assert not link.exists() and source.stat().st_nlink == 1
    finally:
        if holder != env.outside:
            shutil.rmtree(holder, ignore_errors=True)


async def test_the_file_watch_reports_nothing_from_outside(env) -> None:
    """A real recursive watch, with a link to the outside folder in place before it starts."""
    env.link(env.outside / "dir", "out")
    probe = HostInotifyProbe(root=str(env.root))
    seen: list[str] = []

    async def _collect() -> None:
        async for change in probe.watch(["."]):
            seen.append(change.path)

    task = asyncio.create_task(_collect())
    try:
        await asyncio.sleep(1.0)
        (env.outside / "dir" / "only-outside").write_text("x")
        (env.root / "inside").write_text("x")  # the control: the watch is running
        for _ in range(100):
            if "inside" in seen:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert "inside" in seen
    assert not [path for path in seen if "only-outside" in path]


async def test_the_file_watch_drops_an_event_behind_a_link_that_leads_out(env, monkeypatch) -> None:
    """The same on every platform: the watcher is stood in for, so the event behind the link is there to be dropped."""
    env.link(env.outside / "dir", "out")
    env.plant("mkdir v2 && ln -s v2 current")
    events = ["out/only-outside", "current/kept", "v2/kept", "gone/deeper/kept"]

    async def _awatch(_root):
        yield {(watchfiles.Change.added, f"{env.root}/{rel}") for rel in events}

    monkeypatch.setattr(watchfiles, "awatch", _awatch)

    seen = {change.path async for change in HostInotifyProbe(root=str(env.root)).watch(["."])}

    assert seen == {"current/kept", "v2/kept", "gone/deeper/kept"}


@pytest.mark.parametrize("at", [".tmp", ".tmp/home", ".tmp/tmp"])
async def test_the_folders_a_command_gets_are_not_made_through_a_link(env, at) -> None:
    env.link(env.outside / "dir", at)
    before = env.snapshot()

    prepare_workspace(env.root, env.policy)

    assert env.snapshot() == before
    assert (env.root / ".tmp" / "home").is_dir() and not (env.root / ".tmp").is_symlink()
    assert not (env.root / ".tmp" / "home").is_symlink()


# ---- the output cache ---------------------------------------------------------


@pytest.mark.parametrize("where", ["session", "tmp"])
async def test_a_cached_output_is_not_written_through_a_link(env, where) -> None:
    env.link(env.outside / "dir", f".tmp/{_SESSION}" if where == "session" else ".tmp")
    before = env.snapshot()

    path = Path(await env.session.cache_output("agent text"))

    assert env.snapshot() == before
    assert path.read_text() == "agent text" and path.resolve() == env.root / ".tmp" / _SESSION / path.name


async def test_the_cache_sweep_deletes_nothing_through_a_link(env) -> None:
    (env.outside / "dir" / "tool_1_00000001.txt").write_text(_SECRET)
    env.link(env.outside / "dir", ".tmp/old-session")
    env.plant(f"mkdir -p .tmp/{_OTHER} && touch .tmp/{_OTHER}/tool_1_00000002.txt")
    before = env.snapshot()

    await env.ws._cache.cleanup()
    await _attempt(env.ws._cache.cleanup_session("old-session"))

    assert env.snapshot() == before
    assert not (env.root / ".tmp" / _OTHER / "tool_1_00000002.txt").exists(), "a real old file is still swept"


@pytest.mark.parametrize("where", ["slot", "above"])
async def test_removing_a_session_deletes_nothing_through_a_link(env, where) -> None:
    (env.outside / "dir" / _SESSION).mkdir()
    (env.outside / "dir" / _SESSION / "victim").write_text(_SECRET)
    env.link(env.outside / "dir", f".state/sessions/{_SESSION}" if where == "slot" else ".state/sessions")
    before = env.snapshot()

    await env.ws.remove_session(_SESSION)

    assert env.snapshot() == before


# ---- the user's part: artifact folder, template files, tools and file routes ---


async def test_the_artifact_folder_is_not_made_through_a_link(env) -> None:
    env.link(env.outside / "dir", "artifacts")
    before = env.snapshot()

    agent = SimpleNamespace(_session=env.session)
    await WorkspaceAgentExecutor._ensure_artifact_dir(agent)
    graph = SimpleNamespace(_state_repo=env.ws.state_repo, _graph_session_id="gs-1")
    await WorkspaceGraphExecutor._ensure_artifact_dir(graph)

    assert env.snapshot() == before


async def test_a_template_file_is_not_written_through_a_link(env) -> None:
    env.link(env.outside / "victim", "notes.txt")
    before = env.snapshot()

    await _attempt(env.backend._materialise_resolved_file(env.root, SimpleNamespace(path="notes.txt", content=b"x", mode=None)))

    assert env.snapshot() == before


def _swap_after_check(monkeypatch, env, owner, name: str, folder: str, *, before: bool = False) -> None:
    """Make ``folder`` a link to the outside folder right after ``owner.name`` approved a path (with ``before``, just ahead
    of that call): what a command running in the background can do between a check and the operation."""
    checked = getattr(owner, name)
    done = []

    def _swap() -> None:
        if not done:
            done.append(True)
            env.link(env.outside / "dir", folder)

    def _then_swap(*args, **kwargs):
        if before:
            _swap()
        out = checked(*args, **kwargs)
        _swap()
        return out

    monkeypatch.setattr(owner, name, _then_swap)


# Per tool: where the swap lands (the last step before the file is touched), the call, and what would show that it got out.
_SWAPS = {
    "grep": ("workspace_relative", False, {"pattern": "server", "path": "d/victim", "output_mode": "content"}, []),
    "ls": ("_walk", True, {"path": "d"}, ["only-outside"]),
    "glob": ("workspace_relative", False, {"path": "d", "pattern": "*"}, ["d/victim"]),
}


@pytest.mark.parametrize("tool_id", list(_SWAPS))
async def test_a_tool_opens_what_it_checked(env, monkeypatch, tool_id) -> None:
    import importlib

    hook, before_call, args, shows = _SWAPS[tool_id]
    (env.root / "d").mkdir()
    (env.root / "d" / "victim").write_text("inside\n")
    env.session.mark_read("d/victim")
    (env.outside / "dir" / "only-outside").write_text(_SECRET)
    before = env.snapshot()
    module = importlib.import_module(f"primer.workspace.local.tools.{tool_id}")
    _swap_after_check(monkeypatch, env, module, hook, "d", before=before_call)

    try:
        out = (await env.tool(tool_id, **args)).output
    except Exception as exc:  # noqa: BLE001 - refusal is one of the two allowed outcomes
        out = str(exc)

    assert (env.root / "d").is_symlink(), "the swap did not happen"
    assert env.snapshot() == before
    assert not [text for text in [_SECRET.strip(), *shows] if text in out]


@pytest.mark.parametrize("op", ["write", "mkdir", "move_in"])
async def test_a_file_route_opens_what_it_checked(env, monkeypatch, op) -> None:
    (env.root / "d").mkdir()
    (env.root / "d" / "victim").write_text("inside\n")
    (env.root / "mine").write_text("inside\n")
    before = env.snapshot()
    if op == "move_in":
        original = env.ws._resolve_entry
        seen = []

        def _swap_on_second(path):
            out = original(path)
            seen.append(path)
            if len(seen) == 2:
                env.link(env.outside / "dir", "d")
            return out

        monkeypatch.setattr(env.ws, "_resolve_entry", _swap_on_second)
    else:
        _swap_after_check(monkeypatch, env, env.ws, "_resolve_path", "d")

    async def _run():
        if op == "write":
            await env.ws.write_file("d/victim", b"agent text")
        elif op == "mkdir":
            await env.ws.make_dir("d/new")
        else:
            await env.ws.move_file("mine", "d/new")

    await _attempt(_run())

    assert env.snapshot() == before


# The tests above swap right after a path is resolved, where the next look still refuses. Here the swap lands after the last
# look the code takes (the ``rooted`` call named, on that path), so only the operation itself is left to meet the link.
_LAST_LOOKS = {
    "read": ("lstat", "d/victim"),
    "download": ("lstat", "d/victim"),
    "list": ("lstat", "d"),
    "move": ("lstat", "d/victim"),
    "delete": ("lstat", "d/victim"),
    "delete_folder": ("lstat", "d/sub"),
    "tool_write": ("lstat", "d/victim"),
    "tool_edit": ("read_bytes", "d/victim"),
    "tool_read": ("open_read", "d/victim"),
}


@pytest.mark.parametrize("op", list(_LAST_LOOKS))
async def test_a_link_made_after_the_last_look_is_not_followed(env, monkeypatch, op) -> None:
    (env.root / "d" / "sub").mkdir(parents=True)
    (env.root / "d" / "victim").write_text("inside\n")
    (env.outside / "dir" / "sub").mkdir()
    (env.outside / "dir" / "sub" / "keep").write_text(_SECRET)
    env.session.mark_read("d/victim")
    before = env.snapshot()
    call, looked_at = _LAST_LOOKS[op]
    real, swapped = getattr(rooted, call), []

    def _then_swap(root, path):
        out = real(root, path)
        if not swapped and Path(path) == env.root / looked_at:
            swapped.append(True)
            env.link(env.outside / "dir", "d")
        return out

    monkeypatch.setattr(rooted, call, _then_swap)
    got = ""

    async def _run():
        nonlocal got
        if op == "read":
            got = (await env.ws.read_file("d/victim")).decode()
        elif op == "download":
            data = b"".join([chunk async for chunk in env.ws.download_archive(["d/victim"])])
            with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                got = b"".join(tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()).decode()
        elif op == "list":
            got = " ".join(f"{e.path}:{e.size_bytes}" for e in await env.ws.list_files("d"))
        elif op == "move":
            await env.ws.move_file("d/victim", "taken")
        elif op == "delete":
            await env.ws.delete_file("d/victim")
        elif op == "delete_folder":
            await env.ws.delete_file("d/sub", recursive=True)
        elif op == "tool_write":
            got = str((await env.tool("write", path="d/victim", content="agent text", force=True)).output)
        elif op == "tool_edit":
            got = str((await env.tool("edit", path="d/victim", old_string="inside", new_string="agent")).output)
        elif op == "tool_read":
            got = str((await env.tool("read", path="d/victim")).output)

    await _attempt(_run())

    assert swapped, "the swap did not happen"
    assert env.snapshot() == before
    assert _SECRET.strip() not in got and f"victim:{len(_SECRET)}" not in got
    assert not (env.root / "taken").is_file() or (env.root / "taken").read_text() != _SECRET


#: Swaps each folder with a link to the outside folder and back, in one step each, so the path is never absent.
_SWAPPER = """
import ctypes, os, sys, time
libc = ctypes.CDLL(None)
out, paths = sys.argv[1], sys.argv[2:]
def swap(a):
    old, new = a.encode(), (a + ".lnk").encode()
    if sys.platform == "darwin":
        libc.renamex_np(old, new, 2)
    else:
        libc.renameat2(-100, old, -100, new, 2)
for p in paths:
    os.symlink(out, p + ".lnk")
end = time.monotonic() + 4
while time.monotonic() < end:
    for p in paths:
        swap(p)
    time.sleep(0.001)
"""


async def test_a_link_swapped_while_the_server_writes_lets_nothing_out(env) -> None:
    """A real command in the background flips the session's log folder and its cache folder while the server writes."""
    (env.outside / "dir" / "messages.jsonl").write_text(_SECRET)
    env.plant(f"mkdir -p .tmp/{_SESSION}")
    (env.root / "swap.py").write_text(_SWAPPER)
    before = env.snapshot()
    paths = (f".state/sessions/{_SESSION}", f".tmp/{_SESSION}")
    command = shlex.join([sys.executable, "swap.py", str(env.outside / "dir"), *paths])
    argv = confine(command, workspace_root=env.root, policy=env.policy, shell=True) if env.sandboxed else ["/bin/sh", "-c", command]
    swapper = subprocess.Popen(argv, cwd=env.root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    writes = linked = 0
    try:
        deadline = time.monotonic() + 30
        while swapper.poll() is None and time.monotonic() < deadline:
            linked += any((env.root / p).is_symlink() for p in paths)
            await _attempt(env.ws.append_message_line(_SESSION, b'{"agent":"text"}'))
            await _attempt(env.session.cache_output("agent text"))
            writes += 1
    finally:
        swapper.kill()
        swapper.wait(timeout=30)

    assert writes > 20 and linked > 5, f"the race was not exercised: {writes} writes, {linked} of them with a link in place"
    assert env.snapshot() == before


# ---- ordinary links inside the workspace keep working --------------------------


async def test_links_that_stay_inside_work_for_tools_routes_and_commands(env) -> None:
    env.plant("mkdir v2 && echo first > v2/file && ln -s v2 current && ln -s v2/file alias")

    assert "first" in (await env.tool("read", path="current/file")).output
    await env.tool("edit", path="alias", old_string="first", new_string="second")
    await env.tool("write", path="current/new", content="made")
    assert "v2/file" in (await env.tool("grep", pattern="second", path="current")).output
    assert "current/new" not in (await env.tool("glob", pattern="v2/*")).output
    assert "v2/new" in (await env.tool("glob", pattern="v2/*")).output
    assert "new" in (await env.tool("ls", path="current")).output
    assert await env.ws.read_file("current/file") == b"second\n"
    await env.ws.write_file("current/api", b"api")
    assert (await env.ws.file_info("alias")).kind == "file"
    assert {e.path for e in await env.ws.list_files("current")} == {"v2/api", "v2/file", "v2/new"}
    await env.ws.move_file("current/api", "current/api2")
    await env.ws.delete_file("alias")
    assert (env.root / "v2" / "file").exists() and not (env.root / "alias").is_symlink()
    code = (await env.tool("exec", command="cat current/new current/api2", description="read")).output
    assert "made" in code and "api" in code
    assert (env.root / "current").is_symlink()


async def test_a_root_that_is_a_link_still_works(env) -> None:
    """A workspace folder an operator moved and left a link to: a handle made over the link works in the folder behind it."""
    moved = env.base / "moved"
    env.ws.root.rename(moved)
    env.ws.root.symlink_to(moved)
    ws = await LocalWorkspace.materialise(workspace_id=env.ws.id, root=env.ws.root, template=env.ws.template, env={})

    await ws.write_file("a/b.txt", b"x")
    await ws.append_message_line(_SESSION, b"{}")

    assert await ws.read_file("a/b.txt") == b"x" and (moved / "a" / "b.txt").read_bytes() == b"x"
    assert (moved / ".state" / "sessions" / _SESSION / "messages.jsonl").read_bytes().endswith(b"{}\n")


async def test_a_missing_file_is_still_not_found(env) -> None:
    with pytest.raises(NotFoundError):
        await env.ws.read_file("nope/nope")
