"""``aclose`` for the adapters that build their SDK client on first use."""

from typing import Any


class ClosesSdkClient:
    """Closes ``self._client``. List it before the ``LLM`` base, whose own ``aclose`` does nothing."""

    _client: Any

    async def aclose(self) -> None:
        """Close the SDK client, which releases its httpx pool. Idempotent."""
        if self._client is not None:
            await self._client.close()
            self._client = None
