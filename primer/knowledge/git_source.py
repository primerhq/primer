"""Git-backed collections: sync a repository tree into a document tree (spec 3.2, 3.3).

A sync clones (first time) or fetches the configured branch into a
per-collection cache directory under the server's data dir, maps the tree
to documents (one document per included file, its path the file path below
``subdir``, its body the file text, ``meta.git`` the file's git identity),
and then applies creates, updates and deletes so the collection equals the
tree. The full new set is computed before any write, so a failed fetch
changes nothing; a crash mid-apply is healed by the next sync, which
recomputes the plan from the remote and the tree.

Credentials (spec 3.3): with ``secret_id`` set, the resolved value is an
HTTPS token, handed to the network git command through a one-shot
``GIT_ASKPASS`` helper that reads it from that one command's process
environment, or -- when it starts with ``-----BEGIN`` -- an SSH private
key, written to a temporary key file used through ``GIT_SSH_COMMAND`` and
deleted after the command. Without it, git runs with the server's own
configuration. The value never reaches an argv or a log line: it lives
only in the environment of that one command (or the temp file), and every
error message is redacted before it is stored or logged.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from primer.int.secret_provider import SecretProvider
from primer.knowledge.importer import slugify_segment
from primer.knowledge.tree import DocumentTreeService
from primer.model.collection import (
    Collection, CollectionSource, Document, _utcnow,
)
from primer.model.except_ import BadRequestError, NotFoundError, ProviderError
from primer.model.storage import OffsetPage
from primer.storage.q import Q
from primer.workspace.local.tools._common import _curated_subprocess_env

logger = logging.getLogger(__name__)

_SSH_KEY_PREFIX = "-----BEGIN"
_ASKPASS_TOKEN_ENV = "PRIMER_GIT_ASKPASS_TOKEN"
#: Disable hooks, fsmonitor and gpg signing on every command: the cache repo is a clone of a
#: user-named remote, and a planted hook or gpg.program would run with the command's environment.
_GIT_SAFETY = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
               "-c", "commit.gpgsign=false")
_PAGE = 200


class SyncReport:
    """What one sync applied: path lists over the document tree, plus the synced commit."""

    def __init__(self, commit: str) -> None:
        self.commit = commit
        self.created: list[str] = []
        self.updated: list[str] = []
        self.deleted: list[str] = []
        self.skipped: list[str] = []


@dataclass
class _NewDoc:
    """One planned tree node: a file (blob_sha set) or a directory node (None)."""

    body: str
    blob_sha: str | None = None
    repo_path: str = field(default="")


def _glob_match(pattern: str, path: str) -> bool:
    """Segment glob: ``**`` crosses ``/``, ``*``/``?`` do not; a leading ``**/`` also matches at the root."""
    rx = _glob_rx(pattern)
    if rx.match(path):
        return True
    if pattern.startswith("**/"):
        return _glob_rx(pattern[3:]).match(path) is not None
    return False


def _glob_rx(pattern: str) -> re.Pattern[str]:
    out: list[str] = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "*" and pattern[i:i + 2] == "**":
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _document_path(rel: str) -> str | None:
    """Slugify every segment of a repo-relative path; None when a segment cannot be slugified."""
    segments = [slugify_segment(p) for p in rel.split("/")]
    if any(s is None for s in segments):
        return None
    return "/".join(segments)


def _redact(message: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret:
            message = message.replace(secret, "***")
    return message


class GitCollectionSyncer:
    """Syncs git-backed collections into their document tree."""

    def __init__(
        self,
        storage_provider,
        tree: DocumentTreeService,
        *,
        cache_root: Path,
        secret_provider: SecretProvider | None = None,
        subprocess_timeout_seconds: float = 120.0,
    ) -> None:
        self._sp = storage_provider
        self._colls = storage_provider.get_storage(Collection)
        self._docs = storage_provider.get_storage(Document)
        self._content = storage_provider.get_content_store()
        self._tree = tree
        self._cache_root = Path(cache_root)
        self._secrets = secret_provider
        self._timeout = subprocess_timeout_seconds

    # ---- public ----------------------------------------------------------

    async def sync(self, collection_id: str) -> SyncReport:
        """Clone or fetch the source and make the document tree equal the repo tree.

        On failure the previous documents stay in place and
        ``source.state`` records ``status=error`` and the (redacted) message;
        the error is also raised for the caller.
        """
        coll = await self._colls.get(collection_id)
        if coll is None:
            raise NotFoundError(f"collection {collection_id!r} not found")
        source = coll.source
        if source is None:
            raise BadRequestError(
                f"collection {collection_id!r} has no source to sync"
            )

        secrets: list[str] = []
        await self._set_state(collection_id, status="syncing", error=None)
        try:
            token = await self._resolve_secret(source, secrets)
            commit = await self._clone_or_fetch(source, collection_id, token)
            new_docs, skipped = await self._map_tree(source, collection_id, commit)
            report = await self._apply(collection_id, new_docs, commit)
            report.skipped = skipped
        except Exception as exc:
            message = _redact(str(exc), secrets)
            logger.warning(
                "git sync for collection %s failed: %s", collection_id, message
            )
            await self._set_state(collection_id, status="error", error=message)
            if message != str(exc):
                # the resolved secret made it into the message: report the redacted one only
                raise type(exc)(message) from None
            raise
        await self._set_state(
            collection_id,
            status="idle",
            last_commit=report.commit,
            last_synced_at=_utcnow().isoformat(),
            error=None,
        )
        logger.info(
            "git sync for collection %s: %s created, %s updated, %s deleted (%s)",
            collection_id, len(report.created), len(report.updated),
            len(report.deleted), report.commit[:12],
        )
        return report

    # ---- secrets ---------------------------------------------------------

    async def _resolve_secret(
        self, source: CollectionSource, secrets: list[str]
    ) -> str | None:
        if not source.secret_id:
            return None
        if self._secrets is None:
            raise BadRequestError(
                f"source references secret {source.secret_id!r} but no "
                "secret provider is configured"
            )
        value = await self._secrets.get_secret(source.secret_id)
        if value is None:
            raise BadRequestError(f"secret {source.secret_id!r} not found")
        token = value.get_secret_value()
        secrets.append(token)
        return token

    def _credential_env(
        self, token: str | None, temp_files: list[Path]
    ) -> dict[str, str]:
        """Extra environment for the NETWORK git command only.

        The value never enters an argv: a token is read by a one-shot
        ``GIT_ASKPASS`` helper from this command's own environment; an SSH
        key lives in a 0600 temp file named by ``GIT_SSH_COMMAND``.
        """
        if token is None:
            return {}
        if token.startswith(_SSH_KEY_PREFIX):
            fd, path = tempfile.mkstemp(prefix=".primer-sshkey-", dir=self._cache_root)
            with os.fdopen(fd, "w") as f:
                f.write(token)
            os.chmod(path, 0o600)
            temp_files.append(Path(path))
            return {
                "GIT_SSH_COMMAND": (
                    f"ssh -i {path} -o IdentitiesOnly=yes -o BatchMode=yes"
                )
            }
        fd, path = tempfile.mkstemp(prefix=".primer-askpass-", dir=self._cache_root)
        with os.fdopen(fd, "w") as f:
            f.write('#!/bin/sh\nprintf "%s" "$PRIMER_GIT_ASKPASS_TOKEN"\n')
        os.chmod(path, 0o700)
        temp_files.append(Path(path))
        return {
            "GIT_ASKPASS": path,
            _ASKPASS_TOKEN_ENV: token,
            "GIT_TERMINAL_PROMPT": "0",
        }

    # ---- git -------------------------------------------------------------

    async def _clone_or_fetch(
        self, source: CollectionSource, collection_id: str, token: str | None
    ) -> str:
        repo_dir = self._cache_root / collection_id
        repo_dir.mkdir(parents=True, exist_ok=True)
        temp_files: list[Path] = []
        env_extra = self._credential_env(token, temp_files)
        try:
            if not (repo_dir / ".git").exists():
                args: list[str] = ["clone", "--single-branch"]
                if source.branch:
                    args += ["--branch", source.branch]
                args += [source.url, str(repo_dir)]
                await self._git(None, tuple(args), env_extra)
                if source.branch is None:
                    # pin the remote's default branch so later fetches name it
                    out, _ = await self._git(
                        str(repo_dir), ("rev-parse", "--abbrev-ref", "HEAD")
                    )
                    await self._git(str(repo_dir), ("config", "primer.branch", out.strip()))
            else:
                branch = source.branch or await self._pinned_branch(repo_dir)
                await self._git(
                    str(repo_dir), ("fetch", "origin", branch), env_extra
                )
                await self._git(str(repo_dir), ("reset", "--hard", "FETCH_HEAD"))
            out, _ = await self._git(str(repo_dir), ("rev-parse", "HEAD"))
            return out.strip()
        finally:
            for p in temp_files:
                try:
                    os.unlink(p)
                except FileNotFoundError:
                    pass

    async def _pinned_branch(self, repo_dir: Path) -> str:
        out, _ = await self._git(
            str(repo_dir), ("config", "--get", "primer.branch"), strict=False
        )
        if out.strip():
            return out.strip()
        out, _ = await self._git(
            str(repo_dir), ("symbolic-ref", "refs/remotes/origin/HEAD"), strict=False
        )
        prefix = "refs/remotes/origin/"
        if out.strip().startswith(prefix):
            return out.strip()[len(prefix):]
        raise ProviderError("cannot determine the branch to sync; set source.branch")

    async def _git(
        self,
        cwd: str | None,
        args: tuple[str, ...],
        env_extra: dict[str, str] | None = None,
        strict: bool = True,
    ) -> tuple[str, str]:
        """One git command; (stdout, stderr) as text, or ProviderError on failure/timeout.

        ``env_extra`` is the credential environment for the network command;
        every other command runs with only the curated environment.
        """
        cmd = ["git"]
        if cwd is not None:
            cmd += ["-C", cwd]
        cmd += [*_GIT_SAFETY, *args]
        env = {**_curated_subprocess_env(), **(env_extra or {})}
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=self._timeout
            )
        except TimeoutError:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            raise ProviderError(f"git {args[0]} timed out after {self._timeout:.0f}s")
        out = stdout.decode("utf-8", errors="replace")
        err = stderr.decode("utf-8", errors="replace")
        if proc.returncode != 0 and strict:
            raise ProviderError(f"git {args[0]} failed: {err.strip()}")
        return out, err

    # ---- planning --------------------------------------------------------

    async def _map_tree(
        self, source: CollectionSource, collection_id: str, commit: str
    ) -> tuple[dict[str, _NewDoc], list[str]]:
        """The new document set: one node per included file (plus directory nodes), computed before any write."""
        repo_dir = self._cache_root / collection_id
        # -z: NUL-separated, unquoted paths, so names with spaces or non-ASCII survive
        out, _ = await self._git(str(repo_dir), ("ls-tree", "-r", "-z", "HEAD"))
        blobs: dict[str, str] = {}
        for entry in out.split("\0"):
            if not entry:
                continue
            meta, sep, path = entry.partition("\t")
            if not sep:
                continue
            parts = meta.split()
            if len(parts) == 3 and parts[1] == "blob":
                blobs[path] = parts[2]

        new_docs: dict[str, _NewDoc] = {}
        skipped: list[str] = []
        prefix = f"{source.subdir}/" if source.subdir else ""
        for repo_path, blob_sha in sorted(blobs.items()):
            if not repo_path.startswith(prefix):
                continue
            rel = repo_path[len(prefix):]
            if not any(_glob_match(p, rel) for p in source.include):
                continue
            doc_path = _document_path(rel)
            if not doc_path:
                skipped.append(rel)
                logger.info("git sync %s: no slug path for %s; skipped", collection_id, rel)
                continue
            try:
                body = (repo_dir / repo_path).read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                skipped.append(rel)
                logger.info("git sync %s: non-UTF-8 file %s; skipped", collection_id, rel)
                continue
            if doc_path in new_docs:
                raise BadRequestError(
                    f"two repository files map to the same document path {doc_path!r}"
                )
            new_docs[doc_path] = _NewDoc(body=body, blob_sha=blob_sha, repo_path=repo_path)

        for doc_path in list(new_docs):
            parts = doc_path.split("/")
            for i in range(1, len(parts)):
                ancestor = "/".join(parts[:i])
                new_docs.setdefault(ancestor, _NewDoc(body=""))
        return new_docs, skipped

    async def _current_documents(self, collection_id: str) -> dict[str, Document]:
        predicate = Q(Document).where("collection_id", collection_id).build()
        out: dict[str, Document] = {}
        offset, page = 0, _PAGE
        while True:
            resp = await self._docs.find(
                predicate, OffsetPage(offset=offset, length=page, want_total=False)
            )
            for doc in resp.items:
                out[doc.path] = doc
            if len(resp.items) < page:
                return out
            offset += page

    # ---- applying --------------------------------------------------------

    async def _apply(
        self, collection_id: str, new_docs: dict[str, _NewDoc], commit: str
    ) -> SyncReport:
        """Create, update and delete so the tree equals the plan, parents before children, children before parents on delete."""
        report = SyncReport(commit=commit)
        current = await self._current_documents(collection_id)

        for path in sorted(set(new_docs) - set(current), key=lambda p: p.count("/")):
            new = new_docs[path]
            parent, slug = path.rsplit("/", 1) if "/" in path else ("", path)
            if new.blob_sha is None:
                await self._tree.create(
                    collection_id=collection_id, parent=parent, slug=slug, body=""
                )
            else:
                await self._tree.create(
                    collection_id=collection_id, parent=parent, slug=slug,
                    body=new.body, meta={"git": self._git_meta(new, commit)},
                )
            report.created.append(path)

        for path in sorted(set(new_docs) & set(current)):
            cur = current[path]
            new = new_docs[path]
            meta_git = self._git_meta(new, commit)
            if meta_git is not None and cur.meta.get("git") == meta_git:
                continue  # same file at the same commit: nothing to do
            cur_body = (await self._content.get(cur.id)) or ""
            if cur_body != new.body:
                meta = {**cur.meta, "git": meta_git} if meta_git is not None else cur.meta
                await self._tree.update(
                    collection_id=collection_id, path=path, body=new.body, meta=meta
                )
            elif meta_git is not None:
                await self._tree.update(
                    collection_id=collection_id, path=path,
                    meta={**cur.meta, "git": meta_git},
                )
            else:
                continue  # a directory node whose body already stands
            report.updated.append(path)

        for path in sorted(set(current) - set(new_docs), key=lambda p: p.count("/"), reverse=True):
            await self._tree.delete(collection_id=collection_id, path=path)
            report.deleted.append(path)
        return report

    @staticmethod
    def _git_meta(new: _NewDoc, commit: str) -> dict[str, str] | None:
        if new.blob_sha is None:
            return None
        return {"path": new.repo_path, "blob_sha": new.blob_sha, "commit": commit}

    # ---- state -----------------------------------------------------------

    async def _set_state(self, collection_id: str, **fields: Any) -> None:
        """Best-effort write of the source.state leaves; a concurrent sharing change (access.rev) wins and the next sync converges the row."""
        try:
            fresh = await self._colls.get(collection_id)
            if fresh is None or fresh.source is None:
                return
            await self._colls.patch_if(
                collection_id,
                None,
                where={("access", "rev"): [fresh.access.rev]},
                set_paths={
                    ("source", "state", key): value
                    for key, value in fields.items()
                },
            )
        except Exception:  # noqa: BLE001 - state is a mirror; the sync result stands
            logger.exception(
                "git sync: could not record source state for collection %s",
                collection_id,
            )


__all__ = ["GitCollectionSyncer", "SyncReport"]
