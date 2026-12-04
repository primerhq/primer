"""Connect timeout on every adapter (Part 2 T50, AG-M16).

``connect_timeout_seconds`` did nothing on OpenChat and OpenRouter (``create()`` was not bounded) nor on Ollama and Gemini
(their SDKs send the request on the first iteration, which only the stall timeout bounded).
"""

from __future__ import annotations

import asyncio

import pytest

from primer.model.except_ import ProviderTimeoutError
from tests.llm.test_adapter_characterization import _ADAPTERS, _Wire, _collect, _provider, _route


class TestConnectTimeout:
    @pytest.mark.parametrize("kind", ["openchat", "openrouter", "ollama", "gemini", "anthropic", "openresponses"])
    async def test_a_slow_upstream_fails_with_connect_timeout_within_the_bound(self, monkeypatch, kind) -> None:
        async def slow(self, request):
            self.requests.append(request)
            await asyncio.sleep(60.0)  # a cold model load that never answers within the test
            return self.http.Response(500)

        monkeypatch.setattr(_Wire, "handle", slow)
        wire = _route(monkeypatch, kind, [])
        # D-A3-04: request_timeout_seconds=None (the point of this test: the
        # stall window must not fire) is a write only while a generation
        # deadline stays on, so the total budget carries it; at 300 s it
        # never fires inside the 15 s guard.
        prov = _provider(kind, connect_timeout_seconds=0.2, request_timeout_seconds=None, total_timeout_seconds=300.0, max_retries=0)
        # The outer bound is only a hang guard: it also covers the SDK's cold start (lazy imports, its
        # platform probe on the default thread pool), which on a loaded CI runner used up a 1.5 s window
        # before the 0.2 s connect bound ever started. The upstream never answers inside it, so a broken
        # connect timeout still fails here (TimeoutError, not ProviderTimeoutError).
        with pytest.raises(ProviderTimeoutError) as caught:
            await asyncio.wait_for(_collect(_ADAPTERS[kind](prov), kind), 15.0)
        assert caught.value.code == "connect_timeout"
        # At most one: no retry. Zero is possible on a cold CI worker, where the SDK's lazy imports use up the 0.2 s before the request is sent.
        assert len(wire.requests) <= 1
