"""The homepage's story recordings, driven through the console.

Story A sets up a daily GitHub digest and story B a nightly researcher and critic graph, both by asking the primer
agent; each then fires its scheduled trigger and ends on that run's answer. Story C has the agent start three sessions
at once and reads them all in one Multiplexed Chat. Each ask says all the agent needs, so a run does not stop on a
question from it.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

import typer

from scripts.docs.capture_media import CONSOLE, Step, Story, record

ASK_A = (
    "Set up a daily GitHub digest. Every morning at 08:00 UTC, check "
    "https://www.githubstatus.com and the open issues of the GitHub repo "
    "primerhq/primer, and write me a short digest: GitHub's current "
    "status from githubstatus.com and the five newest open issues of "
    "primerhq/primer, one line each (title and link). If GitHub is down, "
    "or a new issue looks urgent, alert me right away instead of waiting "
    "for the digest. Post the digest and any alert as the session's "
    "final answer in the console (no channel). Build this as sessions "
    "plus a scheduled trigger: a digest session and a watch session, "
    "with a scheduled trigger that runs the digest every day at 08:00 "
    "UTC, in a fresh session each time it fires."
)

ASK_B = (
    "Set up a nightly research report with a sign-off. Every night at "
    "02:00 UTC, research what changed in the PostgreSQL release notes (the "
    "public news page at postgresql.org), and give me a short report "
    "that a critic signs off on. Post the approved report as the "
    "session's final answer in the console (no channel). Build it as a "
    "graph with a researcher node and a critic node, with a json_path "
    "router that loops back to the researcher until the critic approves "
    "the report, and max_iterations set. A scheduled trigger starts the "
    "graph every night at 02:00 UTC, with a small JSON object as the "
    "graph's input (for example the time it fired), and each run "
    "executes the graph in a fresh session whose transcript ends with "
    "the approved report."
)

ASK_C = (
    "Help me choose a framework for a small web API: FastAPI, Django or "
    "Flask. Start three child sessions at the same time, one for each, "
    "and name them FastAPI, Django and Flask. Each one reads the stars "
    "from the GitHub API and the latest release from PyPI, and makes the "
    "case for its framework in at most 40 words. When all three are done, "
    "answer me with only this: a bar chart of the stars, your pick in at "
    "most 15 words and two suggested replies of at most four words each. "
    "Install and build nothing."
)


def _story_steps(ask: str) -> list[Step]:
    """Ask and wait for the setup turn, fire the named trigger, then wait out the run it started.

    The take ends on that run's answer, with its workspace open in the left list.
    """
    return [
        Step(kind="ask_primer", text=ask, timeout_s=900),
        Step(kind="goto", selector="/platform/triggers"),
        Step(kind="fire_now", timeout_s=120),
        Step(kind="goto", selector="/studio/w/{fired_ws}/s/{fired_session}"),
        Step(kind="wait", selector="{fired_session}", timeout_s=900),
        Step(kind="show", selector=CONSOLE["answer"], timeout_s=60),
        Step(kind="expand", selector="{fired_ws}", timeout_s=60),
    ]


STORY_A: Story = Story(name="story-a", steps=_story_steps(ASK_A),
                       trigger_match="digest")
STORY_B: Story = Story(name="story-b", steps=_story_steps(ASK_B),
                       trigger_match="nightly")
STORY_C: Story = Story(name="story-c", steps=[
    Step(kind="ask_team", text=ASK_C, timeout_s=300),
    Step(kind="expand", selector="{wid}"),
    Step(kind="read_team"),
    Step(kind="wait_team", timeout_s=900),
])

app = typer.Typer(add_completion=False, help="Record the homepage's story recordings.")


@app.callback()
def _main() -> None:
    # The callback keeps this a group even though it holds one command,
    # so the CLI stays `stories record {a|b|c}` (the plan's interface).
    pass


@app.command("record")
def record_cmd(which: str = typer.Argument(...),
               server: str = typer.Option(..., "--server"),
               out: Path = typer.Option(..., "--out"),
               state: Path | None = typer.Option(
                   None, "--state",
                   help="Playwright storage_state of a signed-in browser"),
               scheme: Literal["dark", "light"] = typer.Option(
                   "dark", "--scheme",
                   help="the console color scheme of the take (the site is dark)")) -> None:
    """Drive one story (a, b or c) in a recording browser and save its WebM."""
    story = {"a": STORY_A, "b": STORY_B, "c": STORY_C}.get(which)
    if story is None:
        raise typer.BadParameter("which story: a, b or c")
    asyncio.run(record(story, server, out, state, scheme))


if __name__ == "__main__":
    app()
