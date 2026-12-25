"""The forge client of git-backed collections: ``pull_request`` mode pushes a branch and opens a pull request through
the forge's API. GitHub only: another remote gets the branch and a message to open the request by hand. The token is in
the ``Authorization`` header only, never in the URL, the body, an argv, a log line or an error message.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

from primer.model.except_ import ProviderError

_API = "https://api.github.com"
# GitHub refuses a pull request title longer than 256 characters with a bare 422; the generated
# commit message is truncated to the limit instead (M6, fix round 1).
_TITLE_LIMIT = 256


def github_repo(url: str) -> tuple[str, str] | None:
    """``(owner, repo)`` when ``url`` is a github.com remote (https, ssh or scp form), else ``None``. The host must BE
    github.com: a search over the whole URL parsed any remote whose tail happened to end in a GitHub-shaped path.
    """
    url = url.strip()
    if url.startswith("git@github.com:"):
        tail = url[len("git@github.com:"):]
    else:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https", "ssh") or parts.hostname != "github.com":
            return None
        tail = parts.path.lstrip("/")
    tail = tail.removesuffix(".git")
    owner, sep, repo = tail.partition("/")
    if not sep or not owner or not repo or "/" in repo:
        return None
    return owner, repo


async def open_github_pr(
    owner: str,
    repo: str,
    *,
    base: str,
    head: str,
    title: str,
    token: str,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """POST the pull request to ``/repos/{owner}/{repo}/pulls``. Returns ``{"number", "url"}``. The token is in the
    ``Authorization`` header only; a failed call raises :class:`ProviderError` with the status code, never the request
    or the token.
    """
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=30.0)
    try:
        resp = await client.post(
            f"{_API}/repos/{owner}/{repo}/pulls",
            json={"base": base, "head": head, "title": title[:_TITLE_LIMIT]},
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            },
        )
        if resp.status_code >= 300:
            # No body: a rejected request need not echo anything, and echoing it would risk a
            # log line carrying the payload (spec 3.3).
            raise ProviderError(f"the forge refused the pull request: HTTP {resp.status_code}")
        data = resp.json()
        return {"number": data["number"], "url": data["html_url"]}
    finally:
        if own_client:
            await client.aclose()


__all__ = ["github_repo", "open_github_pr"]
