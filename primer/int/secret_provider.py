"""Secret providers: resolve named secrets at runtime, so a value never lives in a template row.

The default ``store`` backend reads the ``Secret`` table, then the process env; ``env`` reads env variables.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from pydantic import SecretStr

if TYPE_CHECKING:
    from primer.access.person import Person


class SecretProvider(ABC):
    """Backend-agnostic resolver for named secrets."""

    @abstractmethod
    async def initialize(self) -> None:
        """Open any backend connections. Idempotent."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release backend resources. Idempotent."""

    @abstractmethod
    async def get_secret(
        self, name: str, *, identity: "Person | None" = None
    ) -> SecretStr | None:
        """The value, or ``None`` if absent (a backend failure raises); the store backend needs ``identity`` to hold
        ``read`` (``None``: public rows).
        """
