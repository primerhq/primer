"""The typed refusal of a payload over a size cap; its own module because ``primer.model.except_`` is a CRLF file."""

from __future__ import annotations

from primer.model.except_ import PrimerError


class PayloadTooLargeError(PrimerError):
    """HTTP 413 ``/errors/payload-too-large``; exactly one of ``limit_bytes`` or ``limit_entries`` names the cap."""

    def __init__(
        self,
        message: str,
        *,
        limit_bytes: int | None = None,
        limit_entries: int | None = None,
    ) -> None:
        super().__init__(message)
        self.limit_bytes = limit_bytes
        self.limit_entries = limit_entries

    @property
    def problem_extensions(self) -> dict[str, object]:
        """The machine-readable code and the cap, matching the body-limit middleware's 413."""
        extensions: dict[str, object] = {"code": "payload_too_large"}
        if self.limit_bytes is not None:
            extensions["limit_bytes"] = self.limit_bytes
        if self.limit_entries is not None:
            extensions["limit_entries"] = self.limit_entries
        return extensions


__all__ = ["PayloadTooLargeError"]
