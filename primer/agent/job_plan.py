"""Which calls of one round run as separate jobs, and in what order.

A round is the tool calls a model asks for in one message. It becomes jobs only when that helps: at least two of its
calls may overlap and at least one of those two changes something. Otherwise it runs inside the turn.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations

#: The lane of every built-in tool that can touch the workspace or the platform, and of a tool nobody knows.
MAIN_LANE = "main"


@dataclass(frozen=True)
class CallTraits:
    """What decides a call's place in a round.

    ``lane`` is ``None`` for a call that waits for nothing and that nothing waits for. The calls of one lane run one
    group after another, in the model's order; neighbours that are all read-only, or all start an agent or a graph,
    form one group and run together.
    """

    lane: str | None
    read_only: bool
    starts_agent: bool


def _joins(call: CallTraits, group: list[CallTraits]) -> bool:
    return (call.read_only and all(c.read_only for c in group)) or (
        call.starts_agent and all(c.starts_agent for c in group)
    )


def _overlap(i: int, j: int, traits: list[CallTraits], after: list[tuple[int, ...]]) -> bool:
    """Whether neither call waits for the other: another lane, no lane, or the same group of one lane."""
    lane = traits[i].lane
    return lane is None or traits[j].lane != lane or after[i] == after[j]


def plan_jobs(traits: list[CallTraits]) -> list[tuple[int, ...]] | None:
    """Per call, the positions it waits for; ``None`` when the round stays inside the turn."""
    after: list[tuple[int, ...]] = []
    groups: dict[str, tuple[tuple[int, ...], list[int]]] = {}  # lane -> (the group before, the group being filled)
    for index, call in enumerate(traits):
        if call.lane is None:
            after.append(())
            continue
        before, group = groups.get(call.lane, ((), []))
        if group and not _joins(call, [traits[i] for i in group]):
            before, group = tuple(group), []
        groups[call.lane] = (before, [*group, index])
        after.append(before)
    worth_it = any(
        _overlap(i, j, traits, after) and not (traits[i].read_only and traits[j].read_only)
        for i, j in combinations(range(len(traits)), 2)
    )
    return after if worth_it else None
