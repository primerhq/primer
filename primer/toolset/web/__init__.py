"""The built-in ``web`` toolset (:func:`build_web_toolset`): ``web_search``, ``web_fetch``, ``http_request`` and, with a
workspace, ``download``.

Immutable: the code is the source of truth (no config row), and the provider takes a copy of its registry.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx

from primer.common.netguard import guarded_async_client
from primer.toolset.internal import InternalToolsetProvider
from primer.toolset.web.tools import (
    DEFAULT_DOWNLOAD_TIMEOUT_SECONDS,
    DownloadArgs,
    HttpMethod,
    HttpRequestArgs,
    WebFetchArgs,
    WebSearchArgs,
    make_download_descriptor,
    make_download_handler,
    make_http_request_descriptor,
    make_http_request_handler,
    make_web_fetch_descriptor,
    make_web_fetch_handler,
    make_web_search_descriptor,
    make_web_search_handler,
)


if TYPE_CHECKING:
    from primer.api.registries.workspace_registry import WorkspaceRegistry
    from primer.web_fetch.service import WebFetchService
    from primer.web_search.service import WebSearchService


_DEFAULT_RESPONSE_BODY_BYTE_CAP = 1_000_000  # 1 MB
_DEFAULT_DOWNLOAD_BYTE_CAP = 100_000_000  # 100 MB


def build_web_toolset(
    *,
    web_search_service: "WebSearchService",
    web_fetch_service: "WebFetchService",
    toolset_id: str = "web",
    http_client: httpx.AsyncClient | None = None,
    response_body_byte_cap: int = _DEFAULT_RESPONSE_BODY_BYTE_CAP,
    workspace_registry: "WorkspaceRegistry | None" = None,
    download_byte_cap: int = _DEFAULT_DOWNLOAD_BYTE_CAP,
    download_timeout_seconds: float = DEFAULT_DOWNLOAD_TIMEOUT_SECONDS,
) -> InternalToolsetProvider:
    """Construct the ``web`` toolset.

    ``web_search_service`` and ``web_fetch_service`` are required. Without ``http_client``, ``http_request`` uses a
    guarded client that refuses internal addresses on every connection; a long-lived app should pass a shared one and
    close it. Responses are cut at ``response_body_byte_cap`` (1 MB, ``"truncated": true``).

    ``download`` is registered only with a ``workspace_registry`` (it writes into the workspace). It stops at
    ``download_byte_cap`` (100 MB, nothing written; a call's ``max_bytes`` only lowers it) and at
    ``download_timeout_seconds`` in all (300 s: the client's timeout is per operation, so a dripping body never trips
    it). The caller sets both, not the agent; neither is wired from configuration.
    """
    chosen_client: httpx.AsyncClient = (
        http_client if http_client is not None else guarded_async_client(timeout=30.0)
    )

    registry: dict[str, tuple] = {
        "web_search": (
            make_web_search_descriptor(toolset_id),
            make_web_search_handler(web_search_service),
        ),
        "web_fetch": (
            make_web_fetch_descriptor(toolset_id),
            make_web_fetch_handler(web_fetch_service),
        ),
        "http_request": (
            make_http_request_descriptor(toolset_id),
            make_http_request_handler(
                http_client=chosen_client,
                response_body_byte_cap=response_body_byte_cap,
            ),
        ),
    }
    # Only with a workspace layer; requires_workspace=True keeps it out of chat context and off the MCP surface.
    if workspace_registry is not None:
        registry["download"] = (
            make_download_descriptor(toolset_id),
            make_download_handler(
                http_client=chosen_client,
                workspace_registry=workspace_registry,
                byte_cap=download_byte_cap,
                timeout_seconds=download_timeout_seconds,
            ),
        )
    return InternalToolsetProvider(toolset_id, registry)


__all__ = [
    "DownloadArgs",
    "HttpMethod",
    "HttpRequestArgs",
    "WebFetchArgs",
    "WebSearchArgs",
    "build_web_toolset",
]
