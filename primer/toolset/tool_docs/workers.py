"""Docs for the ``workers`` toolset: worker observability and lifecycle.

Written from the handlers in ``primer/api/routers/workers.py``: the reads
are public, the mutating tools are admin-only, drain is a no-op for unknown
ids, and only dead workers can be removed.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "list_workers": ToolDoc(
        purpose=(
            "List the registered workers with their host, capacity, last "
            "heartbeat and status."
        ),
        when=(
            "Use when you need to see which workers are alive and which are "
            "draining or dead. No role is required for this read; the "
            "mutating worker tools are admin-only."
        ),
        returns=(
            "`{items: [...]}`: one row per worker, `{id, host, pid, label, "
            "capacity, started_at, last_heartbeat, status, in_flight}`, with "
            "status active, draining or dead; in_flight is null when the "
            "worker has never reported a load, which is unknown, not idle."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the worker registry; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"items":[{"id":"worker-api-1","host":"api-7d9f4c8b","pid":412,'
                    '"label":null,"capacity":8,"started_at":"2026-12-01T06:00:00Z",'
                    '"last_heartbeat":"2026-12-03T09:59:58Z","status":"active",'
                    '"in_flight":2}]}'
                ),
            ),
            ToolExample(
                args={},
                returns="error backend-error: internal error",
            ),
        ),
    ),
    "worker_lane_stats": ToolDoc(
        purpose=(
            "Report per-lane task counters from this process's own "
            "instruments: tasks, duration sum and duration count per worker, "
            "lane kind and outcome."
        ),
        when=(
            "Use when you need the numbers behind the workers view, not a "
            "Prometheus scrape. The figures are per process, so a "
            "multi-process deployment reports each process separately."
        ),
        returns=(
            "`{items: [...]}`: one row per (worker, kind, status) "
            "combination, `{worker, kind, status, tasks, "
            "duration_sum_seconds, duration_count}`."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while collecting the instruments; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"items":[{"worker":"worker-api-1","kind":"turn","status":"ok",'
                    '"tasks":142.0,"duration_sum_seconds":388.4,"duration_count":142.0}]}'
                ),
            ),
            ToolExample(
                args={},
                returns="error backend-error: internal error",
            ),
        ),
    ),
    "drain_worker": ToolDoc(
        purpose=(
            "Mark a worker as draining so the other workers take over its "
            "sessions at the next turn boundary; the worker keeps finishing "
            "what it has started."
        ),
        when=(
            "Use when you are about to stop a worker for maintenance or "
            "scale it down. Admins only. An unknown id is answered the same "
            "as a successful drain (a no-op), so a repeated call is safe."
        ),
        returns=(
            "Nothing: an empty response means the worker is marked draining "
            "(or the id is unknown, which is the same no-op)."
        ),
        errors=(
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while marking the worker; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"worker_id": "worker-api-1"},
                returns="(no content)",
            ),
            ToolExample(
                args={"worker_id": "worker-api-1"},
                returns="error forbidden: Your role does not allow this.",
            ),
        ),
    ),
    "purge_dead_workers": ToolDoc(
        purpose=(
            "Remove every dead worker from the registry in one call; active "
            "and draining workers are never touched."
        ),
        when=(
            "Use when you need to clear the tombstones that accumulate "
            "after workers stop heart-beating. Admins only. To remove one "
            "specific dead worker, use workers__delete_worker."
        ),
        returns="`{removed}`: the number of dead worker rows removed.",
        errors=(
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while removing the rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns='{"removed":3}',
            ),
            ToolExample(
                args={},
                returns="error forbidden: Your role does not allow this.",
            ),
        ),
    ),
    "delete_worker": ToolDoc(
        purpose=(
            "Remove one dead worker from the registry. A worker that is still "
            "registered in this process reappears within one heartbeat, so a "
            "row deleted here can come back if a peer marked it dead wrongly."
        ),
        when=(
            "Use when you need to remove a single accumulated tombstone. "
            "Admins only. It refuses a worker that is not dead: drain it "
            "and let it be reaped first. Removing every dead worker at "
            "once is workers__purge_dead_workers."
        ),
        returns="Nothing: an empty response means the worker is removed.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no registered worker has that id",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the worker is active or draining, not dead",
            ),
            ToolErrorDoc(type="forbidden", meaning="the caller is not an admin"),
        ),
        examples=(
            ToolExample(
                args={"worker_id": "worker-api-2"},
                returns="(no content)",
            ),
            ToolExample(
                args={"worker_id": "worker-api-1"},
                returns=(
                    "error conflict: Worker 'worker-api-1' is 'active', not dead; "
                    "only dead workers can be removed. Drain it and let it be "
                    "reaped first."
                ),
            ),
        ),
    ),
}
