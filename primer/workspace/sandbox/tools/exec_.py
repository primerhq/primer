"""``exec`` for the sandbox backend.

Module name is ``exec_`` (trailing underscore) because ``exec`` is a
Python builtin. The tool's ``id`` is still ``"exec"``.
"""

from __future__ import annotations

from typing import ClassVar

from pydantic import BaseModel

from primer.int.sandbox import Sandbox
from primer.model.except_ import BadRequestError
from primer.workspace.local.tools.exec_ import ExecArgs, nonzero_exit_message
from primer.workspace.sandbox.tools._common import resolve_sandbox_path
from primer.workspace.tool import ToolCallContext, ToolResult, WorkspaceTool


class SandboxExec(WorkspaceTool):
    """Run a shell command via the sandbox.

    Output: ``<exit code>\\n<stdout>\\n<stderr>``. On timeout, kills the
    process and raises :class:`BadRequestError`. ``ctx.abort`` is wired
    through to the underlying :meth:`Sandbox.exec`.
    """

    self_bounded: ClassVar[bool] = True  # the runtime client keeps only a head and tail of each stream

    id: ClassVar[str] = "exec"

    def __init__(self, sandbox: Sandbox, *, workspace_root: str) -> None:
        self._sandbox = sandbox
        self._root = workspace_root

    def parameters(self) -> type[BaseModel]:
        return ExecArgs

    async def execute(
        self, args: BaseModel, ctx: ToolCallContext,
    ) -> ToolResult:
        assert isinstance(args, ExecArgs)
        if args.background:
            raise BadRequestError(
                "background=true is not yet supported"
            )
        cwd_abs = resolve_sandbox_path(self._root, args.workdir)
        try:
            result = await self._sandbox.exec(
                args.command,
                workdir=cwd_abs,
                timeout_seconds=args.timeout_ms / 1000.0,
                abort=ctx.abort,
                access=args.access,
                writes=args.writes,
            )
        except TimeoutError as exc:
            raise BadRequestError(
                f"command timed out after {args.timeout_ms}ms: "
                f"{args.command!r}"
            ) from exc
        body = f"{result.exit_code}\n{result.stdout}\n{result.stderr}"
        # Without `check`, a command that fails still produces a SUCCESSFUL tool
        # call, so the graph node wrapping it records status=completed, error=None.
        # A run whose script raised is then indistinguishable from one that
        # succeeded, and the only trace is an exit code buried at the head of the
        # output text.
        if args.check and result.exit_code != 0:
            raise BadRequestError(
                nonzero_exit_message(
                    args.command, result.exit_code, result.stdout, result.stderr
                )
            )
        return ToolResult(
            output=body,
            metadata={
                "exit_code": result.exit_code,
                "command": args.command,
                "workdir": args.workdir,
            },
        )


__all__ = ["SandboxExec"]
