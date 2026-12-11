"""The engine's detach decision (non-blocking waits, Task 2).

A tool that yields parks the turn today; the engine now asks whether that
yield DETACHES (spec 2026-12-11-non-blocking-waits-design.md section 5.2):
a detached one becomes a stored ``SessionWait`` and the call answers at
once, an attached one parks as it always did. What stays attached, per the
owner's decisions: a call made inside a graph node (decision 1 - a node's
flow depends on its node's result, and a node has no conversation to keep
free), ``system__ask_user`` and an approval gate (both wait on the person in
the conversation, and a person's message must never be locked out by them),
and a client tool (decision 3 - the console runs it and answers in seconds).
"""

from __future__ import annotations

from primer.agent.external_tools import EXTERNAL_PARK_TOOL_NAME
from primer.model.yield_ import Yielded, asks_a_person


def is_detachable(yielded: Yielded, *, node_id: str | None) -> bool:
    """Whether a yield detaches into a stored wait instead of parking.

    False when the call runs inside a graph node, when the wait asks a
    person (``asks_a_person``: an approval or an ask_user key), or when the
    yielding tool is an approval gate or a client tool; True otherwise -
    every wait whose result can reach the agent later as a message.
    """
    if node_id is not None:
        return False
    if asks_a_person(yielded):
        return False
    if yielded.tool_name in {"_approval", EXTERNAL_PARK_TOOL_NAME}:
        return False
    return True