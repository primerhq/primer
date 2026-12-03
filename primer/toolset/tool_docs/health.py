"""Docs for the ``health`` toolset: process liveness and database reachability.

Written from the handlers in ``primer/api/routers/health.py``: the
liveness route reads in-process state only (it stays up with the database
gone), while the readiness route issues a real round-trip and answers 503
with the same body shape when the database does not answer.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "health": ToolDoc(
        purpose=(
            "Report whether this API process is alive and serving, with its "
            "scheduler and worker-pool state; it reads in-process state only, "
            "so it answers even when the database is down."
        ),
        when=(
            "Use when you need to check process liveness and how loaded the "
            "scheduler and worker pool are. It proves liveness only, not "
            "database reachability: use health__ready for the database "
            "check."
        ),
        returns=(
            "`{status, version, scheduler, worker_pool, workspaces}`: status "
            "is the constant ok; scheduler carries alive, degraded, "
            "degraded_reason, detail and metrics (degraded_reason names the "
            "degraded condition and detail what a healthy scheduler is, "
            "null when there is nothing to say); worker_pool carries "
            "in_flight, capacity and metrics; workspaces is null when this "
            "process has no workspace registry."
        ),
        errors=(
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning=(
                    "the in-process dispatch timed out; the process is "
                    "responsive but this call was slow; retry"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"status":"ok","version":"2.14.0",'
                    '"scheduler":{"alive":true,"degraded":false,'
                    '"degraded_reason":null,"detail":null,"metrics":{}},'
                    '"worker_pool":{"in_flight":2,"capacity":8},"workspaces":null}'
                ),
            ),
            ToolExample(
                args={},
                returns="error route-tool-timeout: generated REST dispatch timed out",
            ),
        ),
    ),
    "ready": ToolDoc(
        purpose=(
            "Check that the database answers a real round-trip, with the "
            "measured latency in milliseconds."
        ),
        when=(
            "Use when you need to verify database reachability before "
            "depending on stored state. Unlike the liveness probe it issues "
            "an actual query: it answers a 200 with status ready when the "
            "round-trip succeeds, and a 503 with the same body shape when it "
            "does not."
        ),
        returns=(
            "`{status, version, checks}`: status is ready or not_ready; "
            "checks.database is `{ok, latency_ms, error}`, with error null on "
            "success and timeout or error on failure."
        ),
        errors=(
            ToolErrorDoc(
                type="unavailable",
                meaning=(
                    "the database round-trip failed or timed out; "
                    "checks.database.error says whether it was timeout or error"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"status":"ready","version":"2.14.0",'
                    '"checks":{"database":{"ok":true,"latency_ms":1.8,"error":null}}}'
                ),
            ),
            ToolExample(
                args={},
                returns=(
                    'error unavailable: {"status":"not_ready","version":"2.14.0",'
                    '"checks":{"database":{"ok":false,"latency_ms":2500.0,"error":"timeout"}}}'
                ),
            ),
        ),
    ),
}
