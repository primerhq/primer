"""``exec`` for the sandbox backend (module ``exec_`` because ``exec`` is a builtin)."""

from __future__ import annotations

from typing import ClassVar

from pydantic import BaseModel

from primer.int.sandbox import Sandbox
from primer.model.except_ import BadRequestError
from primer.workspace.local.tools.exec_ import ExecArgs, nonzero_exit_message
from primer.workspace.sandbox.tools._common import resolve_sandbox_path
from primer.workspace.tool import ToolCallContext, ToolResult, WorkspaceTool


class SandboxExec(WorkspaceTool):
    """Run a shell command via the sandbox; a timeout kills it (``BadRequestError``) and ``ctx.abort`` reaches the
    exec.
    """

    self_bounded: ClassVar[bool] = True  # the runtime client keeps only a head and tail of each stream

    id: ClassVar[str] = "exec"

    def __init__(self, sandbox: Sandbox, *, workspace_root: str, browser_state: str | None = None) -> None:
        self._sandbox = sandbox
        self._root = workspace_root
        self._browser_state = browser_state     # the sign-in file; None where no browser can be shown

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
        browser: dict[str, str] = {}
        if self._browser_state is not None and getattr(self._sandbox, "speaks_browser", False):
            browser = {"browser_session": ctx.session_id, "browser_state": self._browser_state}
        try:
            result = await self._sandbox.exec(
                args.command,
                workdir=cwd_abs,
                timeout_seconds=args.timeout_ms / 1000.0,
                abort=ctx.abort,
                access=args.access,
                writes=args.writes,
                **browser,
            )
        except TimeoutError as exc:
            raise BadRequestError(
                f"command timed out after {args.timeout_ms}ms: "
                f"{args.command!r}"
            ) from exc
        body = f"{result.exit_code}\n{result.stdout}\n{result.stderr}"
        # Without `check`, a failing command is a SUCCESSFUL tool call, and the graph node records status=completed.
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
