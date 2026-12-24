"""Which rounds become jobs, and what each job waits for (``primer.agent.job_plan``)."""

from __future__ import annotations

import pytest

from primer.agent.job_plan import CallTraits, plan_jobs

AGENT = CallTraits(lane="main", read_only=False, starts_agent=True)
EXEC = CallTraits(lane="main", read_only=False, starts_agent=False)
WRITE = CallTraits(lane="main", read_only=False, starts_agent=False)
READ = CallTraits(lane="main", read_only=True, starts_agent=False)
FETCH = CallTraits(lane=None, read_only=True, starts_agent=False)
MCP = CallTraits(lane="tickets", read_only=False, starts_agent=False)


@pytest.mark.parametrize(
    ("traits", "expected"),
    [
        pytest.param([AGENT, AGENT], [(), ()], id="two agents run together"),
        pytest.param([EXEC], None, id="one call stays in the turn"),
        pytest.param([READ, READ, READ], None, id="reads alone stay in the turn"),
        pytest.param([WRITE, EXEC], None, id="a write then a command cannot overlap"),
        pytest.param([AGENT, AGENT, EXEC, FETCH], [(), (), (0, 1), ()], id="the command waits for both agents"),
        pytest.param([MCP, MCP], None, id="two writes to one tool server cannot overlap"),
        pytest.param([EXEC, MCP], [(), ()], id="another tool server has its own lane"),
        pytest.param([READ, READ, WRITE, FETCH], [(), (), (0, 1), ()], id="the write waits for both reads"),
        pytest.param([FETCH, FETCH], None, id="two quick reads stay in the turn"),
        pytest.param([WRITE, FETCH], [(), ()], id="a write beside a lone read"),
        pytest.param([AGENT, READ, AGENT, FETCH], [(), (0,), (1,), ()], id="a read between two agents separates them"),
        pytest.param([AGENT, READ, AGENT], None, id="calls that only follow each other stay in the turn"),
        pytest.param([], None, id="no call"),
    ],
)
def test_plan_jobs(traits: list[CallTraits], expected: list[tuple[int, ...]] | None) -> None:
    assert plan_jobs(traits) == expected


def test_plan_jobs_does_not_change_its_input() -> None:
    traits = [AGENT, AGENT, EXEC]
    plan_jobs(traits)
    assert traits == [AGENT, AGENT, EXEC]
