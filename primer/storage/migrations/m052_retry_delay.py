"""Migration 52: a stored provider's retry settings become a delay between retries and a backoff after them.

``retry_backoff_seconds`` was the first wait of a doubling backoff and ``retry_backoff_max_seconds`` its ceiling. The
first is now the wait after every retry failed, so what a row stored there moves to ``retry_delay_seconds`` (the old
default becomes the new one), and the ceiling goes. A row that has a delay is left as it is.
"""

from __future__ import annotations

from typing import Any

from pydantic import ConfigDict, Field

from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable
from primer.model.except_ import NotFoundError
from primer.storage.migrations._rows import iter_rows

_OLD_DEFAULT_WAIT_S = 1.0
_DELAY_S = 5.0
_BACKOFF_S = 300.0


class _Row(Identifiable):
    """Migration-local view: the limits; the rest of the row rides."""

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    limits: dict[str, Any] | None = Field(default=None)


# A class's name selects its storage table.
class LLMProvider(_Row): ...


class EmbeddingProvider(_Row): ...


class CrossEncoderProvider(_Row): ...


class SpeechToTextProvider(_Row): ...


class TextToSpeechProvider(_Row): ...


PROVIDERS: tuple[type[_Row], ...] = (
    LLMProvider, EmbeddingProvider, CrossEncoderProvider, SpeechToTextProvider, TextToSpeechProvider,
)


def new_limits(stored: dict[str, Any]) -> dict[str, Any]:
    """``stored`` with the new retry settings; every other limit as it was."""
    wait = stored.get("retry_backoff_seconds")
    kept = {k: v for k, v in stored.items() if k != "retry_backoff_max_seconds"}
    return {
        **kept,
        "retry_delay_seconds": _DELAY_S if wait is None or wait == _OLD_DEFAULT_WAIT_S else wait,
        "retry_backoff_seconds": _BACKOFF_S,
    }


class M052RetryDelay:
    """Move every stored provider to the delay and backoff settings."""

    version = 52
    description = "Move the stored providers to a retry delay and a backoff"

    async def apply(self, sp: StorageProvider) -> None:
        for model in PROVIDERS:
            rows = sp.get_storage(model)
            async for row in iter_rows(rows):
                if not row.limits or "retry_delay_seconds" in row.limits:
                    continue
                try:
                    # Only the limits are written: the row also holds the provider's key.
                    await rows.patch_if(
                        row.id, {"limits": new_limits(row.limits)},
                        where={("limits", "retry_delay_seconds"): [None]},
                    )
                except NotFoundError:
                    pass


__all__ = ["M052RetryDelay"]
