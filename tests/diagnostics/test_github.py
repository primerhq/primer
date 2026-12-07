"""Unit tests for primer.diagnostics.github (self-repair Task 5).

The fakes: a fake ``gh`` and a wrapping fake ``git`` on a controlled PATH
(the wrapper logs each argv and rewrites github.com URLs to a local test
repo), plus a fake git credential helper wired through the GIT_CONFIG_*
env vars. The token the helper answers with must never appear in any argv
the module runs or in any return value.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from primer.diagnostics.github import (
    GitHubStatus,
    github_status,
    issue_link,
    open_issue,
    open_pull_request,
)

UPSTREAM = "primerhq/primer"
TOKEN = "supersecrettoken123"
LOGIN = "fakeuser"
PR_URL = "https://github.com/primerhq/primer/pull/42"
ISSUE_URL = "https://github.com/primerhq/primer/issues/43"
DIFF = (
    "diff --git a/fix.txt b/fix.txt\n"
    "new file mode 100644\n"
    "index 0000000..e69de29\n"
    "--- /dev/null\n"
    "+++ b/fix.txt\n"
    "@@ -0,0 +1 @@\n"
    "+fixed by primer self-repair\n"
)

_GH_SCRIPT = """#!/bin/bash
echo "$*" >> {log}
case "$1" in
  auth) [ "{logged_in}" = "1" ] && exit 0; exit 1 ;;
  api) if [ "$2" = "user" ]; then echo "{login}"; exit 0; fi; exit 1 ;;
  repo) [ "$2" = "fork" ] && exit 0; exit 1 ;;
  pr) [ "$2" = "create" ] && echo "{pr_url}"; exit 0 ;;
  issue) [ "$2" = "create" ] && echo "{issue_url}"; exit 0 ;;
  *) exit 1 ;;
esac
"""

_GIT_SCRIPT = """#!/bin/bash
echo "$*" >> {log}
args=()
for a in "$@"; do
  case "$a" in
    https://github.com/*) a="{local}" ;;
  esac
  args+=("$a")
done
exec "{git}" "${{args[@]}}"
"""

_CRED_SCRIPT = """#!/bin/bash
cat >> {log}
if [ "$1" = "get" ]; then
  echo "username={login}"
  echo "password={token}"
fi
exit 0
"""

# A git that always fails, with a planted secret on its stderr.
_FAILING_GIT = """#!/bin/bash
echo "error: remote said Bearer plantedsecret9999" >&2
exit 1
"""


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    """An httpx stand-in: records each request and answers like the GitHub API."""

    requests: list[dict] = []

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    async def post(
        self,
        url: str,
        *,
        json: dict | None = None,
        headers: dict | None = None,
        **_: object,
    ) -> _FakeResponse:
        type(self).requests.append({"url": url, "json": json, "headers": headers or {}})
        if url.endswith("/forks"):
            return _FakeResponse(201, {"full_name": f"{LOGIN}/primer"})
        if url.endswith("/pulls"):
            return _FakeResponse(201, {"number": 42, "html_url": PR_URL})
        if url.endswith("/issues"):
            return _FakeResponse(201, {"html_url": ISSUE_URL})
        return _FakeResponse(404, {})

    async def get(self, url: str, **kwargs: object) -> _FakeResponse:
        type(self).requests.append({"url": url, "json": None, "headers": kwargs.get("headers") or {}})
        return _FakeResponse(200, {})

    async def aclose(self) -> None:
        pass

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


@pytest.fixture
def local_fork(tmp_path: Path) -> Path:
    """A local git repo standing in for the fork (branch main, one file)."""
    src = tmp_path / "fork"
    src.mkdir()
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }

    def run(*args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=src, env=env, check=True, capture_output=True
        )

    run("init", "-b", "main")
    (src / "hello.txt").write_text("hello\n", encoding="utf-8")
    run("add", "-A")
    run("-c", "user.name=test", "-c", "user.email=test@test.local", "commit", "-m", "base")
    return src


def _install(
    tmp_path: Path,
    local_fork: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    with_gh: bool,
    logged_in: bool = True,
) -> dict[str, Path]:
    """A PATH holding the fake bins (and only them) plus the fake credential helper."""
    real_git = shutil.which("git")
    assert real_git is not None
    bin_dir = tmp_path / "bins"
    bin_dir.mkdir()
    gh_log = tmp_path / "gh.argv"
    git_log = tmp_path / "git.argv"
    cred_log = tmp_path / "cred.request"
    if with_gh:
        (bin_dir / "gh").write_text(
            _GH_SCRIPT.format(
                log=gh_log,
                login=LOGIN,
                logged_in="1" if logged_in else "0",
                pr_url=PR_URL,
                issue_url=ISSUE_URL,
            ),
            encoding="utf-8",
        )
    (bin_dir / "git").write_text(
        _GIT_SCRIPT.format(log=git_log, git=real_git, local=f"file://{local_fork}"),
        encoding="utf-8",
    )
    helper = tmp_path / "cred-helper"
    helper.write_text(
        _CRED_SCRIPT.format(log=cred_log, login=LOGIN, token=TOKEN), encoding="utf-8"
    )
    for script in list(bin_dir.iterdir()) + [helper]:
        script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(helper))
    monkeypatch.setenv("CRED_LOG", str(cred_log))
    return {"gh_log": gh_log, "git_log": git_log, "cred_log": cred_log}


def _lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def _no_secret(*texts: str) -> None:
    for text in texts:
        assert TOKEN not in text, text


# ---------------------------------------------------------------------------
# github_status
# ---------------------------------------------------------------------------


def test_status_with_no_gh_reports_the_git_credential(
    tmp_path: Path, local_fork: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = _install(tmp_path, local_fork, monkeypatch, with_gh=False)
    status = github_status()
    assert status == GitHubStatus(
        gh_installed=False,
        gh_logged_in=False,
        gh_login=None,
        git_credential=True,
        git_login=LOGIN,
    )
    _no_secret(*_lines(info["git_log"]), *status.gh_login or "", status.git_login or "")


def test_status_gh_logged_out(
    tmp_path: Path, local_fork: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = _install(tmp_path, local_fork, monkeypatch, with_gh=True, logged_in=False)
    status = github_status()
    assert status.gh_installed is True
    assert status.gh_logged_in is False
    assert status.gh_login is None
    assert "auth status --hostname github.com" in _lines(info["gh_log"])


def test_status_gh_logged_in(
    tmp_path: Path, local_fork: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = _install(tmp_path, local_fork, monkeypatch, with_gh=True, logged_in=True)
    status = github_status()
    assert status.gh_installed is True
    assert status.gh_logged_in is True
    assert status.gh_login == LOGIN
    gh_lines = _lines(info["gh_log"])
    assert "auth status --hostname github.com" in gh_lines
    assert "api user --jq .login" in gh_lines
    _no_secret(*gh_lines, *status.gh_login or "", status.git_login or "")


# ---------------------------------------------------------------------------
# open_pull_request
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_open_pull_request_via_gh(
    tmp_path: Path, local_fork: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = _install(tmp_path, local_fork, monkeypatch, with_gh=True, logged_in=True)
    url = await open_pull_request(
        upstream=UPSTREAM,
        base_ref="main",
        diff=DIFF,
        branch="sr/fix-branch",
        title="Fix the thing",
        body="the body",
    )
    assert url == PR_URL
    gh_lines = _lines(info["gh_log"])
    # the fork and the pull request go to the upstream repository
    assert f"repo fork {UPSTREAM} --clone=false" in gh_lines
    pr_line = next(l for l in gh_lines if l.startswith("pr create"))
    assert f"--repo {UPSTREAM}" in pr_line
    assert f"--head {LOGIN}:sr/fix-branch" in pr_line
    git_lines = _lines(info["git_log"])
    # a shallow clone of the fork at base_ref (the wrapper rewrites the URL
    # to the local repo before running it, so the log shows the original)
    assert any(
        f"clone --depth 1 --branch main https://github.com/{LOGIN}/primer.git" in l
        for l in git_lines
    ), git_lines
    assert any(l.startswith("apply") for l in git_lines)
    assert "checkout -b sr/fix-branch" in git_lines
    assert any(l.endswith("commit -m Fix the thing") for l in git_lines)
    # the push goes through gh's credential helper
    assert "config credential.helper gh auth git-credential" in git_lines
    assert "push -u origin sr/fix-branch" in git_lines
    # the diff landed on the pushed branch
    out = subprocess.run(
        ["git", "-C", str(local_fork), "show", "sr/fix-branch:fix.txt"],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"},
    ).stdout.decode()
    assert out == "fixed by primer self-repair\n"
    _no_secret(*gh_lines, *git_lines, *_lines(info["cred_log"]), url)


@pytest.mark.asyncio
async def test_open_pull_request_via_git_credential_only(
    tmp_path: Path, local_fork: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = _install(tmp_path, local_fork, monkeypatch, with_gh=False)
    _FakeClient.requests.clear()
    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    url = await open_pull_request(
        upstream=UPSTREAM,
        base_ref="main",
        diff=DIFF,
        branch="sr/fix-branch",
        title="Fix the thing",
        body="the body",
    )
    assert url == PR_URL
    posts = [r for r in _FakeClient.requests if r["url"].endswith(("/forks", "/pulls"))]
    fork_post = next(r for r in posts if r["url"].endswith("/forks"))
    pr_post = next(r for r in posts if r["url"].endswith("/pulls"))
    assert fork_post["url"].endswith(f"/repos/{UPSTREAM}/forks")
    for post in posts:
        # the credential rides only the Authorization header
        assert post["headers"]["Authorization"] == f"Bearer {TOKEN}"
        assert TOKEN not in post["url"]
        assert TOKEN not in str(post["json"])
    assert pr_post["url"].endswith(f"/repos/{UPSTREAM}/pulls")
    assert pr_post["json"]["base"] == "main"
    assert pr_post["json"]["head"] == f"{LOGIN}:sr/fix-branch"
    _no_secret(*_lines(info["git_log"]), url)


@pytest.mark.asyncio
async def test_open_pull_request_redacts_the_body(
    tmp_path: Path, local_fork: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = _install(tmp_path, local_fork, monkeypatch, with_gh=True, logged_in=True)
    planted = "plantedsecret9999"
    url = await open_pull_request(
        upstream=UPSTREAM,
        base_ref="main",
        diff=DIFF,
        branch="sr/fix-branch",
        title="Fix the thing",
        body=f"the upstream key was Bearer {planted}",
    )
    assert url == PR_URL
    _no_secret(*_lines(info["gh_log"]), *_lines(info["git_log"]), planted)
    assert planted not in url


# ---------------------------------------------------------------------------
# open_issue
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_open_issue_via_gh(
    tmp_path: Path, local_fork: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = _install(tmp_path, local_fork, monkeypatch, with_gh=True, logged_in=True)
    url = await open_issue(upstream=UPSTREAM, title="Broken", body="evidence")
    assert url == ISSUE_URL
    issue_line = next(l for l in _lines(info["gh_log"]) if l.startswith("issue create"))
    assert f"--repo {UPSTREAM}" in issue_line
    _no_secret(*_lines(info["gh_log"]), url)


@pytest.mark.asyncio
async def test_open_issue_via_git_credential_only(
    tmp_path: Path, local_fork: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(tmp_path, local_fork, monkeypatch, with_gh=False)
    _FakeClient.requests.clear()
    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    url = await open_issue(
        upstream=UPSTREAM, title="Broken", body=f"key Bearer {TOKEN} leaked"
    )
    assert url == ISSUE_URL
    issue_post = next(r for r in _FakeClient.requests if r["url"].endswith("/issues"))
    assert issue_post["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert issue_post["json"]["title"] == "Broken"
    assert TOKEN not in issue_post["json"]["body"]
    _no_secret(url)


# ---------------------------------------------------------------------------
# error redaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_error_detail_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A logged-in gh plus a git that fails with a planted token on its
    # stderr; the raised error must carry the detail masked.
    from primer.model.except_ import ProviderError

    bin_dir = tmp_path / "bins-redact"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(
        _GH_SCRIPT.format(
            log=tmp_path / "gh-redact.argv",
            login=LOGIN,
            logged_in="1",
            pr_url=PR_URL,
            issue_url=ISSUE_URL,
        ),
        encoding="utf-8",
    )
    (bin_dir / "git").write_text(_FAILING_GIT, encoding="utf-8")
    for script in bin_dir.iterdir():
        script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    with pytest.raises(ProviderError) as excinfo:
        await open_pull_request(
            upstream=UPSTREAM,
            base_ref="main",
            diff=DIFF,
            branch="sr/fix-branch",
            title="t",
            body="b",
        )
    message = str(excinfo.value)
    assert "plantedsecret9999" not in message
    assert "[REDACTED]" in message


# ---------------------------------------------------------------------------
# issue_link
# ---------------------------------------------------------------------------


def test_issue_link_trims_a_long_non_ascii_body() -> None:
    body = "é中" * 5000  # 10,000 chars, 90,000 percent-encoded chars
    url = issue_link(upstream=UPSTREAM, title="Broken thing", body=body)
    assert len(url) <= 8000
    url.encode("ascii")  # fully percent-encoded, a valid URL
    assert url.startswith(
        f"https://github.com/{UPSTREAM}/issues/new?title="
    )
    parts = urlsplit(url)
    assert parts.hostname == "github.com"
    query = parse_qs(parts.query)
    assert query["title"] == ["Broken thing"]
    assert query["body"][0].endswith("(trimmed)")


def test_issue_link_keeps_a_short_body_whole() -> None:
    url = issue_link(upstream=UPSTREAM, title="t", body="short body")
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    assert query["title"] == ["t"]
    assert query["body"] == ["short body"]
    assert "(trimmed)" not in query["body"][0]


def test_issue_link_redacts_the_body() -> None:
    planted = "plantedsecret9999"
    url = issue_link(
        upstream=UPSTREAM, title="t", body=f"the key was Bearer {planted}"
    )
    assert planted not in url
    assert "%5BREDACTED%5D" in url  # [REDACTED] percent-encoded
