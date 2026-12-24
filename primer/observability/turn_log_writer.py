"""Turn log writers (workspace JSONL, storage rows, no-op) and :func:`to_problem_details`.

``_PRIMER_ERROR_MAP`` mirrors :mod:`primer.api.errors` and is copied so this module does not import upward into the api layer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING
from collections.abc import Awaitable, Callable

from primer.common.log import redact_credentials
from primer.model.except_ import (
    AuthenticationError,
    AuthRequiredError,
    BadRequestError,
    ConfigError,
    ContextOverflowUnrecoverable,
    ConflictError,
    ModelNotFoundError,
    NetworkError,
    NotFoundError,
    PrimerError,
    ProviderError,
    RateLimitError,
    ServerError,
    UnsupportedContentError,
    ValidationError,
    WorkspaceUnreachableError,
)
from primer.model.problem_details import ProblemDetails
from primer.model.turn_log import (
    TurnLogEvent,
    TurnLogRecord,
)


if TYPE_CHECKING:
    from primer.int.storage_provider import Storage


logger = logging.getLogger(__name__)


# Mirrors primer/api/errors.py::_PRIMER_ERROR_MAP. Order matters: more
# specific subclasses first so isinstance() walks pick the tightest fit.
_PRIMER_ERROR_MAP: list[tuple[type[PrimerError], int, str, str]] = [
    (BadRequestError, 400, "/errors/bad-request", "Bad Request"),
    (AuthenticationError, 401, "/errors/authentication-failed",
        "Authentication Failed"),
    (AuthRequiredError, 401, "/errors/auth-required",
        "Authentication Required"),
    (ModelNotFoundError, 404, "/errors/model-not-found",
        "Model Not Found"),
    (NotFoundError, 404, "/errors/not-found", "Not Found"),
    (ConflictError, 409, "/errors/conflict", "Conflict"),
    (RateLimitError, 429, "/errors/rate-limited", "Rate Limited"),
    (ValidationError, 422, "/errors/validation-error", "Validation Error"),
    (UnsupportedContentError, 422, "/errors/unsupported-content",
        "Unsupported Content"),
    (ServerError, 502, "/errors/provider-server-error",
        "Provider Server Error"),
    (ProviderError, 502, "/errors/provider-error", "Provider Error"),
    (NetworkError, 504, "/errors/network-error", "Network Error"),
    (WorkspaceUnreachableError, 503, "/errors/workspace-unreachable", "Workspace Unreachable"),
    (ContextOverflowUnrecoverable, 413, "/errors/context-overflow-unrecoverable",
        "Context Overflow Unrecoverable"),
    (ConfigError, 503, "/errors/service-unavailable",
        "Service Unavailable"),
    (PrimerError, 500, "/errors/internal", "Internal Error"),
]


def to_problem_details(exc: BaseException) -> ProblemDetails:
    """A live exception as the ProblemDetails envelope the API handlers produce, served to every reader of the session.

    So it never carries a traceback, and ``detail`` and top-level string ``problem_extensions`` are credential-redacted. Logged
    once under ``error_id``: a mapped ``PrimerError`` subclass as a WARNING, anything else at ERROR with the traceback.
    """
    error_id = uuid.uuid4().hex
    for exc_cls, status, type_uri, title in _PRIMER_ERROR_MAP:
        if isinstance(exc, exc_cls):
            if exc_cls is PrimerError:
                _log_unexpected(error_id, exc)
            else:
                logger.warning(
                    "error_id=%s %s: %s", error_id, type(exc).__name__, exc,
                )
            detail = exc.message if isinstance(exc, PrimerError) else str(exc)
            return ProblemDetails(
                type=type_uri,
                title=title,
                status=status,
                detail=redact_credentials(detail),
                extensions={
                    "exception_class": type(exc).__name__,
                    "error_id": error_id,
                    # Top-level string values get the detail's redaction; nested values pass through unredacted.
                    **{
                        k: redact_credentials(v) if isinstance(v, str) else v
                        for k, v in (
                            getattr(exc, "problem_extensions", None) or {}
                        ).items()
                    },
                },
            )
    _log_unexpected(error_id, exc)
    return ProblemDetails(
        type="/errors/internal",
        title=type(exc).__name__,
        status=500,
        detail=redact_credentials(str(exc)),
        extensions={
            "exception_class": type(exc).__name__,
            "error_id": error_id,
        },
    )


def _log_unexpected(error_id: str, exc: BaseException) -> None:
    logger.error(
        "error_id=%s %s: %s", error_id, type(exc).__name__, exc,
        exc_info=(type(exc), exc, exc.__traceback__),
    )


AppendLine = Callable[[bytes], Awaitable[None]]
ReadExisting = Callable[[], Awaitable[bytes]]
#: ``read_tail(max_bytes)``: the last ``max_bytes`` of the file and whether that is the whole file, or ``None`` when the backend cannot
#: read a tail. Raises like :data:`ReadExisting` (``NotFoundError`` for an absent file).
ReadTail = Callable[[int], Awaitable["tuple[bytes, bool] | None"]]
#: How much of the end of the log a new writer reads to find the last seq (a line longer than this falls back to the full scan).
_TAIL_BYTES = 64 * 1024


def _max_seq(raw: bytes) -> int:
    """The highest ``seq`` of any parsable line of ``raw`` (0 when none)."""
    max_seq = 0
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            seq = int(json.loads(line).get("seq", 0))
        except Exception:  # noqa: BLE001 -- bogus line
            continue
        max_seq = max(max_seq, seq)
    return max_seq


def _last_seq(tail: bytes) -> int | None:
    """The ``seq`` of the last parsable line of a tail that starts mid-line (its first segment is never trusted), else ``None``."""
    lines = tail.decode("utf-8", errors="replace").splitlines()[1:]
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            return int(json.loads(line).get("seq", 0))
        except Exception:  # noqa: BLE001 -- bogus or partial line
            continue
    return None


class TurnLogWriter(ABC):
    """Append one TurnLogEvent at a time; track a per-writer seq counter."""

    @abstractmethod
    async def append(self, event: TurnLogEvent) -> int:
        """Append the event; return the assigned seq."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release resources. Idempotent."""


class BoundedTurnLogWriter(TurnLogWriter):
    """Bound every call of ``inner``, so a turn log over a dead connection cannot hold the turn's exits.

    The first timeout skips every later entry of the turn without touching the connection. Close never raises or hangs; other
    errors pass through.
    """

    def __init__(self, inner: TurnLogWriter, *, timeout_s: float) -> None:
        self._inner = inner
        self._timeout_s = timeout_s
        self._broken = False

    async def append(self, event: TurnLogEvent) -> int:
        if self._broken:
            return 0
        try:
            async with asyncio.timeout(self._timeout_s):
                return await self._inner.append(event)
        except TimeoutError:
            self._broken = True
            logger.warning(
                "turn_log: the workspace did not accept an entry (kind=%s) within %gs; the rest of this turn's entries are skipped",
                getattr(event, "kind", "?"), self._timeout_s,
            )
            return 0

    async def aclose(self) -> None:
        if self._broken:
            return          # the connection was declared dead: closing the inner log would only wait the bound again
        try:
            async with asyncio.timeout(self._timeout_s):
                await self._inner.aclose()
        except TimeoutError:
            self._broken = True
            logger.warning("turn_log: closing the turn log did not finish within %gs; carrying on", self._timeout_s)
        except Exception:  # noqa: BLE001 - best-effort; a close in a finally must not mask the original exception
            logger.exception("turn_log: closing the turn log failed; carrying on")


class NoopTurnLogWriter(TurnLogWriter):
    """No-op writer. Default when no real writer is wired."""

    def __init__(self) -> None:
        self._seq = 0
        self._closed = False

    async def append(self, event: TurnLogEvent) -> int:
        self._seq += 1
        return self._seq

    async def aclose(self) -> None:
        self._closed = True


class WorkspaceTurnLogWriter(TurnLogWriter):
    """JSONL appender over an injected ``append_line``; ``read_existing`` seeds seq after a restart so ``since_seq`` stays right.

    ``read_existing`` returns ``b""`` or raises :class:`NotFoundError` for a missing file. Any other error propagates without
    writing and the next append retries: guessing ``seq=1`` over an existing log would break pagination.
    """

    def __init__(
        self,
        *,
        append_line: AppendLine,
        read_existing: ReadExisting | None = None,
        read_tail: ReadTail | None = None,
    ) -> None:
        self._append = append_line
        self._read = read_existing
        self._read_tail = read_tail
        self._seq = 0
        self._closed = False
        self._bootstrapped = read_existing is None
        self._bootstrap_lock = asyncio.Lock()

    async def _bootstrap(self) -> None:
        """Read existing file (if any) and seed ``_seq`` to ``max(seq)``."""
        if self._bootstrapped:
            return
        # Serialised so a retry after a failed read can't be raced by a
        # concurrent append that would otherwise see the flag and use seq 0.
        async with self._bootstrap_lock:
            if self._bootstrapped:
                return
            assert self._read is not None  # _bootstrapped is True otherwise
            seeded: int | None = None
            if self._read_tail is not None:
                try:
                    got = await self._read_tail(_TAIL_BYTES)
                except NotFoundError:
                    got = (b"", True)
                if got is not None:
                    tail, whole = got
                    # Parsed off the loop: a tail is small, but a loop that serves other sessions never parses log lines.
                    seeded = await asyncio.to_thread(_max_seq if whole else _last_seq, tail)
            if seeded is None:
                try:
                    raw = await self._read()
                except NotFoundError:
                    raw = b""
                seeded = await asyncio.to_thread(_max_seq, raw)
            max_seq = seeded
            self._seq = max_seq
            self._bootstrapped = True

    async def append(self, event: TurnLogEvent) -> int:
        if self._closed:
            raise RuntimeError("append on closed TurnLogWriter")
        await self._bootstrap()
        self._seq += 1
        event_with_seq = event.model_copy(update={"seq": self._seq})
        line = event_with_seq.model_dump_json().encode() + b"\n"
        await self._append(line)
        return self._seq

    async def aclose(self) -> None:
        self._closed = True


class StorageTurnLogWriter(TurnLogWriter):
    """``TurnLogRecord`` rows, one writer per ``(run_id, node_id)``. Seq is in memory: correct for one executor lifetime only."""

    def __init__(
        self,
        *,
        storage: "Storage[TurnLogRecord]",
        run_id: str,
        node_id: str | None = None,
    ) -> None:
        self._storage = storage
        self._run_id = run_id
        self._node_id = node_id
        self._seq = 0
        self._closed = False

    async def append(self, event: TurnLogEvent) -> int:
        if self._closed:
            raise RuntimeError("append on closed TurnLogWriter")
        self._seq += 1
        full = event.model_dump(mode="json")
        payload = {
            k: v for k, v in full.items()
            if k not in (
                "seq", "kind", "ts", "node_id", "iteration",
                "superstep_id", "turn_no",
            )
        }
        rec = TurnLogRecord(
            id=f"tlr-{self._run_id}-{self._node_id or 'graph'}-{self._seq}",
            run_id=self._run_id,
            node_id=self._node_id,
            seq=self._seq,
            kind=event.kind,
            iteration=event.iteration,
            superstep_id=event.superstep_id,
            payload=payload,
            created_at=event.ts,
        )
        await self._storage.create(rec)
        return self._seq

    async def aclose(self) -> None:
        self._closed = True


async def safe_append(writer: TurnLogWriter, event: TurnLogEvent) -> None:
    """Append, swallowing and logging any failure: turn logging is best-effort and must not abort a dispatch or a graph run."""
    try:
        await writer.append(event)
    except Exception:  # noqa: BLE001
        logger.exception(
            "turn_log append failed (kind=%s); continuing",
            getattr(event, "kind", "?"),
        )


__all__ = [
    "AppendLine",
    "BoundedTurnLogWriter",
    "NoopTurnLogWriter",
    "StorageTurnLogWriter",
    "TurnLogWriter",
    "WorkspaceTurnLogWriter",
    "safe_append",
    "to_problem_details",
]
