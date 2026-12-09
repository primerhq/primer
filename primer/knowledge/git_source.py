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
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from primer.int.secret_provider import SecretProvider
from primer.knowledge import git_forge
from primer.knowledge.importer import slugify_segment
from primer.knowledge.row_writes import sync_writes_flag, sync_writes_flag_reset
from primer.knowledge.tree import DocumentTreeService
from primer.model.collection import (
    Collection, CollectionSource, Document, _utcnow, git_local_urls_allowed,
)
from primer.model.except_ import BadRequestError, ConflictError, NotFoundError, ProviderError
from primer.model.internal import SYSTEM_COLLECTION_ID
from primer.model.storage import OffsetPage
from primer.storage.q import Q
from primer.workspace.local.tools._common import _curated_subprocess_env

logger = logging.getLogger(__name__)

_SSH_KEY_PREFIX = "-----BEGIN"
_ASKPASS_TOKEN_ENV = "PRIMER_GIT_ASKPASS_TOKEN"
#: Disable hooks, fsmonitor and gpg signing on every command, and fsck fetched objects: the
#: cache repo is a clone of a user-named remote, and a planted hook or gpg.program would run
#: with the command's environment; a crafted remote can also carry a malicious tree entry
#: (a `..` or `.git` name), which fetch.fsckObjects refuses on the way in. The materialization's
#: own path containment (materialize_commit_files) still applies on top: a cached clone may
#: predate the flag, and the fsck rules change over time.
_GIT_SAFETY = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
               "-c", "commit.gpgsign=false", "-c", "fetch.fsckObjects=true")
_PAGE = 200
#: The push commit's identity (fix round 5): a host without a git user (a CI runner) cannot
#: `git commit` at all ("Author identity unknown"), and the host's identity would otherwise
#: land in the pushed repository, so the commit always runs as the configured identity.
_COMMIT_NAME_ENV = "PRIMER_GIT_COMMIT_NAME"
_COMMIT_EMAIL_ENV = "PRIMER_GIT_COMMIT_EMAIL"


def git_commit_identity_env() -> dict[str, str]:
    """The author/committer environment of the push commit: the configured identity,
    read at call time, as the environment of that one command only (never argv)."""
    name = os.environ.get(_COMMIT_NAME_ENV, "Primer")
    email = os.environ.get(_COMMIT_EMAIL_ENV, "primer@localhost")
    return {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
    }


class SyncReport:
    """What one sync applied: path lists over the document tree, plus the synced commit."""

    def __init__(self, commit: str) -> None:
        self.commit = commit
        self.created: list[str] = []
        self.updated: list[str] = []
        self.deleted: list[str] = []
        self.skipped: list[str] = []

    def to_dict(self) -> dict[str, object]:
        return {
            "commit": self.commit,
            "created": list(self.created),
            "updated": list(self.updated),
            "deleted": list(self.deleted),
            "skipped": list(self.skipped),
        }


class PushReport:
    """What one push did (spec 3.4). ``commit`` is the sha that landed (None when there was nothing to push);
    ``branch`` the head branch for ``pull_request``; ``pr`` the opened request; ``manual`` a note for the
    forges this release does not open requests through."""

    def __init__(self) -> None:
        self.commit: str | None = None
        self.branch: str | None = None
        self.pr: dict[str, str] | None = None
        self.manual: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "commit": self.commit,
            "branch": self.branch,
            "pr": self.pr,
            "manual": self.manual,
        }


#: The git-collection cache sits under the configured home. The lifespan installs
#: the root at boot (configure_git_cache_root) so it follows PRIMER_HOME_DIR; a
#: process that never installs it keeps the long-standing ~/.primer default.
_GIT_CACHE_SUBDIR = "git-collections"
_git_cache_root: Path | None = None


def default_cache_root() -> Path:
    """The per-collection git cache under the server's data dir (spec 3.2): one directory per collection id.

    The root is installed process-wide at boot from the lifespan (configure_git_cache_root)
    so it follows the configured home (PRIMER_HOME_DIR); until then (or for a process that
    never installs it) it is the long-standing ~/.primer/git-collections default.
    """
    if _git_cache_root is not None:
        return _git_cache_root
    return Path("~/.primer").expanduser() / _GIT_CACHE_SUBDIR


def configure_git_cache_root(home_dir: str | Path) -> None:
    """Install the git-collection cache root process-wide from the configured home.

    The lifespan calls this at boot (configure_git_cache_root(config.home_dir)) so the sync
    engine's clone cache and the system-collection clone land under the home, never the
    machine owner's ~/.primer. The sub-directory is fixed (git-collections); only the home
    moves, so the default home reproduces the long-standing path exactly.
    """
    global _git_cache_root
    _git_cache_root = Path(home_dir).expanduser() / _GIT_CACHE_SUBDIR


# Per-collection in-process sync lock (brief ruling 2): a manual sync (POST /sync) and a scheduled
# sync (the COLLECTION_SYNC worker) of one collection serialize on it; a second sync while one runs
# answers 409.
# ponytail: the lock is in-process only. Two worker processes are not serialized here; the scheduled
# path is single-flight through its lease, so the disclosed gap is a cross-process manual + scheduled
# race of the same collection (one process's manual sync vs another process's scheduled sync).
_sync_locks: dict[str, asyncio.Lock] = {}


def get_sync_lock(collection_id: str) -> asyncio.Lock:
    """The collection's in-process sync lock, created on first use.

    Atomic in asyncio: there is no await between the get and the set, so two coroutines cannot mint
    two different locks for one collection id.
    """
    lock = _sync_locks.get(collection_id)
    if lock is None:
        lock = _sync_locks[collection_id] = asyncio.Lock()
    return lock


def _unsafe_repo_error(label: str, rel: str) -> BadRequestError:
    return BadRequestError(
        f"{label} maps to the unsafe repository path {rel!r}; "
        "a git path must stay inside the collection's repository"
    )


def _unsafe_repo_path(repo_dir: Path, rel: str, label: str) -> None:
    """Contain one push-plan entry inside the cache repository (fix rounds 1-2, C1): ``rel`` can come from
    the client-writable document meta, so an absolute or empty path, any ``..`` component, and any
    ``.git`` component -- compared case-insensitively, because on a case-insensitive file system a
    casefolded ``.GIT`` IS the repository's own metadata directory -- fail the push with a bad-request
    naming the document. The string check is the first layer only: the resolved file must also stay
    inside the repository, and the walk over EVERY ancestor of it (up to the repository root; only the
    ``samefile`` call is skipped for a component that does not exist yet, fix round 3) may never find
    the repository's ``.git`` directory (a symlink, or a file-system spelling the string check cannot
    see).
    """
    p = Path(rel)
    if not rel or p.is_absolute() or ".." in p.parts or any(part.casefold() == ".git" for part in p.parts):
        raise _unsafe_repo_error(label, rel)
    if not (repo_dir / rel).resolve().is_relative_to(repo_dir.resolve()):
        raise _unsafe_repo_error(label, rel)
    git_dir = repo_dir / ".git"
    if not git_dir.exists():
        return
    node = repo_dir / rel
    while node != repo_dir:
        if node.exists() and os.path.samefile(node, git_dir):
            raise _unsafe_repo_error(label, rel)
        node = node.parent


def _unsafe_materialized_path(dest: Path, rel: str) -> None:
    """Contain one materialized wiki path inside the fresh temporary ``dest`` (fix round 1):
    ``rel`` comes from a fetched repository's tree, and git does not fsck fetched objects by
    default, so a crafted tree can carry a malicious entry. Refuse an absolute path, an empty,
    ``.`` or ``..`` segment, a ``.git`` segment in any letter case, and any control character,
    with a bad-request naming at most the offending segment (never file content). The string
    check is the first layer only: the resolved target must also stay inside ``dest``. ``dest``
    is a fresh temporary directory the caller fills with regular files only, so there is no
    pre-existing ``.git`` to walk to and no symlink to follow; the resolve check is the whole
    second layer (unlike the push path, which walks the cache repo's real ``.git``).
    """
    if not rel or Path(rel).is_absolute():
        raise BadRequestError(
            "the wiki tree carries an unsafe path; a materialized path must stay inside its "
            "temporary directory"
        )
    for segment in rel.split("/"):
        if (
            not segment
            or segment in (".", "..")
            or segment.casefold() == ".git"
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in segment)
        ):
            raise BadRequestError(
                f"the wiki tree carries an unsafe path segment {segment!r}; a materialized "
                "path must stay inside its temporary directory"
            )
    if not (dest / rel).resolve().is_relative_to(dest.resolve()):
        raise BadRequestError(
            "the wiki tree carries an unsafe path; a materialized path must stay inside its "
            "temporary directory"
        )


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


def _is_reserved(source: CollectionSource, path: str) -> bool:
    """Whether a document path is reserved by the source (spec 4.2): the path is a
    reserved prefix itself or sits below one. Reserved documents are the platform's
    own (the system collection's generated and live trees): a sync never deletes or
    rewrites them and a push never sends the files under them."""
    for prefix in source.reserved_prefixes:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


async def _run_git(
    cwd: str | None,
    args: tuple[str, ...],
    *,
    env_extra: dict[str, str] | None = None,
    strict: bool = True,
    stdin: bytes | None = None,
    binary: bool = False,
    timeout: float = 120.0,
) -> tuple[str | bytes, str]:
    """One git command; (stdout, stderr), or ProviderError on failure/timeout. ``binary`` leaves
    stdout as bytes (object reads such as ``cat-file --batch``), ``stdin`` feeds the command.

    ``env_extra`` is the credential environment for the network command;
    every other command runs with only the curated environment. Module-level
    so the offline helpers (``materialize_commit_files``) and the syncer share it.
    """
    cmd = ["git"]
    if cwd is not None:
        cmd += ["-C", cwd]
    cmd += [*_GIT_SAFETY, *args]
    env = {**_curated_subprocess_env(), **(env_extra or {})}
    # Restrict the remote transports every command may use (fix round 4): a redirect or a
    # submodule cannot reach another transport (ext::, git::, ...). `file` joins only
    # under the local-urls flag, matching the model's url validator.
    env["GIT_ALLOW_PROTOCOL"] = "https:ssh" + (":file" if git_local_urls_allowed() else "")
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE if stdin is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(stdin), timeout=timeout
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
        raise ProviderError(f"git {args[0]} timed out after {timeout:.0f}s")
    out: str | bytes = stdout if binary else stdout.decode("utf-8", errors="replace")
    err = stderr.decode("utf-8", errors="replace")
    if proc.returncode != 0 and strict:
        raise ProviderError(f"git {args[0]} failed: {err.strip()}")
    return out, err


async def _blob_bodies_raw(repo_dir: Path, shas: set[str], *, timeout: float = 120.0) -> dict[str, bytes]:
    """The blobs' raw bytes from the OBJECT STORE (fix round 2, C1): one ``git cat-file --batch``
    call, so no working-tree path -- a committed symlink included -- is ever read or followed."""
    if not shas:
        return {}
    ordered = sorted(shas)
    out, _ = await _run_git(
        str(repo_dir), ("cat-file", "--batch"),
        stdin="".join(f"{sha}\n" for sha in ordered).encode("ascii"), binary=True,
        timeout=timeout,
    )
    bodies: dict[str, bytes] = {}
    i = 0
    for sha in ordered:
        end = out.find(b"\n", i)
        if end < 0:
            break
        header = out[i:end].split(b" ")
        if len(header) == 3 and header[0] == sha.encode("ascii") and header[1] == b"blob":
            size = int(header[2])
            bodies[sha] = out[end + 1 : end + 1 + size]
            i = end + 1 + size + 1
        else:
            i = end + 1  # a missing or unexpected answer: the blob stays absent
    return bodies


async def materialize_commit_files(
    repo_dir: Path, commit: str, subdir: str, dest: Path, *, timeout: float = 120.0,
) -> int:
    """The regular files below ``subdir`` at ``commit``, written to ``dest`` from the git
    objects (one ``ls-tree`` plus one ``cat-file --batch``, the same path ``_map_tree`` uses),
    so no working-tree path is read or followed: a committed symlink or any other non-regular
    entry is skipped, never read. A missing blob is a ProviderError. Every relative path is
    validated before the first write (fix round 1): a fetched tree git did not fsck by default
    can carry a crafted entry, and an unsafe one (a ``..`` or ``.git`` name, an absolute or
    control-char path) fails the whole materialization with a BadRequestError, leaving ``dest``
    empty instead of the entries before it. Returns the file count.
    Offline: the commit must already be an object of the repository at ``repo_dir``."""
    prefix = f"{subdir}/" if subdir else ""
    # -z: NUL-separated, unquoted paths, so names with spaces or non-ASCII survive
    out, _ = await _run_git(str(repo_dir), ("ls-tree", "-r", "-z", commit), timeout=timeout)
    blobs: dict[str, str] = {}
    for entry in out.split("\0"):
        if not entry:
            continue
        meta, sep, path = entry.partition("\t")
        if not sep:
            continue
        parts = meta.split()
        if (
            len(parts) == 3 and parts[1] == "blob"
            and parts[0] in ("100644", "100755") and path.startswith(prefix)
        ):
            blobs[path] = parts[2]  # blob sha
    if not blobs:
        return 0
    bodies = await _blob_bodies_raw(repo_dir, set(blobs.values()), timeout=timeout)
    # Whole-plan containment (fix round 1): validate every relative path BEFORE the first write,
    # so a crafted entry fails the materialization and leaves dest empty instead of writing the
    # entries that came before it.
    planned: list[tuple[Path, bytes]] = []
    for path, blob_sha in sorted(blobs.items()):
        rel = path[len(prefix):]
        _unsafe_materialized_path(dest, rel)
        raw = bodies.get(blob_sha)
        if raw is None:
            raise ProviderError(f"the blob of {rel!r} is missing from the repository")
        planned.append((dest / rel, raw))
    for target, raw in planned:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    return len(blobs)


class GitCollectionSyncer:
    """Syncs git-backed collections into their document tree, and pushes pending documents back (spec 3.2, 3.4).

    Both directions act on the same per-collection cache repo, so the git plumbing
    (credentials, the curated subprocess env, the pinned branch) is shared.
    """

    def __init__(
        self,
        storage_provider,
        tree: DocumentTreeService,
        *,
        cache_root: Path,
        secret_provider: SecretProvider | None = None,
        forge_client: Any | None = None,
        subprocess_timeout_seconds: float = 120.0,
        system_collection_rebuilder: Callable[[Path], Awaitable[int]] | None = None,
    ) -> None:
        self._sp = storage_provider
        self._colls = storage_provider.get_storage(Collection)
        self._docs = storage_provider.get_storage(Document)
        self._content = storage_provider.get_content_store()
        self._tree = tree
        self._cache_root = Path(cache_root)
        self._secrets = secret_provider
        # The forge transport for ``pull_request`` pushes (the GitHub API); None = a real
        # httpx client. Tests inject a recorder.
        self._forge_client = forge_client
        self._timeout = subprocess_timeout_seconds
        # The boot's own regeneration, wired in by the lifespan (and the worker and the
        # toolset door) for wiki-layout sources: a sync of such a source materializes the
        # fetched commit's subdir and runs this over it (task 3.2 step B), never imports
        # from primer.api. None = a wiki-layout source cannot be synced.
        self._rebuild_system_collection = system_collection_rebuilder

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
        flag = sync_writes_flag()  # the apply below is the remote's writes, not local edits (spec 3.4)
        try:
            await self._refuse_stored_source_that_fails_the_write_rules(collection_id, source)
            if source.layout == "wiki" and collection_id != SYSTEM_COLLECTION_ID:
                # A wiki-layout source rebuilds the SYSTEM collection (fix round 2, HIGH):
                # only the platform wiki may carry the layout, so a row that holds it under
                # any other id refuses here, before any git subprocess or network call; the
                # except below records status=error the way the re-validation above does.
                raise BadRequestError(
                    "the wiki layout is reserved for the platform wiki (the system collection)"
                )
            token = await self._resolve_secret(source, secrets)
            commit = await self._clone_or_fetch(source, collection_id, token)
            if source.layout == "wiki":
                # The wiki layout does not map files itself (task 3.2 step B): the fetched
                # tree rebuilds the collection the way the boot does; the caller records
                # the state exactly as a files-layout sync does.
                report = await self._sync_wiki_layout(collection_id, source, commit)
            else:
                new_docs, skipped = await self._map_tree(source, collection_id, commit)
                report = await self._apply(collection_id, new_docs, commit, source)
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
        finally:
            sync_writes_flag_reset(flag)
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

    async def _sync_wiki_layout(
        self, collection_id: str, source: CollectionSource, commit: str
    ) -> SyncReport:
        """A wiki-layout sync: materialize the commit's ``subdir`` tree from the git objects
        into a temporary directory and run the boot's own regeneration over it (task 3.2 step
        B). The rebuild owns the writes (converge and prune: a page removed from the
        repository is deleted, the platform's own trees stand); a rebuild that cannot apply
        the fetched tree raises, so the caller records status=error instead of a commit it
        did not apply. The temporary directory is the fetch's own: nothing is read from any
        working tree, and it is removed whatever the rebuild does.
        """
        if collection_id != SYSTEM_COLLECTION_ID:
            # Second guard after sync's refusal (fix round 2, HIGH): the injected rebuild is
            # the platform wiki's, so only the system collection is rebuilt through it.
            raise BadRequestError(
                "the wiki layout is reserved for the platform wiki (the system collection)"
            )
        if self._rebuild_system_collection is None:
            raise ProviderError(
                f"collection {collection_id!r}: this syncer has no system-collection rebuild "
                "wired, so a wiki-layout source cannot be synced"
            )
        repo_dir = self._cache_root / collection_id
        dest = Path(tempfile.mkdtemp(prefix="primer-wiki-sync-"))
        try:
            await materialize_commit_files(
                repo_dir, commit, source.subdir or "", dest, timeout=self._timeout,
            )
            await self._rebuild_system_collection(dest)
        finally:
            shutil.rmtree(dest, ignore_errors=True)
        return SyncReport(commit=commit)

    # ---- push (spec 3.4) -------------------------------------------------

    async def push(self, collection_id: str, message: str | None = None) -> PushReport:
        """Commit the pending documents of a writable collection and push them (spec 3.4).

        The pending set is RECOMPUTED from the documents and the cache repo -- the
        ``pending_changes`` counter is a badge, this diff is the truth. ``direct`` lands one
        commit on ``branch``; a non-fast-forward is a :class:`ConflictError` that asks for a
        sync first, never a force. ``pull_request`` pushes ``primer/<collection id>/<timestamp>``
        and opens the request through the forge (GitHub in this release, the token from the
        same secret; other forges get the branch and a note to open the request by hand).
        After a successful push the next sync reconciles the documents with the remote.

        I1 (fix round 1): the push takes the same per-collection lock the sync doors take, so a
        concurrent sync cannot reset the cache between the push's commit and its ``git push``
        (which would orphan the pushed commit); a push while a sync runs, or a sync while one
        runs, is a :class:`ConflictError` the doors answer 409.
        """
        lock = get_sync_lock(collection_id)
        if lock.locked():
            raise ConflictError("a sync or push of this collection is already running")
        async with lock:
            return await self._push(collection_id, message)

    async def _refuse_stored_source_that_fails_the_write_rules(self, collection_id: str, source: CollectionSource) -> None:
        """Re-run the write-path url/branch rules on the stored source, right before a git call (fix round 5).

        Decoding a stored row is lenient (reading_a_stored_row): a row stored by an older build
        with a value the validator now refuses still decodes, so a tightened validator never
        makes a stored row unreadable and boot stays up. The refusal must happen where the value
        is used instead: re-validate right before every git call, record status=error and raise
        a bad request with a fixed message - the value (which may carry a credential) never
        reaches the message, and git never sees it.
        """
        try:
            CollectionSource.model_validate(source.model_dump())
        except ValidationError:
            message = (
                f"collection {collection_id!r}: the stored git source no longer passes the "
                "url/branch rules; fix the source"
            )
            await self._set_state(collection_id, status="error", error=message)
            raise BadRequestError(message) from None

    async def _push(self, collection_id: str, message: str | None = None) -> PushReport:
        """The push proper, under the collection's sync lock (see :meth:`push`)."""
        coll = await self._colls.get(collection_id)
        if coll is None:
            raise NotFoundError(f"collection {collection_id!r} not found")
        source = coll.source
        if source is None:
            raise BadRequestError(f"collection {collection_id!r} has no source to push")
        if source.layout == "wiki":
            # Second guard after the model's (task 3.2 step B): a stored row the validator
            # no longer allows (written by an older build) still refuses here, naming why.
            raise BadRequestError(
                f"collection {collection_id!r}: push is not yet supported for the wiki layout"
            )
        if not source.writable:
            raise BadRequestError(f"collection {collection_id!r} is not writable")
        await self._refuse_stored_source_that_fails_the_write_rules(collection_id, source)
        repo_dir = self._cache_root / collection_id
        if not (repo_dir / ".git").exists():
            raise ConflictError(f"collection {collection_id!r} has no synced cache; sync it before pushing")
        branch = source.branch or await self._pinned_branch(repo_dir)

        secrets: list[str] = []
        try:
            token = await self._resolve_secret(source, secrets)
            plan = await self._pending_plan(coll, source, repo_dir)
            if not plan:
                return PushReport()
            commit_message = message or f"{len(plan)} local document change(s) in {collection_id}"
            # C1 (fix round 2): the whole plan was validated in _pending_plan before this loop; the
            # loop only writes, so a late refusal cannot leave partial writes.
            for rel, body in plan.items():
                path = repo_dir / rel
                if body is None:
                    path.unlink(missing_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(body, encoding="utf-8")
            await self._git(str(repo_dir), ("add", "-A"))
            # The identity is the environment of this one command only (fix round 5): a host
            # without a git user cannot commit, and the host's user would land in the remote.
            await self._git(str(repo_dir), ("commit", "-m", commit_message),
                            env_extra=git_commit_identity_env())
            out, _ = await self._git(str(repo_dir), ("rev-parse", "HEAD"))
            commit = out.strip()
            # The network commands (fetch/push) take the one-shot credential env; the temp
            # files (askpass script / ssh key) are deleted after, as the sync path does.
            temp_files: list[Path] = []
            env_extra = self._credential_env(token, temp_files)
            try:
                report = PushReport()
                if source.push_mode == "pull_request":
                    head = f"primer/{collection_id}/{_utcnow().strftime('%Y%m%dT%H%M%SZ')}"
                    await self._git(str(repo_dir), ("push", "--", "origin", f"HEAD:{head}"), env_extra)
                    report.branch = head
                    repo = git_forge.github_repo(source.url)
                    if repo is not None and token is not None:
                        report.pr = await git_forge.open_github_pr(
                            repo[0], repo[1], base=branch, head=head,
                            title=commit_message, token=token, client=self._forge_client,
                        )
                    elif repo is not None:
                        report.manual = f"pushed branch {head} against {branch}; no secret is configured, open the pull request by hand"
                    else:
                        report.manual = f"pushed branch {head} against {branch}; open the pull request by hand"
                else:
                    await self._check_fast_forward(repo_dir, branch, env_extra)
                    # `--` before the positional refspec (fix round 4): the branch is validated
                    # at the model, and this keeps it out of option position anyway.
                    await self._git(str(repo_dir), ("push", "--", "origin", f"HEAD:{branch}"), env_extra)
            finally:
                for p in temp_files:
                    try:
                        os.unlink(p)
                    except FileNotFoundError:
                        pass
            await self._reset_pending(collection_id)
            report.commit = commit
            logger.info(
                "git push for collection %s: %s (%s)", collection_id, commit[:12], source.push_mode or "direct",
            )
            return report
        except Exception as exc:
            message = _redact(str(exc), secrets)
            logger.warning("git push for collection %s failed: %s", collection_id, message)
            if message != str(exc):
                # the resolved secret made it into the message: report the redacted one only
                raise type(exc)(message) from None
            raise

    async def _check_fast_forward(self, repo_dir: Path, branch: str, env_extra: dict[str, str]) -> None:
        """Fetch ``branch`` and refuse when the remote tip is not in our history: a non-fast-forward is a
        conflict that asks for a sync first, never a force push (spec 3.4)."""
        await self._git(str(repo_dir), ("fetch", "--", "origin", branch), env_extra)
        base, _ = await self._git(str(repo_dir), ("merge-base", "HEAD", "FETCH_HEAD"))
        tip, _ = await self._git(str(repo_dir), ("rev-parse", "FETCH_HEAD"))
        if base.strip() != tip.strip():
            raise ConflictError(
                f"the remote branch {branch!r} has moved since the last sync; sync the collection before pushing"
            )

    async def _pending_plan(self, coll: Collection, source: CollectionSource, repo_dir: Path) -> dict[str, str | None]:
        """The authoritative pending set: repo-relative file path -> new body (None = delete).

        The collection's documents diffed against the cache repo's working tree (the last synced
        state): a mirrored document maps to its ``meta.git.path`` file, a local document to
        ``subdir + path + '.md'``, and a repo file no document maps to is a delete. Directory
        nodes the sync created (empty body, no ``meta.git``, has children) map to no file.
        """
        docs = await self._current_documents(collection_id=coll.id)
        parent_ids = {d.parent_id for d in docs.values()}
        plan: dict[str, str | None] = {}
        for doc in docs.values():
            if _is_reserved(source, doc.path):
                continue  # the platform's own document (spec 4.2): a push never sends it
            body = await self._content.get(doc.id) or ""
            if self._is_directory_node(doc, parent_ids, body):
                continue
            git_meta = (doc.meta or {}).get("git")
            rel = git_meta["path"] if git_meta and git_meta.get("path") else (
                (f"{source.subdir}/{doc.path}" if source.subdir else doc.path) + ".md"
            )
            # C1 (fix rounds 1-2): rel can come from the client-writable document meta; the WHOLE plan
            # is validated (string shape + on-disk identity) before any file op, so a refused path
            # changes nothing.
            _unsafe_repo_path(repo_dir, rel, f"document {doc.path!r}")
            if self._read_file(repo_dir, rel) != body:
                plan[rel] = body
        prefix = f"{source.subdir}/" if source.subdir else ""
        for rel in self._iter_files(repo_dir, prefix, source.include):
            doc_path = _document_path(rel[len(prefix):])
            if doc_path is not None and doc_path not in docs:
                if _is_reserved(source, doc_path):
                    continue  # never delete a repository file under a reserved prefix (spec 4.2)
                # a delete target is a walked repository file (safe by construction); the same
                # whole-plan validation runs on it, so the loop below only writes.
                _unsafe_repo_path(repo_dir, rel, f"the repository file {rel!r}")
                plan[rel] = None
        return plan

    @staticmethod
    def _is_directory_node(doc: Document, parent_ids: set[str | None], body: str) -> bool:
        """A node the sync created for a directory: it maps to no file. A user document with the same shape
        (an empty page that gained children) is skipped the same way.
        shortcut: an empty document WITH children is never materialised on push; its children and the
        directory node itself survive a round-trip sync, so nothing content-bearing is lost.
        """
        return doc.id in parent_ids and not (doc.meta or {}).get("git") and body == ""

    @staticmethod
    def _read_file(repo_dir: Path, rel: str) -> str | None:
        """The repository file's text, or None: absent, unreadable, or unsafe (fix round 2, C1: the
        same containment as the plan checks; an unsafe path reads as absent)."""
        path = repo_dir / rel
        try:
            _unsafe_repo_path(repo_dir, rel, "the repository file")
            return path.read_text(encoding="utf-8")
        except (BadRequestError, OSError, UnicodeDecodeError):
            return None

    @staticmethod
    def _iter_files(repo_dir: Path, prefix: str, include: list[str]) -> list[str]:
        """Every working-tree file below ``prefix`` matching an include glob (the sync's document set)."""
        out: list[str] = []
        for root, dirs, files in os.walk(repo_dir):
            dirs[:] = [d for d in dirs if d != ".git"]
            for name in files:
                rel = Path(root).relative_to(repo_dir).as_posix() + "/" + name
                if not rel.startswith(prefix):
                    continue
                if any(_glob_match(p, rel[len(prefix):]) for p in include):
                    out.append(rel)
        return out

    async def _reset_pending(self, collection_id: str) -> None:
        """A push landed: the authoritative pending set is empty now."""
        fresh = await self._colls.get(collection_id)
        if fresh is None or fresh.source is None or fresh.source.state.pending_changes == 0:
            return
        await self._colls.patch_if(
            collection_id, None,
            where={("access", "rev"): [fresh.access.rev]},
            set_paths={("source", "state", "pending_changes"): 0},
        )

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
            temp_files.append(Path(path))  # M5 (fix round 1): registered before the write, a failed write still removes it
            with os.fdopen(fd, "w") as f:
                f.write(token)
            os.chmod(path, 0o600)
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
                # `--` ends option parsing before the positional url/dir (fix round 4): a value
                # in option position is command execution. The clone never takes submodules.
                args: list[str] = ["clone", "--single-branch", "--no-recurse-submodules"]
                if source.branch:
                    args += ["--branch", source.branch]
                args += ["--", source.url, str(repo_dir)]
                await self._git(None, tuple(args), env_extra)
                if source.branch is None:
                    # pin the remote's default branch so later fetches name it
                    out, _ = await self._git(
                        str(repo_dir), ("rev-parse", "--abbrev-ref", "HEAD")
                    )
                    await self._git(str(repo_dir), ("config", "primer.branch", out.strip()))
            else:
                branch = source.branch or await self._pinned_branch(repo_dir)
                # `--` before the positional refspec: a branch-shaped value must not be
                # parsed as an option (fix round 4).
                await self._git(
                    str(repo_dir), ("fetch", "--", "origin", branch), env_extra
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
        stdin: bytes | None = None,
        binary: bool = False,
    ) -> tuple[str | bytes, str]:
        """One git command; (stdout, stderr), or ProviderError on failure/timeout (the shared
        runner, on the syncer's own timeout)."""
        return await _run_git(
            cwd, args, env_extra=env_extra, strict=strict,
            stdin=stdin, binary=binary, timeout=self._timeout,
        )

    # ---- planning --------------------------------------------------------

    async def _blob_bodies(self, repo_dir: Path, shas: set[str]) -> dict[str, bytes]:
        """The blobs' raw bytes from the OBJECT STORE (fix round 2, C1): one ``git cat-file --batch``
        call, so no working-tree path -- a committed symlink included -- is ever read or followed."""
        return await _blob_bodies_raw(repo_dir, shas, timeout=self._timeout)

    async def _map_tree(
        self, source: CollectionSource, collection_id: str, commit: str
    ) -> tuple[dict[str, _NewDoc], list[str]]:
        """The new document set: one node per included REGULAR file (plus directory nodes), computed
        before any write. Fix round 2, C1: a committed symlink (mode 120000) is recorded in
        ``skipped`` and never read, and every body comes from the git object (one ``cat-file --batch``
        call) instead of the working tree, so no file-system path is followed."""
        repo_dir = self._cache_root / collection_id
        # -z: NUL-separated, unquoted paths, so names with spaces or non-ASCII survive
        out, _ = await self._git(str(repo_dir), ("ls-tree", "-r", "-z", "HEAD"))
        blobs: dict[str, tuple[str, str]] = {}
        for entry in out.split("\0"):
            if not entry:
                continue
            meta, sep, path = entry.partition("\t")
            if not sep:
                continue
            parts = meta.split()
            if len(parts) == 3 and parts[1] == "blob":
                blobs[path] = (parts[0], parts[2])  # mode, blob sha

        bodies = await self._blob_bodies(repo_dir, {sha for _mode, sha in blobs.values()})

        new_docs: dict[str, _NewDoc] = {}
        skipped: list[str] = []
        prefix = f"{source.subdir}/" if source.subdir else ""
        for repo_path, (mode, blob_sha) in sorted(blobs.items()):
            if not repo_path.startswith(prefix):
                continue
            rel = repo_path[len(prefix):]
            if not any(_glob_match(p, rel) for p in source.include):
                continue
            doc_path_peek = _document_path(rel)
            if doc_path_peek and _is_reserved(source, doc_path_peek):
                # a reserved document (the platform's own, spec 4.2): it is never
                # imported, so the apply below neither rewrites nor deletes it.
                skipped.append(rel)
                logger.info(
                    "git sync %s: %s is under a reserved prefix; skipped",
                    collection_id, rel,
                )
                continue
            if mode not in ("100644", "100755"):
                # a committed symlink (120000) or any other non-regular entry: it would be followed
                # from the working tree, so it is never read and never becomes a document.
                skipped.append(rel)
                logger.info(
                    "git sync %s: %s has mode %s in the repository (not a regular file); skipped",
                    collection_id, rel, mode,
                )
                continue
            doc_path = _document_path(rel)
            if not doc_path:
                skipped.append(rel)
                logger.info("git sync %s: no slug path for %s; skipped", collection_id, rel)
                continue
            raw = bodies.get(blob_sha)
            if raw is None:
                raise ProviderError(f"git sync {collection_id}: the blob of {rel!r} is missing from the repository")
            try:
                body = raw.decode("utf-8")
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
        self,
        collection_id: str,
        new_docs: dict[str, _NewDoc],
        commit: str,
        source: CollectionSource,
    ) -> SyncReport:
        """Create, update and delete so the tree equals the plan, parents before children, children before parents on delete.

        A reserved prefix's documents (spec 4.2) are left exactly as stored: the plan
        never rewrites or deletes them, whatever the repository's tree holds."""
        report = SyncReport(commit=commit)
        current = await self._current_documents(collection_id)

        for path in sorted(set(new_docs) - set(current), key=lambda p: p.count("/")):
            if _is_reserved(source, path):
                continue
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
            if _is_reserved(source, path):
                continue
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
            if _is_reserved(source, path):
                continue  # the platform's own document: the repository's tree does not own it (spec 4.2)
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


__all__ = [
    "GitCollectionSyncer", "PushReport", "SyncReport",
    "default_cache_root", "configure_git_cache_root", "get_sync_lock",
    "materialize_commit_files",
]
