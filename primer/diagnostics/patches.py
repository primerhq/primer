"""Apply and revert verified patches on the installed package.

A patch is a unified diff that applies cleanly to the package root. Before
anything is written, every path in the diff is validated to stay inside the
package root (no ``..``, no absolute paths, no symlink escape) and the diff
is checked with ``git apply --check``. Only then are the original file
contents backed up under the store directory and the diff applied, all or
nothing. ``apply`` and ``revert`` are serialized by one process-wide lock so
two racing patches on the same files can never interleave.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from primer.diagnostics.installation import installed_version

logger = logging.getLogger(__name__)

# One process-wide lock serializes apply and revert on the installed package.
_LOCK = threading.Lock()
_GIT_TIMEOUT = 30
_MAX_ERROR_CHARS = 500

#: A git mode line that adds or changes a symlink. Symlink writes are refused
#: because the containment check cannot see where a not-yet-existing link
#: would point.
_SYMLINK_MODE_RE = re.compile(r"^(?:new file mode|old mode|new mode) 120000$")


class PatchRefused(Exception):
    """A patch could not be applied or reverted; nothing was left half-written.

    ``kind`` is the structured reason the routes and the tools map their
    error shapes on (``not_found``, ``conflict``, ``not_live``); the message
    words are what the agent reads, the kind is what the shape follows
    (review A, Minor 3). ``changed`` carries the drifted files of a
    ``conflict`` so its response body is built from data, not parsed out of
    the message.
    """

    def __init__(
        self,
        reason: str,
        *,
        kind: str = "refused",
        changed: tuple[str, ...] = (),
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.kind = kind
        self.changed = changed


class Verification(BaseModel):
    """The sandbox run that proved the fix before it may touch the install."""

    workspace_id: str
    command: str
    result: str


class PatchedFile(BaseModel):
    path: str
    sha256_before: str | None
    sha256_after: str | None


class PatchRecord(BaseModel):
    id: str
    created_at: datetime
    version: str
    files: list[PatchedFile]
    verification: Verification
    session_id: str | None
    state: Literal["live", "stale", "reverted"]


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _diff_paths(diff: str) -> list[str]:
    """The raw target paths from the ``---`` and ``+++`` file headers.

    Like git, only the part before the first tab is the path; the rest of a
    header line is a timestamp emitted by ``diff -u``.
    """
    paths: list[str] = []
    for line in diff.splitlines():
        if line.startswith("--- ") or line.startswith("+++ "):
            target = line[4:].split("\t", 1)[0].strip()
            if target not in ("", "/dev/null"):
                paths.append(target)
    return paths


def _next_dest(lines: list[str], i: int) -> str | None:
    """The destination path of the ``+++`` header that follows ``lines[i]``."""
    for j in range(i + 1, len(lines)):
        if lines[j].startswith("+++ "):
            dest = lines[j][4:].split("\t", 1)[0].strip()
            return dest[2:] if dest.startswith("b/") else dest
        if lines[j].startswith("--- "):
            return None
    return None


def _normalize_diff(diff: str) -> str:
    """Make minimal hand-written new-file diffs acceptable to git apply.

    git apply only honours a ``/dev/null`` source header when the section
    also carries a ``new file mode`` line. A minimal diff without it is
    rewritten to a plain unified diff whose source names the destination
    path, which applies identically in and outside git repositories.
    Deletions need no rewrite.
    """
    lines = diff.splitlines(keepends=True)
    out: list[str] = []
    section_has_mode = False
    git_header_pos = -1
    for i, line in enumerate(lines):
        if line.startswith("diff --git "):
            section_has_mode = False
            git_header_pos = len(out)
        elif line.startswith("new file mode"):
            section_has_mode = True
        elif line.startswith("--- "):
            if line[4:].split("\t", 1)[0].strip() == "/dev/null" and not section_has_mode:
                dest = _next_dest(lines, i)
                if dest is not None:
                    if git_header_pos >= 0:
                        out.pop(git_header_pos)
                        git_header_pos = -1
                    out.append("--- a/" + dest + ("\n" if line.endswith("\n") else ""))
                    continue
            out.append(line)
            continue
        out.append(line)
    return "".join(out)


def _refuse_symlink_modes(diff: str) -> None:
    """Refuse a diff that adds or changes a symlink (mode 120000)."""
    target = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) > 3 and parts[-1].startswith("b/"):
                target = parts[-1][2:]
        elif _SYMLINK_MODE_RE.match(line):
            name = target or "a file"
            raise PatchRefused(
                f"patch {name!r} adds or changes a symlink (mode 120000); "
                "symlink writes are refused"
            )


def _resolve_inside(root: Path, raw: str) -> tuple[str, Path]:
    """Validate a diff path and return (relative path, resolved path) inside ``root``."""
    path = raw
    if path.startswith(("a/", "b/")):
        path = path[2:]
    if path.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", path):
        raise PatchRefused(f"patch path {raw!r} is absolute and must stay inside the package root")
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if not parts:
        raise PatchRefused(f"patch path {raw!r} names no file inside the package root")
    if ".." in parts:
        raise PatchRefused(f"patch path {raw!r} escapes the package root")
    resolved = (root / path).resolve()
    root_resolved = root.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise PatchRefused(f"patch path {raw!r} resolves outside the package root")
    return "/".join(parts), resolved


def _nearest_existing_writable(path: Path) -> bool:
    """The writability of the nearest existing ancestor of ``path``.

    git creates a target's missing parent directories itself, so the
    nearest existing ancestor's writability is what matters. The walk ends
    at or above the package root, which the containment check guarantees.
    """
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return os.access(current, os.W_OK)


def _require_writable(root: Path, targets: list[tuple[str, Path]]) -> None:
    if not os.access(root, os.W_OK):
        raise PatchRefused(f"package root {root} is read-only; the patch cannot be applied")
    for rel, resolved in targets:
        if not _nearest_existing_writable(resolved.parent):
            raise PatchRefused(f"directory {resolved.parent} is read-only; the patch cannot be applied")
        if resolved.exists() and not os.access(resolved, os.W_OK):
            raise PatchRefused(f"file {rel} is read-only; the patch cannot be applied")


def _git(root: Path, args: list[str], diff: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            input=diff,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
        )
    except FileNotFoundError as exc:
        raise PatchRefused("git is not installed, so the patch cannot be applied") from exc
    except subprocess.TimeoutExpired as exc:
        raise PatchRefused("git timed out while checking the patch") from exc


def _tail(text: str) -> str:
    text = text.strip()
    if not text:
        return "no error details"
    if len(text) > _MAX_ERROR_CHARS:
        return "..." + text[-_MAX_ERROR_CHARS:]
    return text


class PatchStore:
    """Verified-patch store for one installed package.

    ``package_root`` is the installed primer package; ``store_dir`` is the
    per-data-dir directory holding one subdirectory per patch (the original
    file contents under ``originals/`` and a ``manifest.json``).
    """

    def __init__(self, package_root: Path, store_dir: Path) -> None:
        self._root = Path(package_root)
        self._store = Path(store_dir)

    def apply(self, diff: str, verification: Verification, session_id: str | None) -> PatchRecord:
        self._require_verification(verification)
        if not diff.strip():
            raise PatchRefused("diff is empty")
        _refuse_symlink_modes(diff)
        if not self._root.is_dir():
            raise PatchRefused(f"package root {self._root} does not exist")
        targets: list[tuple[str, Path]] = []
        seen: set[Path] = set()
        for raw in _diff_paths(diff):
            rel, resolved = _resolve_inside(self._root, raw)
            if resolved in seen:
                continue
            seen.add(resolved)
            targets.append((rel, resolved))
        if not targets:
            raise PatchRefused("diff has no file headers, so there is nothing to apply")
        _require_writable(self._root, targets)
        git_diff = _normalize_diff(diff)
        with _LOCK:
            check = _git(self._root, ["apply", "--check", "-"], git_diff)
            if check.returncode != 0:
                raise PatchRefused(
                    f"diff does not apply cleanly to the package root: {_tail(check.stderr)}"
                )
            patch_id = uuid.uuid4().hex
            patch_dir = self._store / patch_id
            originals_dir = patch_dir / "originals"
            before_hash: dict[str, str | None] = {}
            try:
                patch_dir.mkdir(parents=True)
                for rel, resolved in targets:
                    if resolved.is_file():
                        (originals_dir / rel).parent.mkdir(parents=True, exist_ok=True)
                        (originals_dir / rel).write_bytes(resolved.read_bytes())
                    before_hash[rel] = _sha256(resolved)
                result = _git(self._root, ["apply", "-"], git_diff)
                if result.returncode != 0:
                    raise PatchRefused(
                        f"git apply failed after the check passed: {_tail(result.stderr)}"
                    )
                files = [
                    PatchedFile(
                        path=rel,
                        sha256_before=before_hash[rel],
                        sha256_after=_sha256(resolved),
                    )
                    for rel, resolved in targets
                ]
                record = PatchRecord(
                    id=patch_id,
                    created_at=datetime.now(UTC),
                    version=installed_version(),
                    files=files,
                    verification=verification,
                    session_id=session_id,
                    state="live",
                )
                self._write_manifest(record)
            except BaseException:
                shutil.rmtree(patch_dir, ignore_errors=True)
                raise
            return record

    def revert(self, patch_id: str) -> PatchRecord:
        with _LOCK:
            record = self._load(patch_id)
            if record.state != "live":
                raise PatchRefused(
                    f"patch {patch_id} is {record.state}, not live", kind="not_live"
                )
            changed = [
                pf.path
                for pf in record.files
                if _sha256(self._root / pf.path) != pf.sha256_after
            ]
            if changed:
                raise PatchRefused(
                    "file changed since the patch was applied: " + ", ".join(sorted(changed)),
                    kind="conflict",
                    changed=tuple(sorted(changed)),
                )
            for pf in record.files:
                resolved = self._root / pf.path
                if pf.sha256_before is None:
                    # The patch created this file; reverting removes it and
                    # the directories the patch created for it.
                    if resolved.exists():
                        resolved.unlink()
                    self._remove_empty_parents(resolved.parent)
                    continue
                backup = self._store / patch_id / "originals" / pf.path
                data = backup.read_bytes()
                if not resolved.parent.is_dir():
                    resolved.parent.mkdir(parents=True)
                resolved.write_bytes(data)
            record.state = "reverted"
            self._write_manifest(record)
            return record

    def list(self) -> list[PatchRecord]:
        if not self._store.is_dir():
            return []
        records: list[PatchRecord] = []
        for manifest in self._store.glob("*/manifest.json"):
            try:
                records.append(
                    PatchRecord.model_validate(json.loads(manifest.read_text(encoding="utf-8")))
                )
            except (OSError, ValueError) as exc:
                logger.warning("skipping unreadable manifest %s: %s", manifest, exc)
                continue
        records.sort(key=lambda record: record.created_at, reverse=True)
        return records

    def mark_stale(self, running_version: str) -> int:
        """Flip every live patch recorded against another version to stale."""
        flipped = 0
        with _LOCK:
            for record in self.list():
                if record.state == "live" and record.version != running_version:
                    record.state = "stale"
                    self._write_manifest(record)
                    flipped += 1
        return flipped

    def _remove_empty_parents(self, start: Path) -> None:
        """Remove empty directories above ``start`` up to, not including, the package root.

        Defence in depth: refuses to touch anything unless ``start`` is the
        package root or below it, so a caller that skips the containment
        check cannot remove directories outside the package.
        """
        root = self._root.resolve()
        current = start.resolve()
        if current != root and root not in current.parents:
            return
        while current != root and current != current.parent:
            try:
                current.rmdir()
            except OSError:
                return
            current = current.parent

    def _require_verification(self, verification: Verification) -> None:
        if not verification.workspace_id.strip():
            raise PatchRefused("verification.workspace_id is required before a patch can be applied")
        if not verification.command.strip():
            raise PatchRefused("verification.command is required before a patch can be applied")
        if not verification.result.strip():
            raise PatchRefused("verification.result is required before a patch can be applied")

    def _load(self, patch_id: str) -> PatchRecord:
        manifest = self._store / patch_id / "manifest.json"
        if not manifest.is_file():
            raise PatchRefused(f"unknown patch id {patch_id!r}", kind="not_found")
        try:
            return PatchRecord.model_validate(json.loads(manifest.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise PatchRefused(f"patch {patch_id} has an unreadable manifest") from exc

    def _write_manifest(self, record: PatchRecord) -> None:
        patch_dir = self._store / record.id
        patch_dir.mkdir(parents=True, exist_ok=True)
        manifest = patch_dir / "manifest.json"
        tmp = manifest.with_name("manifest.json.tmp")
        tmp.write_text(json.dumps(record.model_dump(mode="json"), indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, manifest)
