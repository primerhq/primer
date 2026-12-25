"""SQL builder for the Postgres claim-due query.

:func:`build_claim_query` composes one CTE per adapter (filtering ``leases`` and JOINing the entity table for
eligibility), unions them and drives one ``UPDATE ... RETURNING`` that claims the rows atomically. Binds: $1 max_count,
$2 worker_id, $3 ttl_seconds (text, e.g. ``"60"``), $4 an optional priority ceiling.
"""

from __future__ import annotations

from primer.int.claim import ClaimAdapter


def build_claim_query(
    adapters: dict,  # dict[ClaimKind, ClaimAdapter]
    leases_table: str,
    *,
    schema: str | None = None,
) -> str:
    """Compose the CTEs, the UNION ALL and the final claiming UPDATE.

    ``leases_table`` is schema-qualified (``'"primer"."leases"'``); ``schema`` qualifies entity tables in the JOINs, and
    None needs the search_path to hold the schema.
    """
    order_prefix = "work_priority, "
    qualified_prefix = "l.work_priority, "
    ceiling = " AND ($4::integer IS NULL OR l.work_priority <= $4)"
    empty_ceiling = "AND $4::integer IS NULL "
    returned_priority = "l.work_priority"
    if not adapters:
        # No adapters: a valid no-op UPDATE that returns no rows. It must still reference $1, because claim_due binds
        # all three parameters and Postgres cannot type a bound parameter that appears nowhere (asyncpg raises
        # IndeterminateDatatypeError); the LIMIT gives $1 its type.
        return (
            f"WITH all_cand AS ("
            f"  SELECT kind, entity_id, priority_score, next_attempt_at "
            f"  FROM {leases_table} WHERE FALSE {empty_ceiling}LIMIT $1"
            f") "
            f"UPDATE {leases_table} l "
            f"   SET claimed_by = $2, claimed_at = now(), "
            f"       last_heartbeat_at = now(), "
            f"       expires_at = now() + ($3 || ' seconds')::interval "
            f"  FROM all_cand a "
            f" WHERE l.kind = a.kind AND l.entity_id = a.entity_id "
            f"RETURNING l.kind, l.entity_id, l.claimed_at, l.expires_at, "
            f"          l.attempt_count, l.last_error, {returned_priority}"
        )

    def _entity_ref(entity_table: str) -> str:
        if schema:
            return f'"{schema}"."{entity_table}"'
        return entity_table

    ctes: list[str] = []
    for adapter in adapters.values():
        entity_ref = _entity_ref(adapter.entity_table)
        kind = adapter.kind.value
        snapshot_guard = f" AND ({adapter.priority_snapshot_guard_sql()})"

        def _branch(claim_state: str, alias: str, entity_ref: str = entity_ref, kind: str = kind, adapter: ClaimAdapter = adapter) -> str:
            # Each branch is locked in its own FROM-subquery: FOR UPDATE cannot be applied to a UNION. ``claim_state`` is one of the two disjoint
            # conditions below, each served by its own partial index (leases_unclaimed_by_kind / leases_expiry_by_kind).
            return (
                f"SELECT kind, entity_id, {order_prefix}priority_score, next_attempt_at FROM ("
                f"  SELECT l.kind, l.entity_id, {qualified_prefix}l.priority_score, l.next_attempt_at"
                f"    FROM {leases_table} l"
                f"    JOIN {entity_ref} e ON e.id = l.entity_id"
                f"   WHERE l.kind = '{kind}'"
                f"     AND {claim_state}"
                f"     AND l.next_attempt_at <= now(){ceiling}"
                f"     AND ({adapter.eligibility_sql(schema=schema)}){snapshot_guard}"
                f"   ORDER BY {qualified_prefix}l.priority_score, l.next_attempt_at"
                f"   LIMIT $1 FOR UPDATE OF l SKIP LOCKED"
                f") {alias}"
            )

        # Unclaimed OR expired, as two branches: the OR on one scan could not use the partial index on unclaimed leases. The branches are disjoint, and
        # the best $1 of their union are the best $1 of the old single scan, so the claim is the same set in the same order.
        ctes.append(
            f"{kind}_cand AS ("
            f"{_branch('l.claimed_by IS NULL', 'unclaimed')}"
            f" UNION ALL "
            f"{_branch('l.claimed_by IS NOT NULL AND l.expires_at < now()', 'expired')}"
            f")"
        )

    union_parts = " UNION ALL ".join(
        f"SELECT * FROM {a.kind.value}_cand" for a in adapters.values()
    )

    return (
        f"WITH {', '.join(ctes)}, "
        f"all_cand AS ({union_parts} ORDER BY {order_prefix}priority_score, next_attempt_at LIMIT $1) "
        f"UPDATE {leases_table} l "
        f"   SET claimed_by = $2, claimed_at = now(), "
        f"       last_heartbeat_at = now(), "
        f"       expires_at = now() + ($3 || ' seconds')::interval "
        f"  FROM all_cand a "
        f" WHERE l.kind = a.kind AND l.entity_id = a.entity_id "
        f"RETURNING l.kind, l.entity_id, l.claimed_at, l.expires_at, "
        f"          l.attempt_count, l.last_error, {returned_priority}"
    )
