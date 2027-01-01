"""A browser inside a container or a pod, reached through the runtime; :class:`SandboxWorkspace` mixes this in.

A remote folder workspace shows no browser yet.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from primer.workspace.browser import EMPTY_STATE, SIGN_INS
from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeOpError
from primer.workspace.sandbox.tools import SandboxExec

if TYPE_CHECKING:
    from primer.int.sandbox import Sandbox
    from primer.model.workspace import WorkspaceTemplate
    from primer.workspace.browser_link import BrowserLink

_WITH_BROWSER = ("container", "kubernetes")


def _state_file(workspace_root: str, template: WorkspaceTemplate) -> str:
    return f"{workspace_root.rstrip('/')}/{template.tmp_path}/{SIGN_INS}"


def exec_tool(sandbox: Sandbox, workspace_root: str, template: WorkspaceTemplate, kind: str) -> SandboxExec:
    """The ``exec`` tool, which names the session's browser to the runtime where one can be shown."""
    state = _state_file(workspace_root, template) if kind in _WITH_BROWSER else None
    return SandboxExec(sandbox, workspace_root=workspace_root, browser_state=state)


class SandboxBrowser:
    """The browser methods of a workspace over ``_sandbox``, ``_template``, ``_workspace_root`` and ``_backend_kind``."""

    @property
    def connected(self) -> bool:
        return bool(getattr(self._sandbox, "connected", True))

    async def browser_answers(self, session_id: str) -> bool:
        ask = getattr(self._sandbox, "browser_answers", None)
        return self._backend_kind in _WITH_BROWSER and ask is not None and await ask(session_id)

    async def open_browser(self, session_id: str) -> BrowserLink | None:
        open_there = getattr(self._sandbox, "open_browser", None)
        if self._backend_kind not in _WITH_BROWSER or open_there is None:
            return None
        return await open_there(session_id)

    def sign_in_path(self) -> str:
        return _state_file(self._workspace_root, self._template)

    async def clear_sign_ins(self) -> None:
        try:
            await self._sandbox.write_file(self.sign_in_path(), EMPTY_STATE.encode(), mode=0o600)
        except RuntimeOpError as exc:
            raise OSError(exc.message) from exc

    async def protect_sign_ins(self) -> None:
        # ``access="read"`` takes no lock: the agent may have resumed, and its command holds the write lock.
        try:
            done = await self._sandbox.exec(
                ["chmod", "600", self.sign_in_path()], workdir=self._workspace_root, timeout_seconds=10, access="read",
            )
        except RuntimeOpError as exc:
            raise OSError(exc.message) from exc
        if done.exit_code != 0:
            raise OSError("the sign-in file could not be made private")


__all__ = ["SandboxBrowser", "exec_tool"]
