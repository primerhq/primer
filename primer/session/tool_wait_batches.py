"""The one membership test over a ``parked_state`` blob: which tool_wait batches a park holds, and their task ids
(:func:`batches_referenced_by_park`). A hygiene test fails any new module that reads the batch keys itself.

A batch is one group of tool-call tasks parked together: one per node in ``graph_checkpoint['pending_tool_waits']`` (a
mixed park too), or, on the agent surface, the top-level ``outstanding_task_ids`` / ``notifying_task_ids`` of a ``kind
== "tool_wait"`` blob with no ``graph_checkpoint``. With a checkpoint the top-level lists are a projection across nodes
and are ignored. A batch's key is its first stored id (``outstanding[0]``, else ``notifying[0]``); ids are never split.
A malformed value contributes nothing and never raises.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal

# The blob's own discriminator (``primer.worker.yield_runtime.TOOL_WAIT_PARKED_STATE_KIND``), spelled here so this
# module imports nothing and the claim adapters can use it; the tests build their blobs with ``ToolWaitParkedState``
# itself, so the two cannot drift apart silently.
_TOOL_WAIT_KIND = "tool_wait"


def is_tool_wait_park(blob: Any) -> bool:
    """Whether ``blob`` is the park of a round of tool jobs."""
    return isinstance(blob, Mapping) and blob.get("kind") == _TOOL_WAIT_KIND


def park_has_jobs(blob: Any) -> bool:
    """Whether ``blob`` waits for tool jobs: a round of them, or a graph's classic park beside rounds of its nodes."""
    return is_tool_wait_park(blob) or bool(batches_referenced_by_park(blob))


@dataclass(frozen=True)
class BatchRef:
    """One batch a park references.

    ``node_id`` is the graph node of a graph park's entry and ``None`` for the agent surface (and for a graph entry
    whose stored node id is not a string). ``outstanding_ids`` and ``notifying_ids`` are the batch's task ids in
    stored order and stored form; together they are every task the batch waits on.
    """

    node_id: str | None
    outstanding_ids: tuple[str, ...]
    notifying_ids: tuple[str, ...]


@dataclass(frozen=True)
class StrictBatchRef:
    """One batch plus the exact stored-shape proof used by wake repair.

    The tolerant :class:`BatchRef` contract above is deliberately unchanged.
    ``well_formed`` is false when its source list/pairs contained anything the
    tolerant reader filtered out, or when the combined ids are empty or not
    unique. Repair code must never treat such a projection as complete.
    """

    node_id: str | None
    outstanding_ids: tuple[str, ...]
    notifying_ids: tuple[str, ...]
    well_formed: bool

    @property
    def task_ids(self) -> tuple[str, ...]:
        return self.outstanding_ids + self.notifying_ids


@dataclass(frozen=True)
class StrictMalformedSource:
    """A graph batch source that cannot be represented by a keyed ref."""

    source_index: int
    node_id: str | None
    reason: Literal["entry_not_mapping", "missing_usable_key"]


@dataclass(frozen=True)
class StrictBatchParseResult(Mapping[str, StrictBatchRef]):
    """Keyed strict refs plus bounded metadata for unkeyable sources."""

    batches: dict[str, StrictBatchRef]
    malformed_sources: tuple[StrictMalformedSource, ...] = ()

    def __getitem__(self, key: str) -> StrictBatchRef:
        return self.batches[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.batches)

    def __len__(self) -> int:
        return len(self.batches)

    @property
    def malformed_count(self) -> int:
        return len(self.malformed_sources)


def _ids(value: Any) -> tuple[str, ...]:
    """The string ids of a stored id list; anything else contributes nothing."""
    if not isinstance(value, list | tuple):
        return ()
    return tuple(i for i in value if isinstance(i, str))


def _notifying_ids(value: Any) -> tuple[str, ...]:
    """The ids of a graph entry's ``notifying_results`` (``[id, result]`` pairs; a JSON round trip makes them lists)."""
    if not isinstance(value, list | tuple):
        return ()
    return tuple(
        pair[0] for pair in value
        if isinstance(pair, list | tuple) and pair and isinstance(pair[0], str)
    )


def _add(batches: dict[str, BatchRef], ref: BatchRef) -> None:
    ids = ref.outstanding_ids or ref.notifying_ids
    if ids:
        # Ids are unique within a park, so two batches never share a first id in a well-formed blob; if a broken one
        # does, the first batch stored keeps the key.
        batches.setdefault(ids[0], ref)


def batches_referenced_by_park(blob: Any) -> dict[str, BatchRef]:
    """Every batch ``blob`` (a session's ``parked_state``) references, keyed on the batch's first stored id.

    ``{}`` for no park (``None``), a park that holds no tool_wait batch (a classic agent park, a graph park with no
    co-pending batch), a foreign blob, or a blob with no well-formed batch; a partly malformed blob gives its
    well-formed batches. See the module docstring for the shapes and the key.
    """
    batches: dict[str, BatchRef] = {}
    if not isinstance(blob, dict):
        return batches
    kind = blob.get("kind")
    if kind is not None and kind != _TOOL_WAIT_KIND:
        return batches
    checkpoint = blob.get("graph_checkpoint")
    if checkpoint is not None:
        # A graph park: the entries are the batches, and any top-level lists are their flattened projection.
        entries = checkpoint.get("pending_tool_waits") if isinstance(checkpoint, dict) else None
        if not isinstance(entries, list):
            return batches
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            node_id = entry.get("node_id")
            _add(batches, BatchRef(
                node_id=node_id if isinstance(node_id, str) else None,
                outstanding_ids=_ids(entry.get("outstanding_task_ids")),
                notifying_ids=_notifying_ids(entry.get("notifying_results")),
            ))
        return batches
    if kind == _TOOL_WAIT_KIND:
        _add(batches, BatchRef(
            node_id=None,
            outstanding_ids=_ids(blob.get("outstanding_task_ids")),
            notifying_ids=_ids(blob.get("notifying_task_ids")),
        ))
    return batches


def strict_batches_referenced_by_park(blob: Any) -> StrictBatchParseResult:
    """Return tolerant batch projections annotated with exact-shape validity.

    This is orthogonal to :func:`batches_referenced_by_park`: existing
    liveness callers keep its forgiving behaviour, while reconciliation can
    fail closed instead of mistaking filtered malformed ids for a complete
    batch.
    """

    empty = StrictBatchParseResult({})
    if not isinstance(blob, dict):
        return empty
    kind = blob.get("kind")
    if kind is not None and kind != _TOOL_WAIT_KIND:
        return empty
    sources: list[Any]
    checkpoint = blob.get("graph_checkpoint")
    if checkpoint is not None:
        sources = list(checkpoint.get("pending_tool_waits") or []) if isinstance(checkpoint, dict) else []
    elif kind == _TOOL_WAIT_KIND:
        sources = [blob]
    else:
        return empty
    parsed: list[tuple[str, str | None, tuple[str, ...], tuple[str, ...], bool]] = []
    malformed_sources: list[StrictMalformedSource] = []
    for source_index, source in enumerate(sources):
        if not isinstance(source, dict):
            malformed_sources.append(StrictMalformedSource(
                source_index=source_index,
                node_id=None,
                reason="entry_not_mapping",
            ))
            continue
        if checkpoint is not None:
            raw_out = source.get("outstanding_task_ids")
            raw_notify = source.get("notifying_results")
            out = _ids(raw_out)
            notifying = _notifying_ids(raw_notify)
            out_ok = isinstance(raw_out, list | tuple) and len(out) == len(raw_out)
            notify_ok = isinstance(raw_notify, list | tuple) and all(
                isinstance(pair, list | tuple)
                and len(pair) == 2
                and isinstance(pair[0], str)
                and bool(pair[0])
                for pair in raw_notify
            )
            node_id = source.get("node_id")
            node_ok = isinstance(node_id, str) and bool(node_id)
        else:
            raw_out = source.get("outstanding_task_ids")
            raw_notify = source.get("notifying_task_ids")
            out = _ids(raw_out)
            notifying = _ids(raw_notify)
            out_ok = isinstance(raw_out, list | tuple) and len(out) == len(raw_out)
            notify_ok = isinstance(raw_notify, list | tuple) and len(notifying) == len(raw_notify)
            node_id = None
            node_ok = True
        ids = out + notifying
        key_ids = out or notifying
        if not key_ids:
            malformed_sources.append(StrictMalformedSource(
                source_index=source_index,
                node_id=node_id if isinstance(node_id, str) else None,
                reason="missing_usable_key",
            ))
            continue
        parsed.append((
            key_ids[0],
            node_id if isinstance(node_id, str) else None,
            out,
            notifying,
            (
                out_ok
                and notify_ok
                and node_ok
                and all(bool(task_id) for task_id in ids)
                and len(ids) == len(set(ids))
            ),
        ))
    id_counts = Counter(task_id for _, _, out, notifying, _ in parsed for task_id in (*out, *notifying))
    key_counts = Counter(key for key, *_ in parsed)
    strict: dict[str, StrictBatchRef] = {}
    for key, node_id, out, notifying, locally_well_formed in parsed:
        ref = StrictBatchRef(
            node_id=node_id,
            outstanding_ids=out,
            notifying_ids=notifying,
            well_formed=(
                locally_well_formed
                and key_counts[key] == 1
                and all(id_counts[task_id] == 1 for task_id in (*out, *notifying))
            ),
        )
        if key in strict:
            previous = strict[key]
            strict[key] = StrictBatchRef(
                node_id=previous.node_id,
                outstanding_ids=previous.outstanding_ids,
                notifying_ids=previous.notifying_ids,
                well_formed=False,
            )
        else:
            strict[key] = ref
    return StrictBatchParseResult(
        batches=strict,
        malformed_sources=tuple(malformed_sources),
    )


def task_is_live_for_session(task, session) -> "tuple[bool, str]":
    """Whether a non-terminal ``ToolCallTask`` row is still live for its session, as ``(live, reason)``; the reason
    (empty when live) goes to the row's ``last_error``. The executor's step-1 check and the boot sweep share this rule.
    Duck-typed, as this module stays import-free.

    LIVE: a tool_wait batch of the session's park references the id, or the session has no park blob and the task is
    from its current turn (a crashed mid-turn replay re-emits a byte-identical batch whose park has not applied yet, so
    a QUEUED row must survive). DEAD (terminal FAILED, never queued again): the row is missing, ENDED or
    cancel-requested, its park references no batch with the id, or it has none and the task is older.
    """
    if session is None:
        return False, "the owning session row is missing"
    _status = getattr(session, "status", None)
    _status_value = getattr(_status, "value", _status)
    if _status_value == "ended" or getattr(
        session, "cancel_requested", False,
    ):
        return False, "the owning session ended (or was cancelled) before the task ran"
    park = getattr(session, "parked_state", None)
    if isinstance(park, dict):
        for ref in batches_referenced_by_park(park).values():
            if task.id in ref.outstanding_ids or task.id in ref.notifying_ids:
                return True, ""
        return False, "orphaned: the session's live park no longer references this task"
    if int(getattr(task, "turn_no", -1)) == int(getattr(session, "turn_no", -2)):
        return True, ""
    return False, "orphaned: the task belongs to a turn the session has moved past"


__all__ = [
    "BatchRef",
    "StrictBatchRef",
    "batches_referenced_by_park",
    "is_tool_wait_park",
    "park_has_jobs",
    "strict_batches_referenced_by_park",
    "task_is_live_for_session",
]
