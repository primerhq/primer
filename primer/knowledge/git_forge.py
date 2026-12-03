"""The forge client for git-backed collections (spec 3.4).

``pull_request`` mode pushes a branch and opens a pull request against the collection's branch
through the forge's API. GitHub is the supported forge in this release; the token comes from the
collection's source secret. The token rides ONLY the ``Authorization`` header: never the URL, the
request body or an error message (spec 3.3 -- the value never reaches an argv, a log line or an
agent). A remote that is not a GitHub URL gets the branch pushed and a message saying to open the
request by hand.
"""
from __future__ import annotations

import re
from typing import Any

import httpx

from primer.model.except_ import ProviderError

_GITHUB_RX = re.compile(
    r"(?:https?://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?$"
)
_API = "https://api.github.com"


def github_repo(url: str) -> tuple[str, str] | None:
    """``(owner, repo)`` when ``url`` is a GitHub remote (https, ssh or scp form), else ``None``."""
    m = _GITHUB_RX.search(url)
    if m is None:
        return None
    return m.group(1), m.group(2)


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
    """POST the pull request to ``/repos/{owner}/{repo}/pulls``.

    Returns ``{"number", "url"}``. The token is in the ``Authorization`` header only; a failed
    call raises :class:`ProviderError` with the status code, never the request or the token.
    ``client`` is the injected transport (the tests fake it); without one a client is opened and
    closed around the call.
    """
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=30.0)
    try:
        resp = await client.post(
            f"{_API}/repos/{owner}/{repo}/pulls",
            json={"base": base, "head": head, "title": title},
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
