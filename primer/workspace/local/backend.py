"""LocalWorkspaceBackend: workspaces backed by ordinary host folders, one under ``<root>/<workspace_id>/``.

It cannot enforce resource limits or a network mode (a startup warning) and installs no packages (init commands still
run). Every file source is resolved by :func:`primer.workspace.files.resolve_file_sources` before it is written.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import uuid
from pathlib import Path

from primer.common.process_group import command_session, kill_process_group, start_to_the_end
from primer.int.workspace import Workspace
from primer.model.except_ import (
    BadRequestError,
    NotFoundError,
    SubprocessTimeoutError,
    ValidationError,
)
from primer.model.workspace import (
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.workspace.base_backend import BaseWorkspaceBackend
from primer.workspace.files import FileResolvers, ResolvedFile
from primer.workspace.local import rooted
from primer.workspace.local.confine import (
    EXEC_UNAVAILABLE_FIX,
    ExecIsolation,
    confine,
    confinement_applies,
    confined_env,
    current_policy,
    discard_workspace_temp,
    prepare_workspace,
)
from primer.workspace.local.workspace import LocalWorkspace


logger = logging.getLogger(__name__)


def _generate_workspace_id() -> str:
    return f"ws-{uuid.uuid4().hex[:16]}"


class LocalWorkspaceBackend(BaseWorkspaceBackend):
    """:class:`WorkspaceProvider` backed by folders on disk; materialised workspaces are tracked in memory only."""

    def __init__(
        self,
        root: Path,
        *,
        subprocess_timeout_seconds: float = 120.0,
    ) -> None:
        super().__init__()
        self._root = Path(root)
        self._subprocess_timeout_seconds = subprocess_timeout_seconds
        self._workspaces: dict[str, LocalWorkspace] = {}

    @property
    def root(self) -> Path:
        return self._root

    def _one_segment(self, workspace_id: str) -> Path:
        """The join of the root and one segment, checked lexically only (no resolve, no link test).

        The root may itself be a link, so the parent is compared with the CONFIGURED root. Re-attach uses this alone, so
        a moved and linked workspace folder still loads; create adds the resolved containment and link checks.
        """
        joined = self._root / workspace_id
        if joined.parent != self._root or workspace_id in (".", ".."):
            logger.warning(
                "refusing workspace id %r: not exactly one segment under the root %s",
                workspace_id, self._root,
            )
            raise ValidationError(
                f"workspace id {workspace_id!r} escapes the workspace root"
            )
        return joined

    def _refuse_escaping(self, workspace_id: str) -> Path:
        """Create's check on top of :meth:`_one_segment`: resolved containment and no linked id.

        The UNRESOLVED join is returned, so rollback and destroy see the link and refuse it. A bad name or a looping
        link is a validation error; refusals carry no host paths (they go to the log).
        """
        root = self._root.resolve()
        joined = self._one_segment(workspace_id)
        try:
            resolved = joined.resolve()
            linked = joined.is_symlink()
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning(
                "could not check workspace id %r under root %s: %s",
                workspace_id, root, exc,
            )
            raise ValidationError(
                f"workspace id {workspace_id!r} could not be resolved under the workspace root"
            ) from exc
        if resolved == root or not resolved.is_relative_to(root):
            logger.warning(
                "refusing workspace id %r: escapes the workspace root %s (would land at %s)",
                workspace_id, root, resolved,
            )
            raise ValidationError(
                f"workspace id {workspace_id!r} escapes the workspace root"
            )
        if linked:
            logger.warning(
                "refusing workspace id %r: %s is a symbolic link (target %s)",
                workspace_id, joined, resolved,
            )
            raise ValidationError(
                f"workspace id {workspace_id!r} is a symbolic link under the workspace root"
            )
        return joined

    async def initialize(self) -> None:
        await asyncio.to_thread(self._root.mkdir, parents=True, exist_ok=True)
        self._initialised = True

    async def aclose(self) -> None:
        async with self._lock:
            for ws in list(self._workspaces.values()):
                try:
                    await ws.aclose()
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "LocalWorkspaceBackend: aclose on workspace failed",
                        extra={"workspace_id": ws.id, "error": str(exc)},
                    )
            self._workspaces.clear()
            self._initialised = False

    async def create(
        self,
        template: WorkspaceTemplate,
        *,
        overrides: WorkspaceTemplateOverrides | None = None,
        workspace_id: str | None = None,
        resolvers: FileResolvers | None = None,
    ) -> Workspace:
        if not self._initialised:
            await self.initialize()

        # Warn on capabilities we cannot enforce; do NOT fail.
        _warn_unenforced(template)

        # Merge template + overrides (merge-then-extend semantics).
        merged = self.merge_overrides(template, overrides)
        env_str = merged.env_unwrapped()

        # A host that cannot sandbox refuses a non-privileged template's init commands before anything is materialised.
        if (
            merged.init_commands
            and confinement_applies(template)
            and current_policy().level is ExecIsolation.UNAVAILABLE
        ):
            raise BadRequestError(EXEC_UNAVAILABLE_FIX)

        # The caller's id is used when given, so the row id and the folder agree and a re-attach finds it.
        workspace_id = workspace_id or _generate_workspace_id()
        ws_root = self._refuse_escaping(workspace_id)
        # A folder left by an earlier install is adopted (the row is authoritative); a failed create removes only a
        # folder it made.
        made_root = await asyncio.to_thread(_make_dir, ws_root)

        try:
            # Every file source is resolved first; the backend just writes the bytes.
            await self.materialize_files_on_backend(
                merged.files,
                lambda rf: self._materialise_resolved_file(ws_root, rf),
                resolvers=resolvers,
            )
            if merged.init_commands and confinement_applies(template):
                # The state repo is there before a command runs, so a command only meets it protected.
                await LocalWorkspace.open_state(
                    workspace_id=workspace_id,
                    root=Path(os.path.realpath(ws_root)),
                    template=template,
                    subprocess_timeout_seconds=self._subprocess_timeout_seconds,
                )
            for cmd in merged.init_commands:
                await self._run_init_command(Path(os.path.realpath(ws_root)), cmd, env_str, template=template)
            ws = await LocalWorkspace.materialise(
                workspace_id=workspace_id,
                root=ws_root,
                template=template,
                env=env_str,
                subprocess_timeout_seconds=self._subprocess_timeout_seconds,
            )
        except Exception:
            # Roll back the partially-built workspace directory so a
            # retry sees a clean root; an adopted one keeps its files.
            if made_root:
                await asyncio.to_thread(discard_workspace_temp, ws_root)
                try:
                    await asyncio.to_thread(shutil.rmtree, ws_root)
                except Exception:  # noqa: BLE001
                    pass
            raise

        async with self._lock:
            self._workspaces[workspace_id] = ws
        return ws

    async def _reattach(
        self,
        workspace_id: str,
        template: WorkspaceTemplate | None,
    ) -> Workspace | None:
        """Rebuild a :class:`LocalWorkspace` from disk after a cache miss; ``None`` without the template (paths and
        env).

        The id is checked lexically only (:meth:`_one_segment`), so a linked workspace folder still loads.
        """
        if not self._initialised:
            await self.initialize()
        ws_root = self._one_segment(workspace_id)
        if not await asyncio.to_thread(ws_root.is_dir):
            return None
        if template is None:
            logger.warning(
                "LocalWorkspaceBackend.get: workspace %s exists on disk "
                "but no template was provided; re-attach skipped",
                workspace_id,
            )
            return None
        env_str = {k: v.get_secret_value() for k, v in template.env.items()}
        try:
            ws = await LocalWorkspace.materialise(
                workspace_id=workspace_id,
                root=ws_root,
                template=template,
                env=env_str,
                subprocess_timeout_seconds=self._subprocess_timeout_seconds,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "LocalWorkspaceBackend.get: re-attach failed for %s: %s",
                workspace_id, exc,
            )
            return None
        async with self._lock:
            # Re-check after the lock: a concurrent caller may have
            # materialised the same workspace while we were rebuilding.
            existing = self._workspaces.get(workspace_id)
            if existing is not None:
                # Drop our rebuild; the existing handle wins.
                try:
                    await ws.aclose()
                except Exception:  # noqa: BLE001
                    pass
                return existing
            self._workspaces[workspace_id] = ws
        logger.info(
            "LocalWorkspaceBackend: re-attached workspace %s from disk",
            workspace_id,
        )
        return ws

    async def list(self) -> list[str]:
        return list(self._workspaces)

    async def destroy(self, workspace_id: str) -> None:
        async with self._lock:
            ws = self._workspaces.pop(workspace_id, None)
        if ws is None:
            await self._destroy_uncached(workspace_id)
            return
        try:
            # The workspace is going away, so the sessions on it end with it; a plain aclose() only releases the handle.
            await ws.end_all_sessions()
            await ws.aclose()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "LocalWorkspaceBackend: aclose on destroy failed",
                extra={"workspace_id": workspace_id, "error": str(exc)},
            )
        await asyncio.to_thread(discard_workspace_temp, ws.root)
        await asyncio.to_thread(shutil.rmtree, ws.root, ignore_errors=True)

    async def _destroy_uncached(self, workspace_id: str) -> None:
        """Remove the folder of a workspace this process never materialised, or a re-create of the id would adopt its
        state.

        The id gets create's check, so a link or an escape is never followed; ``NotFoundError`` when nothing is there.
        """
        try:
            ws_root = self._refuse_escaping(workspace_id)
        except ValidationError:
            ws_root = None
        if ws_root is None or not await asyncio.to_thread(ws_root.is_dir):
            raise NotFoundError(f"workspace {workspace_id!r} not found")
        await asyncio.to_thread(discard_workspace_temp, ws_root)
        await asyncio.to_thread(shutil.rmtree, ws_root, ignore_errors=True)

    # ---- internals ------------------------------------------------------

    async def _materialise_resolved_file(
        self, ws_root: Path, rf: ResolvedFile,
    ) -> None:
        if "\x00" in rf.path:
            raise BadRequestError(f"file path contains null byte: {rf.path!r}")
        # Defensive: keep writes inside ws_root.
        try:
            target = rooted.contained(ws_root, rf.path)
        except rooted.Refused as exc:
            raise BadRequestError(
                f"file path resolves outside workspace: {rf.path!r}"
            ) from exc
        mode = None
        if rf.mode is not None:
            try:
                mode = int(rf.mode, 8)
            except ValueError:
                pass  # Mode application is best-effort on local backend.
        await asyncio.to_thread(rooted.write, ws_root, target, rf.content, mode=mode)

    async def _run_init_command(
        self,
        ws_root: Path,
        command: str,
        env: dict[str, str],
        template: WorkspaceTemplate | None = None,
    ) -> None:
        # As the Exec tool: only the safelisted parent variables plus the template's env, never the server's
        # (credentials).
        from primer.workspace.local.tools.exec_ import _curated_subprocess_env
        proc_env = _curated_subprocess_env()
        if env:
            proc_env.update(env)
        # A non-privileged template's init command runs in the sandbox, the flag read from the stored template at spawn
        # time.
        if confinement_applies(template):
            policy = current_policy()
            argv = confine(
                command,
                workspace_root=ws_root,
                policy=policy,
                shell=True,
                state_path=getattr(template, "state_path", ".state"),
                env=proc_env,
            )
            # The per-workspace HOME and temp folder must exist before the
            # command runs: confined_env is pure by design.
            await asyncio.to_thread(prepare_workspace, ws_root, policy)
            proc_env = confined_env(proc_env, workspace_root=ws_root, policy=policy)
            proc = await start_to_the_end(asyncio.create_subprocess_exec(
                *argv,
                cwd=str(ws_root),
                env=proc_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **command_session(),
            ))
        else:
            proc = await start_to_the_end(asyncio.create_subprocess_shell(
                command,
                cwd=str(ws_root),
                env=proc_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **command_session(),
            ))
        finished = False
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=self._subprocess_timeout_seconds,
            )
            finished = True
        except TimeoutError as exc:
            raise SubprocessTimeoutError(
                f"init_command timed out after "
                f"{self._subprocess_timeout_seconds}s: {command!r}"
            ) from exc
        finally:
            # On a timeout, a cancel or any failure, kill the whole group; a job a finished command left behind is left
            # alone.
            if not finished:
                await kill_process_group(proc)
        if proc.returncode != 0:
            raise BadRequestError(
                f"init command failed (rc={proc.returncode}): {command!r}\n"
                f"stderr: {stderr.decode('utf-8', errors='replace').strip()}"
            )
        del stdout  # success path does not surface stdout


def _make_dir(path: Path) -> bool:
    """``mkdir -p`` that says whether it made *path* (False: the directory was already there)."""
    try:
        path.mkdir(parents=True)
    except FileExistsError:
        if not path.is_dir():
            raise
        return False
    return True


def _warn_unenforced(template: WorkspaceTemplate) -> None:
    """Emit warnings for template features the local backend cannot enforce."""
    r = template.resources
    if (
        r.cpu_cores is not None
        or r.memory_bytes is not None
        or r.disk_bytes is not None
    ):
        logger.warning(
            "LocalWorkspaceBackend does not enforce resource limits"
        )
    if r.network != "egress":
        logger.warning(
            "LocalWorkspaceBackend does not enforce network mode",
            extra={"network": r.network},
        )


__all__ = ["LocalWorkspaceBackend"]
