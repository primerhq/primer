"""DuckDuckGo-backed WebSearchAdapter.

The previous implementation lived at primer.toolset.web.backends.ddg.
This module is its successor; the only substantive changes are:

* Inherits from :class:`primer.web_search.WebSearchAdapter` (an ABC)
  instead of asserting the old structural protocol.
* Constructor accepts a :class:`primer.model.web_search.DuckDuckGoConfig`
  (the discriminator-bearing config row) instead of a raw ``region``
  kwarg. The config carries no fields today; the constructor keeps
  ``region`` as a private attribute defaulting to ``us-en`` for
  consistency with the prior behaviour.
* No changes to the actual DDG call path. ``ddgs`` library call is
  still wrapped in :func:`asyncio.to_thread`; safe_search level
  translation is unchanged.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from primer.web_search.adapter import (
    SafeSearchLevel,
    SearchHit,
    WebSearchAdapter,
    WebSearchUnavailable,
)


if TYPE_CHECKING:
    from primer.model.web_search import DuckDuckGoConfig


logger = logging.getLogger(__name__)


# DDG's library uses ``on`` for the strictest level and ``moderate`` /
# ``off`` for the others; translate from the framework's user-facing
# vocabulary so the public schema stays uniform across backends.
_SAFE_SEARCH_TO_DDG: dict[SafeSearchLevel, str] = {
    "off": "off",
    "moderate": "moderate",
    "strict": "on",
}


class DuckDuckGoAdapter(WebSearchAdapter):
    """Default :class:`WebSearchAdapter`, backed by the `ddgs` library."""

    def __init__(
        self,
        config: "DuckDuckGoConfig",
        *,
        region: str = "us-en",
    ) -> None:
        self._config = config  # carried for future fields
        self._region = region

    async def search(
        self,
        *,
        query: str,
        count: int,
        safe_search: SafeSearchLevel,
    ) -> list[SearchHit]:
        if not query:
            # Defence-in-depth; the WebSearchArgs model already enforces this.
            raise WebSearchUnavailable(
                "DuckDuckGoAdapter: query must be non-empty"
            )
        if count <= 0:
            return []

        ddg_safesearch = _SAFE_SEARCH_TO_DDG[safe_search]
        try:
            raw = await asyncio.to_thread(
                _ddg_text_call,
                query=query,
                max_results=count,
                safesearch=ddg_safesearch,
                region=self._region,
            )
        except Exception as exc:  # noqa: BLE001 -- adapter classifier
            raise _classify_ddg_exception(exc) from exc

        return [_to_hit(item) for item in raw]


# ---- Internals -------------------------------------------------------------


def _ddg_text_call(
    *,
    query: str,
    max_results: int,
    safesearch: str,
    region: str,
) -> list[dict[str, Any]]:
    """Sync wrapper around ``DDGS.text`` for ``asyncio.to_thread``.

    Imported lazily so test modules can patch ``ddgs.DDGS`` without the
    real client being constructed at import time.
    """
    from ddgs import DDGS

    with DDGS() as client:
        return client.text(
            query,
            max_results=max_results,
            safesearch=safesearch,
            region=region,
        )


def _to_hit(item: dict[str, Any]) -> SearchHit:
    """Normalise one DDG result dict into a :class:`SearchHit`.

    DDG result keys are ``title``, ``href``, ``body`` (matching
    :class:`ddgs.results.TextResult`). Older versions occasionally use
    ``url`` or ``snippet`` instead, so accept both spellings.
    """
    title = str(item.get("title") or "")
    url = str(item.get("href") or item.get("url") or "")
    snippet = str(item.get("body") or item.get("snippet") or "")
    return SearchHit(title=title, url=url, snippet=snippet)


# The ddgs library's empty-result error. Keyless search scrapes public
# engines, which often answer repeated queries from one address with a
# rate-limit or a captcha that parses as zero results, so this message
# names that and the API-backed providers instead of the bare error.
_NO_RESULTS_MESSAGE = (
    "DuckDuckGoAdapter: no search engine returned results for this query. "
    "Keyless search scrapes public engines, which often rate-limit or show "
    "a captcha to repeated queries from one address; retry later, or add "
    "an API-backed provider (Tavily, Exa or Firecrawl) in the web search "
    "settings."
)


def _classify_ddg_exception(exc: BaseException) -> WebSearchUnavailable:
    """Translate ``ddgs`` errors into the framework's typed exception.

    Matched by class name and text, without importing ``ddgs`` (the
    module imports it lazily on purpose).
    """
    message = (
        _NO_RESULTS_MESSAGE
        if type(exc).__name__ == "DDGSException"
        and str(exc).startswith("No results found")
        else f"DuckDuckGoAdapter: search failed: {type(exc).__name__}: {exc}"
    )
    return WebSearchUnavailable(
        message,
        cause=exc if isinstance(exc, Exception) else None,
    )


__all__ = ["DuckDuckGoAdapter"]
