"""Audit-row bookkeeping for external tool calls. Every write of an ``ExternalToolCall`` status goes through
:func:`resolve_external_row`: the result path (``completed``), the cancels (``cancelled``) and the read surface's lazy
timeout (``timed_out``). It is one guarded write, so the first terminal status a row reaches is the one it keeps.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from pydantic_core import to_jsonable_python

from primer.model.except_ import NotFoundError
from primer.model.external_tool import ExternalToolCall, ExternalToolCallStatus

logger = logging.getLogger(__name__)


async def resolve_external_row(
    storage: Any,
    row_id: str,
    *,
    status: ExternalToolCallStatus,
    result: Any,
    is_error: bool,
    replace_timed_out: bool = False,
) -> ExternalToolCall | None:
    """Move one ``pending`` row to ``status`` with ONE ``patch_if`` applied only while it is still ``pending``, so two
    writers racing on a call cannot overwrite each other; it writes only ``status``, ``result``, ``is_error`` and
    ``resolved_at``.

    ``replace_timed_out``, for a writer whose park step won, also replaces a ``timed_out`` the lazy sweep wrote after
    the park moved on. Returns the row, or ``None`` when the guard rejected (whoever moved it wrote its terminal status,
    which stands). Raises on a storage error (``NotFoundError`` for a missing row). The patch is JSON-encoded as a
    whole-row write is (NaN and infinities become ``null``); a ``result`` JSON cannot hold raises and writes nothing.
    """
    patch = to_jsonable_python(
        {
            "status": status,
            "result": result,
            "is_error": is_error,
            "resolved_at": datetime.now(UTC),
        },
        inf_nan_mode="null",
    )
    return await storage.patch_if(
        row_id, patch, where={"status": ["pending", "timed_out"] if replace_timed_out else ["pending"]},
    )


async def flip_external_row(
    storage: Any,
    *,
    row_id: str | None,
    status: ExternalToolCallStatus,
    result: Any,
    is_error: bool = True,
    replace_timed_out: bool = False,
) -> None:
    """Best-effort resolve of an external call's audit row (``replace_timed_out``: see :func:`resolve_external_row`).
    The park/pending slot is the execution source of truth; a missing or already-resolved row must never fail the
    surrounding flow. The write is :func:`resolve_external_row`: a row that already left ``pending`` keeps its status, a
    missing row is silent, and any other error is logged and swallowed.
    """
    if not row_id:
        return
    try:
        await resolve_external_row(
            storage, row_id, status=status, result=result, is_error=is_error, replace_timed_out=replace_timed_out,
        )
    except NotFoundError:
        return
    except Exception:  # noqa: BLE001 - audit row is best-effort
        logger.exception("external tool call row flip failed for %r", row_id)


__all__ = ["flip_external_row", "resolve_external_row"]
