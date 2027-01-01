"""``exec``: run a shell command inside the workspace (module ``exec_`` because ``exec`` is a builtin)."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import BaseModel, Field

from primer.common.process_group import command_session, kill_process_group, start_to_the_end
from primer.model.except_ import BadRequestError, NotFoundError
from primer.model.workspace import WorkspaceTemplate
from primer.workspace._locks import WorkspaceLockTable
from primer.workspace.browser import command_env, may_have_a_browser, sign_in_file
from primer.workspace.local.confine import (
    ExecUnavailable,
    confine,
    confinement_applies,
    confined_env,
    current_policy,
    prepare_workspace,
)
from primer.workspace.tool import ToolCallContext, ToolResult, WorkspaceTool
from primer.workspace.local.tools._common import (
    TOOL_RESULT_CAP_BYTES,
    _curated_subprocess_env,
    resolve_workspace_path,
)


_DEFAULT_TIMEOUT_MS = 120_000


class ExecArgs(BaseModel):
    """Arguments for the ``exec`` tool."""

    command: str = Field(
        ...,
        min_length=1,
        description="Command line; passed as a single string to a shell.",
    )
    workdir: str = Field(
        default=".",
        description="Working directory relative to the workspace root.",
    )
    timeout_ms: int = Field(
        default=_DEFAULT_TIMEOUT_MS,
        gt=0,
        description="Hard timeout in milliseconds.",
    )
    background: bool = Field(
        default=False,
        description=(
            "Spawn the process and return immediately. Background mode "
            "is reserved for a future iteration; setting True today "
            "raises BadRequestError."
        ),
    )
    check: bool = Field(
        default=False,
        description=(
            "Fail the tool call when the command exits non-zero. Default False "
            "keeps the historical behaviour, where a failing command returns "
            "normally and its exit code is visible only in the output text - so "
            "a graph node wrapping it reports success no matter what happened "
            "inside. Set True for any step whose failure should stop the graph."
        ),
    )
    description: str = Field(
        ...,
        min_length=1,
        description="One-line description of what the command does.",
    )
    access: Literal["read", "write"] = Field(
        default="write",
        description=(
            "Declared filesystem intent. 'write' (default) serializes this "
            "command against other writers in the same workdir; 'read' skips "
            "the write-lock so read-only commands stay fully parallel. "
            "Declaring 'read' wrongly is never worse than today's baseline."
        ),
    )
    writes: list[str] | None = Field(
        default=None,
        description=(
            "Optional list of paths/globs this command writes. When given, "
            "the lock narrows to those paths instead of the whole workdir "
            "subtree, for maximum parallelism."
        ),
    )


class Exec(WorkspaceTool):
    """Run a shell command.

    Output is ``<exit code>\\n<stdout>\\n<stderr>``, each stream capped head plus tail with an omitted-bytes marker and
    ``truncated`` set. A timeout kills the process group (``BadRequestError``); background mode is not implemented yet.
    """

    self_bounded: ClassVar[bool] = True
    id: ClassVar[str] = "exec"

    def __init__(
        self,
        workspace_root: Path,
        *,
        env: dict[str, str] | None = None,
        locks: WorkspaceLockTable | None = None,
        strict: bool = False,
        template: WorkspaceTemplate | None = None,
    ) -> None:
        """``env`` merges over the curated subprocess env; ``locks`` is the workspace's lock table (``strict``: one root
        scope).

        ``template``'s admin-only ``privileged`` flag decides at spawn whether the command is sandboxed (no template:
        confined).
        """
        self._root = Path(workspace_root)
        self._env = env
        self._locks = locks
        self._strict = strict
        self._template = template

    def parameters(self) -> type[BaseModel]:
        return ExecArgs

    def _exec_lock_ctx(self, args: "ExecArgs", cwd: Path):
        """The Tier-B lock for one call: none for ``access="read"``, sorted path locks for declared ``writes``, else the
        workdir scope.

        The scope key is derived like the write and edit tools', so a same-folder write and exec serialize.
        """
        if self._locks is None or args.access == "read":
            return contextlib.nullcontext()
        if args.writes:
            resolved = [
                str(resolve_workspace_path(self._root, w)) for w in args.writes
            ]
            return self._locks.hold_paths(resolved)
        scope = str(self._root.resolve()) if self._strict else str(cwd)
        return self._locks.hold_scope(scope)

    async def execute(self, args: BaseModel, ctx: ToolCallContext) -> ToolResult:
        assert isinstance(args, ExecArgs)
        if args.background:
            raise BadRequestError(
                "background=true is not yet supported; "
                "see exec_status companion (TBD in spec)"
            )
        cwd = resolve_workspace_path(self._root, args.workdir)
        if not cwd.exists():
            raise NotFoundError(f"workdir {args.workdir!r} not found")
        if not cwd.is_dir():
            raise BadRequestError(f"workdir {args.workdir!r} is not a directory")

        # A minimal explicit environment, never the server's (provider keys, database credentials): a short list plus
        # the template's.
        proc_env: dict[str, str] = _curated_subprocess_env()
        if self._env is not None:
            proc_env.update(self._env)
        # After the template's own, so the console always knows whose browser it shows.
        if may_have_a_browser(self._template):
            state = sign_in_file(self._root, self._template)
            proc_env |= await asyncio.to_thread(command_env, self._env or {}, state, ctx.session_id)
        # A non-privileged template's command is sandboxed with HOME moved, the flag read from the stored template at
        # spawn.
        confined = confinement_applies(self._template)
        argv: list[str] | None = None
        if confined:
            policy = current_policy()
            try:
                argv = confine(
                    args.command,
                    workspace_root=self._root,
                    policy=policy,
                    shell=True,
                    state_path=getattr(self._template, "state_path", ".state"),
                    env=proc_env,
                )
                # The per-workspace HOME and temp folder must exist before the
                # command runs: confined_env is pure by design.
                await asyncio.to_thread(prepare_workspace, self._root, policy)
            except ExecUnavailable as exc:
                # A host that cannot sandbox never runs the command unconfined; the refusal names the fix.
                raise BadRequestError(str(exc)) from exc
            proc_env = confined_env(proc_env, workspace_root=self._root, policy=policy)
        # Tier-B: hold the write lock for the whole subprocess lifetime so a
        # writing command serializes against same-scope tool writes / execs.
        async with self._exec_lock_ctx(args, cwd):
            # Its own session, so a timeout or cancel kills the whole group; the lock is released only after the kill.
            if confined:
                proc = await start_to_the_end(asyncio.create_subprocess_exec(
                    *argv,
                    cwd=str(cwd),
                    env=proc_env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    **command_session(),
                ))
            else:
                proc = await start_to_the_end(asyncio.create_subprocess_shell(
                    args.command,
                    cwd=str(cwd),
                    env=proc_env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    **command_session(),
                ))
            finished = False
            try:
                stdout, stderr, dropped = await asyncio.wait_for(
                    _communicate_capped(proc),
                    timeout=args.timeout_ms / 1000.0,
                )
                finished = True
            except TimeoutError as exc:
                raise BadRequestError(
                    f"command timed out after {args.timeout_ms}ms: {args.command!r}"
                ) from exc
            finally:
                # Any exit from the wait but the command finishing kills the group, even with the shell gone (a job may
                # hold the pipes).
                if not finished:
                    await kill_process_group(proc)

        rc = proc.returncode if proc.returncode is not None else -1
        out_text = stdout.decode("utf-8", errors="replace")
        err_text = stderr.decode("utf-8", errors="replace")
        body = f"{rc}\n{out_text}\n{err_text}"
        if dropped:
            body += (
                f"\n[output truncated: {dropped} bytes were omitted "
                "from the streams above]"
            )
        if args.check and rc != 0:
            raise BadRequestError(nonzero_exit_message(args.command, rc, out_text, err_text))
        # truncated=True tells the runtime the tool already bounded its
        # output, so it must not apply the outer 50 KiB truncation on top.
        return ToolResult(
            output=body,
            truncated=dropped > 0,
            metadata={
                "exit_code": rc,
                "command": args.command,
                "workdir": args.workdir,
            },
        )


_CHUNK = 64 * 1024

#: Per stream the first ``_HEAD_BYTES`` and last ``_TAIL_BYTES``, so one stream cannot starve the other's tail.
_HEAD_BYTES = 40 * 1024
_TAIL_BYTES = TOOL_RESULT_CAP_BYTES - _HEAD_BYTES


def _assemble_stream(head: bytes, tail: bytes, dropped: int) -> bytes:
    """Head + omitted-marker + tail for one stream; the plain stream when
    nothing was dropped."""
    if dropped == 0:
        # The whole stream fit its head and tail budgets.
        return head + tail
    return (
        head
        + b"\n[... "
        + str(dropped).encode("ascii")
        + b" bytes omitted ...]\n"
        + tail
    )


async def _communicate_capped(
    proc: asyncio.subprocess.Process,
) -> tuple[bytes, bytes, int]:
    """Drain both pipes to EOF, keeping per stream at most its head and tail; returns ``(stdout, stderr,
    dropped_bytes)``.

    Both are drained past the budgets, or the child blocks on a full pipe; the middle is counted and dropped, not
    buffered.
    """

    async def _drain(stream) -> tuple[bytes, bytes, int]:
        head = bytearray()
        tail = bytearray()
        dropped = 0
        while True:
            chunk = await stream.read(_CHUNK)
            if not chunk:
                break
            room = _HEAD_BYTES - len(head)
            if room > 0:
                head += chunk[:room]
                chunk = chunk[room:]
            if chunk:
                # Count only bytes actually discarded: the tail keeps its last _TAIL_BYTES.
                troom = _TAIL_BYTES - len(tail)
                if troom < len(chunk):
                    dropped += len(chunk) - troom
                tail += chunk
                del tail[:-_TAIL_BYTES]
        return bytes(head), bytes(tail), dropped

    out_task = asyncio.ensure_future(_drain(proc.stdout))
    err_task = asyncio.ensure_future(_drain(proc.stderr))
    try:
        await asyncio.gather(out_task, err_task)
        await proc.wait()
    finally:
        out_task.cancel()
        err_task.cancel()
    out_head, out_tail, out_dropped = out_task.result()
    err_head, err_tail, err_dropped = err_task.result()
    return (
        _assemble_stream(out_head, out_tail, out_dropped),
        _assemble_stream(err_head, err_tail, err_dropped),
        out_dropped + err_dropped,
    )


def nonzero_exit_message(command: str, rc: int, stdout: str, stderr: str) -> str:
    """A failure message with the tail of the output (stderr first, where a traceback lands), not just the exit code."""
    tail = (stderr.strip() or stdout.strip())[-800:]
    suffix = f"\n{tail}" if tail else ""
    return f"command exited {rc}: {command!r}{suffix}"


__all__ = ["Exec", "ExecArgs", "nonzero_exit_message"]
