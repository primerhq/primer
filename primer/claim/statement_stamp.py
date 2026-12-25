"""When the claim statement ran, for the caller that awaits ``claim_due``.

The lease expiry is stamped from the START of the statement, so a worker's staleness clock must start there too, and the
caller sees only before the call (which includes the pool wait) and after it (which includes the ``on_claim`` hooks).
The engine records the moment its statement returned, between the two, in this context variable; the pool awaits
``claim_due`` in its own task so the value is visible after the call, and falls back to its pre-call stamp when an
engine leaves None.
"""

from __future__ import annotations

from contextvars import ContextVar

claim_statement_at: ContextVar[float | None] = ContextVar("claim_statement_at", default=None)
