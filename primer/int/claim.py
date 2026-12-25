from __future__ import annotations
from abc import ABC, abstractmethod
from collections.abc import Awaitable, AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any


class ClaimKind(StrEnum):
    SESSION = "session"
    TRIGGER = "trigger"
    TOOL_CALL = "tool_call"
    COLLECTION_SYNC = "collection_sync"


@dataclass(frozen=True)
class Lease:
    kind: ClaimKind
    entity_id: str
    claimed_by: str
    claimed_at: datetime
    expires_at: datetime
    attempt_count: int
    last_error: str | None
    work_priority: int = 0


@dataclass(frozen=True)
class ParkRequest:
    """Request to park an entity instead of completing/failing its turn.

    Set on :class:`ReleaseOutcome` when a session turn hits a yielding
    tool. The claim adapter's ``on_release`` writes these into the
    entity row's park columns (parked_status='parked') and the engine
    drops the lease, so the parked entity is not re-claimed until the
    resume event re-arms it.
    """

    parked_state: dict[str, Any]
    parked_event_key: str
    parked_until: datetime | None
    parked_at: datetime
    # Multi-event park: the full set of keys the session waits on (any one
    # firing wakes it). None for the common single-event park.
    parked_event_keys: list[str] | None = None
    # A graph re-park: the ``resume_event_payloads`` keys the resume that built it read from its claim-time row, all
    # drained. The session adapter carries every OTHER entry whose key the new park still waits on (a reply accepted
    # while the resume ran) and makes the row ``resumable``. None (every first park): nothing is carried.
    drained_reply_keys: frozenset[str] | None = None


#: Claim priorities (lower is claimed first). A priority is a scheduling contract, and the TOOL_CALL arm sites must say
#: which one they mean.
CLAIM_PRIORITY_OPERATOR = 10  #: an operator asked for it (trigger seeding)
CLAIM_PRIORITY_RESUME = 50    #: resume-from-park (``mark_resumable``'s default), and every TOOL_CALL arm
CLAIM_PRIORITY_FRESH = 100    #: fresh work (``upsert``'s default)


@dataclass(frozen=True)
class ReleaseOutcome:
    success: bool
    requeue_after: timedelta | None = None
    last_error: str | None = None
    drop_lease: bool = False
    park: ParkRequest | None = None
    # When True, on_release leaves the entity's park columns (parked_status, parked_state, parked_event_keys, parked_at)
    # untouched; it still bumps turn_no on success (the session adapter's preserve-park branch). Used by the
    # pause-while-parked path: the operator paused a resumable session, so the lease drops but the park is retained for
    # a later /resume to replay. Mutually exclusive with ``park`` (which re-parks instead).
    preserve_park: bool = False
    # When True, the ENGINE gives the lease back (drop it with ``drop_lease``, or requeue it) and does NOT call the
    # kind's ``adapter.on_release`` at all: the entity row is not read or written. For a lease that never reached its
    # handler. Any ``on_release`` is wrong there: the session adapter's non-park branch would clear a resumable
    # session's park and bump ``turn_no`` for a turn that never ran. Lease-neutral on a requeue: ``attempt_count`` and
    # ``last_error`` are left as they were, and so is ``next_attempt_at`` unless ``requeue_after`` is given. Cannot be
    # combined with ``park`` or ``preserve_park``.
    entity_noop: bool = False
    # Fields the adapter writes onto the entity in the SAME fenced release transaction, as one field-scoped
    # ``Storage.patch_if``. Which keys an adapter accepts is its own contract; ``ToolCallClaimAdapter`` validates them
    # PER BRANCH. Any other key, or a value the model refuses, FAILS THE TASK terminally (through the same fence) rather
    # than raising inside the release transaction, and a handler can never overwrite ``state``, ``claim_token`` or
    # ``finished_at``.
    entity_update: Mapping[str, Any] | None = None
    # The per-claim token the releaser holds. ``ToolCallClaimAdapter`` writes the entity only
    # while the row still carries it, and refuses the write when it is ``None``: a ``None``
    # token never matches, so a token-less release cannot move a row someone else now owns.
    claim_token: str | None = None
    # A TRIGGER claim's due tick (the ``scheduled_for`` of its last fire): ``TriggerClaimAdapter.on_release`` advances
    # ``next_fire_at`` from it, not from the release's clock, so a tick that passed while the fire ran is still due to
    # the next claim. ``None``: from the release's clock.
    fired_tick: datetime | None = None

    def __post_init__(self) -> None:
        if self.entity_noop and (self.park is not None or self.preserve_park):
            raise ValueError("ReleaseOutcome(entity_noop=True) cannot carry a park or preserve_park")
        if self.entity_noop and (self.entity_update or self.claim_token is not None):
            # A lease-only release never reaches the adapter, so a fenced entity write (an entity_update, or the
            # claim_token that fences one) would be silently dropped: that is a caller bug, refused here.
            raise ValueError("ReleaseOutcome(entity_noop=True) cannot carry an entity_update or a claim_token")


@dataclass(frozen=True)
class PostReleaseWake:
    """Optional signal ``ClaimAdapter.on_release`` returns to ask the ENGINE to wake something else AFTER this release's
    own transaction commits. The engine owns transaction boundaries, adapters don't: an adapter calling worker-layer
    code directly would run that write on a SEPARATE connection that could commit BEFORE the release's own transaction
    does, so a worker claiming the newly-resumable session could observe THIS release's own entity-state write in a
    stale, pre-commit state. Returning this signal defers the wake until the engine's transaction has fully committed
    (see ``ClaimEngine.bind_post_release_hook``).

    ``required_terminal_task_ids`` is the optional post-commit readiness fence used by tool-call batches. The adapter
    cannot safely decide that it released the last sibling inside its READ COMMITTED transaction: two final siblings can
    each still see the other's uncommitted row. It returns the batch ids with every terminal release, and the hook
    re-reads them after commit before waking the session. An empty tuple keeps the unconditional-wake contract.

    Accepted crash window: if the process dies AFTER the release's transaction commits but BEFORE the hook runs, the
    task goes terminal but the session is never woken: the boot and leader-periodic reconciliation
    (``primer.claim.tool_wait_reconcile``) re-arms any tool_wait park whose batch is already terminal.
    """

    session_id: str
    event_key: str
    payload: dict[str, Any]
    required_terminal_task_ids: tuple[str, ...] = ()


class EligibilityReadError(Exception):
    """The entity behind a lease could not be read to decide its eligibility: the storage read, or the decode of the
    row.

    Raised by :func:`read_for_eligibility` with the original error as its ``__cause__``. The in-memory engine catches
    THIS and nothing else around :meth:`ClaimAdapter.is_eligible`: an unreadable row is skipped for that claim, while a
    programming error in an adapter propagates out of ``claim_due``.
    """


async def read_for_eligibility(storage: Any, entity_id: str) -> Any:
    """``storage.get(entity_id)`` for :meth:`ClaimAdapter.is_eligible`, any failure of the read or of the row's decode raised
    as :class:`EligibilityReadError` (``None`` for a missing row is an answer, not a failure)."""
    try:
        return await storage.get(entity_id)
    except Exception as exc:  # noqa: BLE001 - every failure of the read is the read's, whatever the backend raised
        raise EligibilityReadError(f"{type(exc).__name__}: {exc}") from exc


class ClaimAdapter(ABC):
    kind: ClaimKind
    entity_table: str

    def work_priority_sql(self, *, schema: str | None = None) -> str:
        """SQL over entity alias e; NULL refuses an invalid/missing source."""
        return "0"

    async def work_priority(self, entity_id: str) -> int:
        """Authoritative snapshot at arm time; platform work defaults to zero."""
        return 0

    def priority_snapshot_guard_sql(self) -> str:
        """Optional source fence on a priority-enabled claim (entity e, lease l)."""
        return "TRUE"

    async def priority_snapshot_matches(self, entity_id: str, priority: int) -> bool:
        """In-process equivalent of priority_snapshot_guard_sql."""
        return True

    @abstractmethod
    def eligibility_sql(self, *, schema: str | None = None) -> str:
        """The claim query's predicate over an entity row aliased ``e``.

        ``schema`` qualifies any other table the predicate reads; an adapter that reads only ``e`` ignores it.
        """

    async def is_eligible(self, entity_id: str, now: datetime) -> bool:
        """The in-process twin of :meth:`eligibility_sql`: whether a lease of this entity may be claimed at ``now``.

        The Postgres engine applies :meth:`eligibility_sql` in the claim query; the in-memory engine asks this instead,
        for every lease that is otherwise due. The two are one rule in two languages and must agree (a parity test runs
        both).

        An adapter answers False for a missing entity. One that cannot read its entity answers True (the lease stays
        claimable). Read the entity through :func:`read_for_eligibility` so a failed read or decode reaches the engine
        as :class:`EligibilityReadError`.
        """
        return True

    async def on_claim(self, conn, lease: Lease) -> None:
        """Called by the engine once per lease it claims, after the lease is stamped with ``lease.claimed_by`` and
        before it is handed to the claiming worker.

        Default: no-op. The session adapter overrides it: the claiming worker's own id is stamped onto the row
        field-scoped and fenced, on the claim's own connection. The write keeps the adapter's release-branch discipline:
        one field-scoped ``Storage.patch_if`` fenced on the row's current state, never a whole-document update. A hook
        that raises fails the claim; the leases it already stamped are re-claimed at their TTL.
        """
        return

    @abstractmethod
    async def on_release(
        self, conn, entity_id: str, *, outcome: ReleaseOutcome,
    ) -> "PostReleaseWake | None": ...

    def entity_indexes(self, qualified_table: str) -> list[str]:
        """Return ``CREATE INDEX`` statements backing this adapter's queries.

        Default: none. Adapters whose eligibility SQL (or the bus
        listener's lookups) filter on JSONB fields override this to
        declare backing indexes; the Postgres engine creates them
        idempotently alongside the entity table. ``qualified_table`` is
        the schema-qualified table name to target. Each statement MUST be
        ``CREATE INDEX IF NOT EXISTS`` so creation is safe to repeat and
        race with peer processes.
        """
        return []

    def dead_lease_sql(self) -> str | None:
        """SQL predicate marking a lease of this kind as garbage, or ``None`` (the default).

        A predicate over an EXISTING entity row aliased ``e`` (like :meth:`eligibility_sql`), true when the entity is
        finished and its lease can never usefully be claimed again. The engine adds the missing-entity case itself, so
        the predicate never has to name it. ``None`` opts the kind out: nothing of it is ever pruned, missing entities
        included. :meth:`is_dead` is the same rule, missing entity included, for engines with no SQL, and the two must
        agree.
        """
        return None

    async def is_dead(self, entity_id: str) -> bool:
        """The in-process twin of :meth:`dead_lease_sql`: the entity is missing or finished.

        An adapter that cannot read its entity (it has no storage) answers False: the in-memory engine then
        KEEPS the lease, which is the conservative answer. It does not change what the SQL predicate says,
        which a Postgres engine evaluates in the database regardless of the adapter's storage.
        """
        return False


class ClaimEngine(ABC):
    # Binding is optional and post-construction (class-level default, same shape as every other bind_* setter). The
    # engine never imports the worker-layer function the hook calls; the pool/factory closes over whatever
    # storage/engine references THAT needs and hands the engine only a plain callable.
    _post_release_hook: (
        "Callable[[PostReleaseWake], Awaitable[None]] | None"
    ) = None

    def bind_post_release_hook(
        self, hook: "Callable[[PostReleaseWake], Awaitable[None]] | None",
    ) -> None:
        """Bind the callable invoked after ``release()``'s own transaction
        commits, when an adapter's ``on_release`` returns a
        :class:`PostReleaseWake`. See that class's own docstring for why
        this exists instead of an adapter calling worker code directly.
        """
        self._post_release_hook = hook

    @abstractmethod
    async def claim_due(
        self, worker_id: str, *, max_count: int, kinds: list[ClaimKind] | None = None,
        max_work_priority: int | None = None,
    ) -> list[Lease]:
        """Claim up to ``max_count`` due leases and return them.

        ``kinds`` restricts eligibility to a subset of adapters (default ``None`` = every registered kind). The worker
        pool calls this twice per iteration when a reserved tool-call slice is configured: once excluding
        ``ClaimKind.TOOL_CALL`` for general capacity, once restricted to it for the reserve, so a burst of tool-call
        tasks cannot starve session/trigger claiming.
        """
        ...

    @abstractmethod
    async def heartbeat(
        self, worker_id: str, kind_ids: list[tuple[ClaimKind, str]],
    ) -> list[tuple[ClaimKind, str]]: ...

    @abstractmethod
    async def release(self, lease: Lease, *, outcome: ReleaseOutcome) -> None: ...

    @abstractmethod
    async def mark_resumable(
        self, kind: ClaimKind, entity_id: str, *, priority: int = CLAIM_PRIORITY_RESUME,
    ) -> None: ...

    @abstractmethod
    async def watch_ready(self) -> AsyncIterator[tuple[ClaimKind, str]]:
        """Yield ``(kind, entity_id)`` for each claim that just became ready.

        A wake-up hint only: claimers must still poll, because wakes sent while
        a watcher is down are lost. A backend whose subscription can be lost
        (a LISTEN connection) raises :class:`~primer.model.except_.ListenConnectionLost`
        when it is, after yielding everything received before the loss; the
        consumer re-subscribes by calling this again
        (``WorkerPool._engine_bus_loop`` does).
        """
        ...

    @abstractmethod
    async def upsert(
        self, kind: ClaimKind, entity_id: str, *, priority: int = CLAIM_PRIORITY_FRESH,
        next_attempt_at: datetime | None = None,
    ) -> None: ...

    @abstractmethod
    async def delete_lease(self, kind: ClaimKind, entity_id: str) -> None: ...

    async def has_lease(self, kind: ClaimKind, entity_id: str, *, work_priority: int | None = None) -> bool:
        """Whether a lease ROW exists for ``(kind, entity_id)``: armed, claimed or expired.

        Distinct from :meth:`has_live_lease`, which is true only while a worker holds an unexpired claim. A row that
        exists is work in the queue (an unclaimed one waits for the next free worker, an expired one is reclaimed once
        its entity is eligible). The absence of a row is what a lost claim actually looks like.

        Concrete, not abstract, and the default is ``True`` on purpose: callers use this to decide whether something is
        stuck and may act destructively, so an engine that cannot answer must make them do nothing.
        """
        return True

    async def lease_exists(self, kind: ClaimKind, entity_ids: Sequence[str]) -> set[str]:
        """The subset of ``entity_ids`` that has a lease ROW of ``kind``: armed, claimed or expired.

        The batch form of :meth:`has_lease` (one query, not one per id), for a caller deciding which of a set of QUEUED
        entities still needs arming.

        Concrete, not abstract, and the default is ALL of ``entity_ids`` on purpose: the caller acts on the ids that are
        NOT in the answer (it arms them), so an engine that cannot answer must make it do nothing.
        """
        return set(entity_ids)

    async def prune_dead_leases(self, kind: ClaimKind) -> int:
        """Delete lease rows of ``kind`` whose entity is missing or finished; return how many.

        "Dead" is the adapter's call (:meth:`ClaimAdapter.dead_lease_sql` / :meth:`~ClaimAdapter.is_dead`);
        a kind whose adapter does not define one is never pruned. A lease a worker currently holds
        (claimed and unexpired) is never deleted: its holder's release owns it. Concrete, with a
        default of ``0``: an engine that cannot answer prunes nothing.
        """
        return 0

    async def has_live_lease(self, kind: ClaimKind, entity_id: str) -> bool:
        """Whether a worker currently holds an unexpired lease on (kind, entity_id).

        This is the only honest "a turn is running right now" signal in the system. ``sessions.turn_no`` is not one: it
        is bumped on RELEASE, so a first turn that has been executing for hours still reads 0.

        Concrete, not abstract, and the default is ``True`` on purpose. The sole caller is
        :class:`~primer.bus.scheduler_tasks.StuckSessionSweeper`, whose failure mode is ending a session out from under
        a live worker. An engine that cannot answer must make the sweeper do nothing.
        """
        return True
