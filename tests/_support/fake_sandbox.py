"""An in-process :class:`Sandbox` for tests, backed by a host folder (``/workspace/...`` maps into it)."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import stat as _stat_mod
import tarfile
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

from primer.int.sandbox import (
    ExecResult,
    FileStat,
    Sandbox,
    SandboxInspectInfo,
)
from primer.workspace._locks import WorkspaceLockTable
from primer.workspace.runtime.protocol import ErrorCode
from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeOpError


_TAR_CHUNK_BYTES = 64 * 1024
# Mirrors the runtime's per-line match bound (primer_runtime.ops._SEARCH_LINE_TIMEOUT_S)
# and its default output cap (the grep tool sends both explicitly).
_SEARCH_LINE_TIMEOUT_S = 2.0
_SEARCH_MAX_OUTPUT_BYTES_DEFAULT = 4 << 20
#: A NUL in the first 1024 bytes marks a binary file, which a search skips (the runtime and both read and grep tools
#: agree).
_BINARY_SNIFF_BYTES = 1024
#: Per-file errors that mean "unreadable entry", not "the runtime failed": the runtime's search skips the file and only
#: an op-level failure propagates (the grep tool's _UNREADABLE is the same set).
_UNREADABLE = frozenset({ErrorCode.ENOENT, ErrorCode.EACCES, ErrorCode.EISDIR, ErrorCode.ENOTDIR})


def _strip_leading_slash(path: str) -> str:
    """Convert ``/foo/bar`` to ``foo/bar``; leave relative paths alone."""
    return path.lstrip("/")


def _find_posix_shell() -> str | None:
    """A POSIX shell for shell-string commands (git-bash on Windows), or ``None`` for the OS default."""
    if os.name != "nt":
        # POSIX systems: just use ``sh`` via shell=True semantics.
        return None
    # Windows: prefer bash from git-for-windows.
    for candidate in ("bash", "bash.exe"):
        path = shutil.which(candidate)
        if path is not None:
            return path
    for candidate in ("sh.exe", "sh"):
        path = shutil.which(candidate)
        if path is not None:
            return path
    return None


_POSIX_SHELL = _find_posix_shell()


def _parse_trailers(message: str) -> dict[str, str]:
    """``Key: Value`` trailer lines of a commit message, in the runtime's flat shape."""
    trailers: dict[str, str] = {}
    for line in message.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if key and value:
            trailers[key] = value
    return trailers


class FakeSandbox(Sandbox):
    """An in-process Sandbox for tests of the sandbox tools, state and cache; production code must not depend on it.

    It is state-capable (stub state ops), so :meth:`SandboxStateRepo.initialize` runs no git on host paths.
    """

    #: At least "1.1", so _require_state_ops() accepts this sandbox.
    protocol_version: str = "1.1"

    def __init__(self, root: Path, *, sandbox_id: str = "fake") -> None:
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)
        self._id = sandbox_id
        self._stopped = False
        self._started_at = datetime.now(tz=timezone.utc)
        # Mirrors the runtime's advisory write-lock table so unit tests can
        # observe same-workdir write-exec serialization without a container.
        self._locks = WorkspaceLockTable()
        # In-memory state store: path -> bytes.  Used by the stub state ops.
        self._state_files: dict[str, bytes] = {}
        self._state_commits: list[dict] = []

    @property
    def id(self) -> str:
        return self._id

    async def ping(self) -> bool:
        return True

    def _host_path(self, sandbox_path: str) -> Path:
        """Map ``/workspace/foo`` and friends to ``<root>/foo``."""
        rel = _strip_leading_slash(sandbox_path)
        # Strip the leading "workspace/" so the agent's view of /workspace
        # maps onto the tempdir root.
        if rel == "workspace":
            return self._root
        if rel.startswith("workspace/"):
            rel = rel[len("workspace/"):]
        if not rel:
            return self._root
        return (self._root / rel)

    async def exec(
        self,
        command,
        *,
        workdir: str = "/workspace",
        env: dict[str, str] | None = None,
        timeout_seconds: float | None = None,
        stdin: bytes | None = None,
        abort: asyncio.Event | None = None,
        access: str = "write",
        writes: list[str] | None = None,
    ) -> ExecResult:
        cwd = self._host_path(workdir)
        if access == "read":
            lock_ctx = nullcontext()
        elif writes:
            lock_ctx = self._locks.hold_paths(
                [str(self._host_path(w)) for w in writes]
            )
        else:
            lock_ctx = self._locks.hold_scope(str(cwd))
        async with lock_ctx:
            return await self._exec_unlocked(
                command,
                cwd=cwd,
                env=None if env is None else {**os.environ, **env},     # laid over, as the runtime does
                timeout_seconds=timeout_seconds,
                stdin=stdin,
                abort=abort,
            )

    async def _exec_unlocked(
        self,
        command,
        *,
        cwd: Path,
        env: dict[str, str] | None,
        timeout_seconds: float | None,
        stdin: bytes | None,
        abort: asyncio.Event | None,
    ) -> ExecResult:
        if self._stopped:
            raise RuntimeError("sandbox is stopped")
        await asyncio.to_thread(cwd.mkdir, parents=True, exist_ok=True)
        start = time.perf_counter()

        if isinstance(command, list):
            proc = await asyncio.create_subprocess_exec(
                *command, cwd=str(cwd), env=env,
                stdin=asyncio.subprocess.PIPE if stdin is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        elif _POSIX_SHELL is not None:
            # Force a POSIX shell so test scripts written for real
            # (Linux-container) sandboxes behave the same way locally.
            proc = await asyncio.create_subprocess_exec(
                _POSIX_SHELL, "-c", command, cwd=str(cwd), env=env,
                stdin=asyncio.subprocess.PIPE if stdin is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        else:
            proc = await asyncio.create_subprocess_shell(
                command, cwd=str(cwd), env=env,
                stdin=asyncio.subprocess.PIPE if stdin is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

        async def _abort_waiter() -> None:
            if abort is None:
                return
            await abort.wait()
            try:
                proc.kill()
            except ProcessLookupError:
                pass

        abort_task = asyncio.create_task(_abort_waiter()) if abort else None
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=stdin), timeout=timeout_seconds,
            )
        except TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            raise
        finally:
            if abort_task is not None:
                abort_task.cancel()

        return ExecResult(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
            duration_seconds=time.perf_counter() - start,
        )

    async def read_file(self, path: str) -> bytes:
        target = self._host_path(path)
        return await asyncio.to_thread(target.read_bytes)

    async def read_file_range(self, path: str, offset: int, limit: int) -> bytes:
        """The ``[offset, offset + limit)`` bytes of *path*; ``FileNotFoundError`` when it is missing."""
        target = self._host_path(path)

        def _read() -> bytes:
            with target.open("rb") as fh:
                if offset:
                    fh.seek(offset)
                return fh.read(limit)

        return await asyncio.to_thread(_read)

    async def walk(
        self,
        path: str,
        *,
        max_entries: int = 25000,
        timeout_s: float = 30.0,
    ) -> tuple[list[dict], bool]:
        """One recursive walk of *path*, shaped as the runtime's ``walk`` (protocol 1.8).

        Paths relative to *path*; files and folders both count against *max_entries*; links are reported, never
        followed; a folder that vanishes is skipped; *timeout_s* stops the walk (``truncated``). No ``glob`` filter
        (:meth:`search` has it).
        """
        root = self._host_path(path)
        if not await asyncio.to_thread(root.is_dir):
            raise FileNotFoundError(f"not a directory: {path!r}")

        def _do_walk() -> tuple[list[dict], bool]:
            # Breadth-first, each directory's children name-sorted, and a cap stops the WHOLE
            # walk: the same order and caps as the runtime's walk op.
            entries: list[dict] = []
            truncated = False
            deadline = time.monotonic() + timeout_s
            queue: deque[tuple[Path, str]] = deque([(root, "")])
            while queue and not truncated:
                directory, rel_prefix = queue.popleft()
                if time.monotonic() > deadline:
                    truncated = True
                    break
                try:
                    children = sorted(directory.iterdir(), key=lambda p: p.name)
                except OSError:
                    continue  # raced with a delete, as the runtime's walk skips it
                for child in children:
                    if time.monotonic() > deadline:
                        truncated = True
                        break
                    rel = f"{rel_prefix}/{child.name}" if rel_prefix else child.name
                    try:
                        st = child.lstat()  # a symlinked dir is a non-directory entry, as the runtime's walk does
                    except OSError:
                        continue
                    is_dir = _stat_mod.S_ISDIR(st.st_mode)
                    if is_dir:
                        queue.append((child, rel))
                    entries.append(
                        {
                            "path": rel,
                            "is_dir": is_dir,
                            "size": 0 if is_dir else int(st.st_size),
                            "mtime": float(st.st_mtime),
                        }
                    )
                    if len(entries) >= max_entries:
                        truncated = True
                        break
            return entries, truncated

        return await asyncio.to_thread(_do_walk)

    async def search(
        self,
        path: str,
        pattern: str,
        *,
        glob: str | None = None,
        output_mode: str = "files_with_matches",
        context: int = 0,
        multiline: bool = False,
        case_insensitive: bool = False,
        skip: tuple[str, ...] = (),
        max_files: int = 2000,
        max_file_bytes: int = 1 << 20,
        max_matches: int = 5000,
        head_limit: int | None = None,
        max_output_bytes: int | None = None,
        timeout_s: float = 30.0,
    ) -> dict:
        """The runtime's ``search`` op (protocol 1.8) on the host: same walk, caps, stop reasons, line shapes and
        answer.

        Files only, breadth-first and name-sorted, ``glob`` applied BEFORE the file cap counts; paths relative to the
        WORKSPACE root. The pattern runs with ``regex`` under a per-line timeout with the GIL released.
        """
        import regex

        from primer.workspace.local.tools.grep import glob_matches

        root = self._host_path(path)
        exists = await asyncio.to_thread(root.is_dir) or await asyncio.to_thread(root.is_file)
        if not exists:
            raise FileNotFoundError(f"no such file or directory: {path!r}")

        flags = 0
        if case_insensitive:
            flags |= regex.IGNORECASE
        if multiline:
            flags |= regex.DOTALL | regex.MULTILINE
        try:
            rx = regex.compile(pattern, flags)
        except (regex.error, OverflowError, RecursionError, MemoryError) as exc:
            raise ValueError(f"pattern does not compile: {exc}") from None

        if max_output_bytes is None:
            max_output_bytes = _SEARCH_MAX_OUTPUT_BYTES_DEFAULT

        # Output paths and the reserved-tree skip are relative to the WORKSPACE, not to *path*.
        try:
            base_rel = root.relative_to(self._root).as_posix()
        except ValueError:
            base_rel = ""
        if base_rel == ".":
            base_rel = ""

        deadline = time.monotonic() + timeout_s
        reasons: list[str] = []

        def note(reason: str) -> None:
            if reason not in reasons:
                reasons.append(reason)

        def _do_walk() -> list[str]:
            candidates: list[str]
            if root.is_dir():
                # The runtime's order: files only, breadth-first, name-sorted, reserved trees skipped, glob before the
                # cap.
                candidates = []
                cap_pending = False
                queue: deque[tuple[Path, str]] = deque([(root, "")])
                while queue and not cap_pending and time.monotonic() <= deadline:
                    directory, rel_prefix = queue.popleft()
                    try:
                        children = sorted(directory.iterdir(), key=lambda p: p.name)
                    except OSError:
                        continue  # raced with a delete, as the runtime's walk skips it
                    for index, child in enumerate(children):
                        if time.monotonic() > deadline:
                            note("time_cap")
                            queue.clear()
                            break
                        rel = f"{rel_prefix}/{child.name}" if rel_prefix else child.name
                        if skip:
                            ws_rel = f"{base_rel}/{rel}" if base_rel else rel
                            if any(ws_rel == s or ws_rel.startswith(s + "/") for s in skip):
                                continue
                        try:
                            st = child.lstat()
                        except OSError:
                            continue
                        if _stat_mod.S_ISDIR(st.st_mode):
                            queue.append((child, rel))
                            continue
                        if not _stat_mod.S_ISREG(st.st_mode):
                            continue  # a symlinked file or FIFO: the runtime's walk skips it
                        if glob is not None and not glob_matches(rel, glob):
                            continue  # the filter runs before the cap counts
                        candidates.append(rel)
                        if len(candidates) >= max_files:
                            cap_pending = (
                                index + 1 < len(children) or bool(queue)
                            )
                            break
                if cap_pending:
                    # The cap left files unvisited: one was actually dropped.
                    # A tree of exactly max_files is not cut, so no flag.
                    note("file_cap")
            else:
                # A file target is a one-file search, as in the runtime.
                if glob is not None and not glob_matches(root.name, glob):
                    candidates = []
                else:
                    candidates = [""]
            return candidates

        candidates = await asyncio.to_thread(_do_walk)

        async def _do_match() -> dict:
            # File reads go through the sandbox read hook (a subclass can simulate a per-file failure); only the walk is
            # off the loop.
            out_lines: list[str] = []
            out_bytes = 0
            lines_cut = False
            match_count = 0
            file_count = 0
            skipped_large = 0
            halt = False

            def emit(line: str) -> None:
                nonlocal out_bytes, lines_cut
                if lines_cut:
                    return
                if head_limit is not None and len(out_lines) >= head_limit:
                    lines_cut = True
                    return
                size = len(line.encode("utf-8", errors="replace")) + 1
                if out_bytes + size > max_output_bytes:
                    lines_cut = True
                    note("output_cap")
                    return
                out_lines.append(line)
                out_bytes += size

            def one_search_timeout() -> float:
                return min(_SEARCH_LINE_TIMEOUT_S, max(deadline - time.monotonic(), 0.001))

            for rel in candidates:
                if halt:
                    break
                if time.monotonic() > deadline:
                    note("time_cap")
                    break
                rel_out = f"{base_rel}/{rel}" if base_rel and rel else (rel or base_rel)
                host_path = root if rel == "" else root / rel
                try:
                    fd = os.open(
                        host_path,
                        os.O_RDONLY
                        | os.O_NOFOLLOW
                        | os.O_NONBLOCK
                        | getattr(os, "O_CLOEXEC", 0),
                    )
                except OSError:
                    continue  # a symlink swapped in, or a file gone: skip, as the runtime does
                try:
                    st = os.fstat(fd)
                    if not _stat_mod.S_ISREG(st.st_mode):
                        continue  # a FIFO or device swapped in after the walk: never read it
                    if st.st_size > max_file_bytes:
                        skipped_large += 1
                        note("size_cap")
                        continue  # skip this file, keep searching the rest
                finally:
                    os.close(fd)
                # Read through the hook, not the host: the runtime skips an unreadable entry and raises for any other
                # failure.
                sandbox_path = path if rel == "" else f"{path}/{rel}"
                try:
                    body = await self.read_file(sandbox_path)
                except OSError:
                    continue  # gone between the walk and the read: skip, as the runtime does
                except RuntimeOpError as exc:
                    if exc.code not in _UNREADABLE:
                        raise  # a runtime failure: the search op never swallows it
                    continue
                if b"\x00" in body[:_BINARY_SNIFF_BYTES]:
                    continue  # a binary file: the runtime's _read_capped answers None and the op skips it
                text = body.decode("utf-8", errors="replace")

                if multiline:
                    matches: list = []
                    try:
                        for m in rx.finditer(text, timeout=one_search_timeout(), concurrent=True):
                            matches.append(m)
                            if match_count + len(matches) >= max_matches:
                                break
                    except TimeoutError:
                        note("time_cap" if time.monotonic() > deadline else "regex_timeout")
                        halt = True
                    if match_count + len(matches) >= max_matches:
                        note("match_cap")
                        halt = True
                    if not matches:
                        continue
                    if output_mode == "files_with_matches":
                        emit(rel_out)
                    elif output_mode == "count":
                        emit(f"{rel_out}:{len(matches)}")
                    else:
                        for m in matches:
                            emit(f"{rel_out}::{m.group(0).replace(chr(10), chr(92) + 'n')}")
                    match_count += len(matches)
                    file_count += 1
                    continue

                all_lines = text.splitlines()
                hits: list[int] = []
                for index, line in enumerate(all_lines):
                    if time.monotonic() > deadline:
                        note("time_cap")
                        halt = True
                        break
                    try:
                        found = (
                            rx.search(line, timeout=one_search_timeout(), concurrent=True)
                            is not None
                        )
                    except TimeoutError:
                        note("time_cap" if time.monotonic() > deadline else "regex_timeout")
                        halt = True
                        break
                    if found:
                        hits.append(index)
                        if match_count + len(hits) >= max_matches:
                            note("match_cap")
                            halt = True
                            break
                if not hits:
                    continue
                match_count += len(hits)
                file_count += 1
                if output_mode == "files_with_matches":
                    emit(rel_out)
                elif output_mode == "count":
                    emit(f"{rel_out}:{len(hits)}")
                else:
                    emitted: set[int] = set()
                    for index in hits:
                        start = max(0, index - context)
                        end = min(len(all_lines), index + 1 + context)
                        for i in range(start, end):
                            if i in emitted:
                                continue
                            emitted.add(i)
                            emit(f"{rel_out}:{i + 1}:{all_lines[i]}")

            return {
                "lines": out_lines,
                "match_count": match_count,
                "file_count": file_count,
                "truncated": bool(reasons) or lines_cut,
                "stop_reason": reasons[0] if reasons else None,
                "stop_reasons": reasons,
                "skipped_large": skipped_large,
            }

        return await _do_match()

    async def write_file_cas(
        self,
        path: str,
        expected: bytes,
        content: bytes,
        *,
        mode: int | None = None,
    ) -> bool:
        """Compare-and-swap write, as the runtime's ``write_file_cas``: written only when the current bytes equal
        *expected*.

        Under the path's write lock; a mismatch returns False, a missing file raises ``FileNotFoundError``.
        """
        target = self._host_path(path)

        def _cas() -> bool:
            current = target.read_bytes()
            if current != expected:
                return False
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            if mode is not None:
                try:
                    target.chmod(mode)
                except (OSError, NotImplementedError):
                    pass
            return True

        async with self._locks.hold_write(str(target.parent), str(target)):
            return await asyncio.to_thread(_cas)

    async def write_file(
        self, path: str, content: bytes, *, mode: int | None = None,
    ) -> None:
        target = self._host_path(path)
        async with self._locks.hold_write(str(target.parent), str(target)):
            await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(target.write_bytes, content)
            if mode is not None:
                try:
                    await asyncio.to_thread(target.chmod, mode)
                except (OSError, NotImplementedError):
                    pass

    async def append_file(self, path: str, content: bytes) -> None:
        """Atomically append ``content`` to ``path`` (fast O_APPEND path)."""
        target = self._host_path(path)

        def _append() -> None:
            with target.open("ab") as fh:
                fh.write(content)

        async with self._locks.hold_write(str(target.parent), str(target)):
            await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(_append)

    async def make_dir(self, path: str) -> None:
        target = self._host_path(path)
        await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)

    async def list_dir(self, path: str) -> list[FileStat]:
        host = self._host_path(path)
        if not await asyncio.to_thread(host.is_dir):
            return []
        entries = await asyncio.to_thread(
            lambda: sorted(host.iterdir(), key=lambda p: p.name)
        )
        return [self._stat_from_path(entry, host) for entry in entries]

    async def stat(self, path: str) -> FileStat | None:
        host = self._host_path(path)
        if not await asyncio.to_thread(host.exists):
            return None
        # The runtime's ``stat`` follows links and answers the RESOLVED path: the platform classifies reserved trees on it.
        info = self._stat_from_path(host.resolve(), self._root)
        return info.model_copy(update={"path": await self.resolve(path)})

    async def resolve(self, path: str) -> str:
        real = self._host_path(path).resolve()
        try:
            return real.relative_to(self._root.resolve()).as_posix()
        except ValueError:
            return real.name

    def _stat_from_path(self, host: Path, anchor: Path) -> FileStat:
        st = host.lstat()
        if host.is_symlink():
            kind = "symlink"
        elif host.is_dir():
            kind = "dir"
        else:
            kind = "file"
        try:
            rel = host.relative_to(anchor).as_posix()
        except ValueError:
            rel = host.name
        return FileStat(
            path=rel,
            kind=kind,  # type: ignore[arg-type]
            size_bytes=st.st_size if kind == "file" else 0,
            mode=st.st_mode,
            modified_at=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
        )

    async def delete(self, path: str) -> None:
        target = self._host_path(path)
        if not await asyncio.to_thread(target.exists):
            return
        if await asyncio.to_thread(target.is_dir):
            await asyncio.to_thread(shutil.rmtree, target)
        else:
            await asyncio.to_thread(target.unlink)

    async def archive(self, paths: list[str]) -> AsyncIterator[bytes]:
        members = [self._host_path(p) for p in paths]
        buf = io.BytesIO()

        def _build() -> None:
            with tarfile.open(fileobj=buf, mode="w") as tf:
                for m in members:
                    if not m.exists():
                        continue
                    tf.add(str(m), arcname=m.name, recursive=True)

        await asyncio.to_thread(_build)
        buf.seek(0)
        while True:
            chunk = buf.read(_TAR_CHUNK_BYTES)
            if not chunk:
                return
            yield chunk

    async def inspect(self) -> SandboxInspectInfo:
        return SandboxInspectInfo(
            state="stopped" if self._stopped else "running",
            started_at=self._started_at,
        )

    async def stop(self) -> None:
        self._stopped = True

    async def remove(self) -> None:
        self._stopped = True
        await asyncio.to_thread(shutil.rmtree, self._root, ignore_errors=True)


    async def state_commit(
        self,
        *,
        files: dict[str, bytes],
        deletes: list[str],
        message: str,
        allow_empty: bool = False,
    ) -> str:
        """Stub commit: files held in memory; returns a deterministic fake SHA."""
        for path, content in files.items():
            self._state_files[path] = content
        for path in deletes:
            self._state_files.pop(path, None)
        sha = f"{len(self._state_commits):040x}"
        self._state_commits.append(
            {"sha": sha, "message": message, "files": list(files)}
        )
        return sha

    async def state_read(self, paths: list[str]) -> dict[str, bytes | None]:
        """Return the in-memory content for the requested paths."""
        return {p: self._state_files.get(p) for p in paths}

    async def state_history(
        self,
        *,
        session_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """In-memory history, newest first, shaped as the runtime's flat commits, with the session and agent filters."""
        out: list[dict] = []
        for commit in reversed(self._state_commits):
            trailers = _parse_trailers(commit.get("message", ""))
            sid = trailers.get("X-Primer-Session")
            aid = trailers.get("X-Primer-Agent")
            if session_id is not None and sid != session_id:
                continue
            if agent_id is not None and aid != agent_id:
                continue
            enriched = dict(commit)
            if sid is not None:
                enriched["session_id"] = sid
            if aid is not None:
                enriched["agent_id"] = aid
            if "X-Primer-Workspace" in trailers:
                enriched["workspace_id"] = trailers["X-Primer-Workspace"]
            if "X-Primer-Op" in trailers:
                enriched["op"] = trailers["X-Primer-Op"]
            out.append(enriched)
            if len(out) >= limit:
                break
        return out


__all__ = ["FakeSandbox"]
