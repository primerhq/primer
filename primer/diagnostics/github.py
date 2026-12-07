"""GitHub helpers for the self-repair loop (spec 5.5, plan Task 5).

``github_status`` reports whether ``gh`` is installed and logged in and
whether git has a stored credential for github.com. ``open_pull_request``
forks the upstream repository under the logged-in account, makes a shallow
clone of the fork at the base ref in a temporary directory on the server,
applies the verified diff, commits and pushes the branch, and opens a pull
request against upstream. ``open_issue`` opens an issue on the upstream
repository. ``issue_link`` needs no login and returns a prefilled
``issues/new`` URL.

The push always happens from a temporary clone on the server, never from a
workspace (spec 10.4). ``gh`` is used when logged in; otherwise the stored
git credential goes through the GitHub API with the credential kept in the
``Authorization`` header only. Every body is redacted with ``redact_text``
before it leaves the process, and every subprocess runs with prompts
disabled and a timeout.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote
from typing import Any

import httpx

from primer.knowledge.git_forge import open_github_pr
from primer.model.except_ import ProviderError
from primer.observability.span_redaction import redact_text

_API = "https://api.github.com"
# GitHub refuses a title longer than 256 characters with a bare 422.
_TITLE_LIMIT = 256
# GitHub rejects issues/new URLs well beyond this length; stay far under.
_ISSUE_LINK_LIMIT = 8000
_TRIM_NOTE = "(trimmed)"
_GH_TIMEOUT = 30.0
_GIT_FAST_TIMEOUT = 30.0
_GIT_SLOW_TIMEOUT = 300.0


@dataclass(frozen=True)
class GitHubStatus:
    """The local GitHub login situation (never a token value)."""

    gh_installed: bool
    gh_logged_in: bool
    gh_login: str | None
    git_credential: bool
    git_login: str | None


def github_status() -> GitHubStatus:
    """Whether ``gh`` is installed and logged in, and whether git has a
    stored credential for github.com. Returns login names, never a token.
    """
    gh_installed = shutil.which("gh") is not None
    gh_logged_in = False
    gh_login: str | None = None
    if gh_installed:
        gh_logged_in = (
            _run(
                ["gh", "auth", "status", "--hostname", "github.com"],
                timeout=_GH_TIMEOUT,
            ).returncode
            == 0
        )
        if gh_logged_in:
            gh_login = _gh_login_name()
    git_login, _password = _git_credential()
    return GitHubStatus(
        gh_installed=gh_installed,
        gh_logged_in=gh_logged_in,
        gh_login=gh_login if gh_logged_in else None,
        git_credential=git_login is not None,
        git_login=git_login,
    )


async def open_pull_request(
    *,
    upstream: str,
    base_ref: str,
    diff: str,
    branch: str,
    title: str,
    body: str,
) -> str:
    """Fork, apply ``diff`` on a shallow clone of the fork, push ``branch``
    and open a pull request against ``upstream``. Returns the PR URL.

    Uses ``gh`` when logged in (the push goes through ``gh auth
    git-credential``); otherwise the stored git credential through the
    GitHub API, where it stays in the ``Authorization`` header only.
    """
    owner, repo = _split_upstream(upstream)
    title = redact_text(title)
    body = redact_text(body)
    if _gh_authenticated():
        login = _gh_login_name()
        if login is None:
            raise ProviderError(
                "gh reports a login but could not name it; rerun gh auth status"
            )
        _fork_via_gh(upstream)
        with tempfile.TemporaryDirectory(prefix="primer-sr-pr-") as tmp:
            _prepare_and_push(
                tmp, login, repo, base_ref, diff, branch, title, gh_credential=True
            )
            url = _gh_create_pr(upstream, base_ref, login, branch, title, body, tmp)
        return url
    username, token = _git_credential()
    _require_credential(username, token)
    await _fork_via_api(owner, repo, username, token)
    with tempfile.TemporaryDirectory(prefix="primer-sr-pr-") as tmp:
        _prepare_and_push(
            tmp, username, repo, base_ref, diff, branch, title, gh_credential=False
        )
    data = await open_github_pr(
        owner,
        repo,
        base=base_ref,
        head=f"{username}:{branch}",
        title=title,
        token=token,
    )
    return data["url"]


async def open_issue(*, upstream: str, title: str, body: str) -> str:
    """Open an issue on the upstream repository. Returns the issue URL."""
    owner, repo = _split_upstream(upstream)
    title = redact_text(title)[:_TITLE_LIMIT]
    body = redact_text(body)
    if _gh_authenticated():
        with tempfile.TemporaryDirectory(prefix="primer-sr-issue-") as tmp:
            body_file = Path(tmp) / "issue-body.md"
            body_file.write_text(body, encoding="utf-8")
            result = _run_checked(
                [
                    "gh",
                    "issue",
                    "create",
                    "--repo",
                    upstream,
                    "--title",
                    title,
                    "--body-file",
                    str(body_file),
                ],
                timeout=_GH_TIMEOUT,
                what="the issue",
            )
            return _require_url(result.stdout, "the issue URL")
    username, token = _git_credential()
    _require_credential(username, token)
    return await _create_issue_via_api(owner, repo, title, body, token)


def issue_link(*, upstream: str, title: str, body: str) -> str:
    """A prefilled ``issues/new`` URL for the person to open (no login).

    The URL stays at most ``_ISSUE_LINK_LIMIT`` characters, fully UTF-8
    percent-encoded; when the body is cut, a ``(trimmed)`` note is appended
    to it.
    """
    title = redact_text(title)
    body = redact_text(body)
    prefix = f"https://github.com/{upstream}/issues/new?title="
    body_key = "&body="
    note_enc = quote(_TRIM_NOTE, safe="")
    title_enc = quote(title, safe="")
    # A pathologically long title leaves no room even for the note; shrink
    # the title so the minimum shell fits the limit.
    if len(prefix) + len(title_enc) + len(body_key) + len(note_enc) > _ISSUE_LINK_LIMIT:
        room = _ISSUE_LINK_LIMIT - len(prefix) - len(body_key) - len(note_enc)
        title_enc = quote(title[:_fit_length(title, room)], safe="")
    budget = _ISSUE_LINK_LIMIT - len(prefix) - len(title_enc) - len(body_key)
    full = quote(body, safe="")
    if len(full) <= budget:
        return prefix + title_enc + body_key + full
    kept = _fit_length(body, budget - len(note_enc))
    return prefix + title_enc + body_key + quote(body[:kept] + _TRIM_NOTE, safe="")


# ---------------------------------------------------------------------------
# internals
# ---------------------------------------------------------------------------


def _fit_length(text: str, budget: int) -> int:
    """The longest prefix of ``text`` whose percent-encoding fits ``budget``."""
    if budget <= 0 or not text:
        return 0
    if len(quote(text, safe="")) <= budget:
        return len(text)
    low, high = 0, len(text) - 1
    while low < high:
        mid = (low + high + 1) // 2
        if len(quote(text[:mid], safe="")) <= budget:
            low = mid
        else:
            high = mid - 1
    return low


def _split_upstream(upstream: str) -> tuple[str, str]:
    owner, sep, repo = upstream.strip().partition("/")
    if not sep or not owner or not repo or "/" in repo:
        raise ProviderError(
            f"the upstream repository must be owner/repo, got {upstream!r}"
        )
    return owner, repo


def _run(
    args: list[str],
    *,
    timeout: float,
    cwd: str | Path | None = None,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """A subprocess with prompts disabled and a bound, never a token in argv."""
    env = dict(os.environ)
    env["GH_PROMPT_DISABLED"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            args,
            env=env,
            cwd=cwd,
            input=input,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(
            f"the git/github call timed out after {int(timeout)}s"
        ) from exc


def _run_checked(
    args: list[str],
    *,
    timeout: float,
    what: str,
    cwd: str | Path | None = None,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    result = _run(args, timeout=timeout, cwd=cwd, input=input)
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        # stderr text reaches tool results and logs; the detail is redacted
        # the same way as every other outgoing string.
        first = redact_text(detail[0]) if detail else f"exit {result.returncode}"
        raise ProviderError(f"{what} failed: {first}")
    return result


def _gh_authenticated() -> bool:
    if shutil.which("gh") is None:
        return False
    return (
        _run(
            ["gh", "auth", "status", "--hostname", "github.com"],
            timeout=_GH_TIMEOUT,
        ).returncode
        == 0
    )


def _gh_login_name() -> str | None:
    result = _run(["gh", "api", "user", "--jq", ".login"], timeout=_GH_TIMEOUT)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _git_credential() -> tuple[str | None, str | None]:
    """The ``(username, password)`` git has stored for github.com, or
    ``(None, None)``. The request is piped to ``git credential fill`` with
    prompts off and the password read in-process from the child's stdout,
    so it never rides an argv or a file.
    """
    result = _run(
        ["git", "credential", "fill"],
        timeout=_GH_TIMEOUT,
        input="protocol=https\nhost=github.com\n",
    )
    if result.returncode != 0:
        return None, None
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key] = value
    return values.get("username") or None, values.get("password") or None


def _require_credential(username: str | None, token: str | None) -> None:
    if username is None or token is None:
        raise ProviderError(
            "no GitHub login: log in with gh, or store a token with git credential approve"
        )


def _fork_remote(login: str, repo: str) -> str:
    """The https remote of a fork (the push always goes through it)."""
    return f"https://github.com/{login}/{repo}.git"


def _prepare_and_push(
    tmp: str,
    login: str,
    repo: str,
    base_ref: str,
    diff: str,
    branch: str,
    title: str,
    *,
    gh_credential: bool,
) -> None:
    """Shallow-clone the fork at ``base_ref``, apply ``diff``, commit and
    push ``branch``. The push uses ``gh auth git-credential`` when
    ``gh_credential``, else the stored credential.
    """
    work = Path(tmp) / "work"
    _run_checked(
        [
            "git",
            "clone",
            "--depth",
            "1",
            "--branch",
            base_ref,
            _fork_remote(login, repo),
            str(work),
        ],
        timeout=_GIT_SLOW_TIMEOUT,
        what="the clone of the fork",
    )
    _run_checked(
        ["git", "checkout", "-b", branch],
        timeout=_GIT_FAST_TIMEOUT,
        what="creating the branch",
        cwd=work,
    )
    patch = Path(tmp) / "patch.diff"
    patch.write_text(diff, encoding="utf-8")
    _run_checked(
        ["git", "apply", str(patch)],
        timeout=_GIT_FAST_TIMEOUT,
        what="applying the diff",
        cwd=work,
    )
    _run_checked(
        ["git", "add", "-A"],
        timeout=_GIT_FAST_TIMEOUT,
        what="staging the patch",
        cwd=work,
    )
    _run_checked(
        [
            "git",
            "-c",
            f"user.name={login}",
            "-c",
            f"user.email={login}@users.noreply.github.com",
            "commit",
            "-m",
            title,
        ],
        timeout=_GIT_FAST_TIMEOUT,
        what="committing the patch",
        cwd=work,
    )
    if gh_credential:
        _run_checked(
            ["git", "config", "credential.helper", "gh auth git-credential"],
            timeout=_GIT_FAST_TIMEOUT,
            what="wiring the push credential",
            cwd=work,
        )
    _run_checked(
        ["git", "push", "-u", "origin", branch],
        timeout=_GIT_SLOW_TIMEOUT,
        what="the push of the branch",
        cwd=work,
    )


def _fork_via_gh(upstream: str) -> None:
    """Fork ``upstream`` under the gh login; an existing fork is fine."""
    result = _run(
        ["gh", "repo", "fork", upstream, "--clone=false"], timeout=_GH_TIMEOUT
    )
    if result.returncode == 0:
        return
    output = (result.stdout + result.stderr).lower()
    if "already a fork" in output or "already exists" in output:
        return
    raise ProviderError(f"the fork of {upstream} failed")


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


async def _fork_via_api(owner: str, repo: str, login: str, token: str) -> None:
    """POST ``/repos/{owner}/{repo}/forks`` (an existing fork is fine); a
    pending fork is polled until it is ready. The token rides only the
    Authorization header.
    """
    async with httpx.AsyncClient(timeout=_GH_TIMEOUT) as client:
        resp = await client.post(
            f"{_API}/repos/{owner}/{repo}/forks", headers=_headers(token)
        )
        if resp.status_code in (200, 201):
            return
        if resp.status_code in (409, 422):
            return
        if resp.status_code != 202:
            raise ProviderError(f"the forge refused the fork: HTTP {resp.status_code}")
        # GitHub reports a just-requested fork as pending for a few seconds.
        # shortcut: ten one-second polls; raise the bound if real forks time out
        for _ in range(10):
            await asyncio.sleep(1.0)
            get = await client.get(
                f"{_API}/repos/{login}/{repo}", headers=_headers(token)
            )
            if get.status_code == 200:
                return
        raise ProviderError("the fork was still pending; try again shortly")


async def _create_issue_via_api(
    owner: str, repo: str, title: str, body: str, token: str
) -> str:
    async with httpx.AsyncClient(timeout=_GH_TIMEOUT) as client:
        resp = await client.post(
            f"{_API}/repos/{owner}/{repo}/issues",
            json={"title": title, "body": body},
            headers=_headers(token),
        )
        if resp.status_code >= 300:
            raise ProviderError(
                f"the forge refused the issue: HTTP {resp.status_code}"
            )
        return _issue_url(resp.json())


def _issue_url(data: Any) -> str:
    if isinstance(data, dict) and isinstance(data.get("html_url"), str):
        return data["html_url"]
    raise ProviderError("the forge did not return the issue URL")


def _gh_create_pr(
    upstream: str,
    base_ref: str,
    login: str,
    branch: str,
    title: str,
    body: str,
    tmp: str,
) -> str:
    body_file = Path(tmp) / "pr-body.md"
    body_file.write_text(body, encoding="utf-8")
    result = _run_checked(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            upstream,
            "--base",
            base_ref,
            "--head",
            f"{login}:{branch}",
            "--title",
            title,
            "--body-file",
            str(body_file),
        ],
        timeout=_GH_TIMEOUT,
        what="the pull request",
    )
    return _require_url(result.stdout, "the pull request URL")


def _require_url(output: str, what: str) -> str:
    for line in output.splitlines():
        if line.startswith("http://") or line.startswith("https://"):
            return line.strip()
    raise ProviderError(f"{what} was not found in the gh output")


__all__ = [
    "GitHubStatus",
    "github_status",
    "issue_link",
    "open_issue",
    "open_pull_request",
]
