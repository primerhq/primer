"""The two homepage story recordings, driven through the console.

Story A ("Set it once. It keeps working."): the primer agent sets up the
morning GitHub digest and its watch, with a daily scheduled trigger; the
story fires the trigger with the console's fire-now control and ends open
on the digest. Story B ("Two agents argue. You get the answer."): the
primer agent sets up a researcher and critic graph with a json_path
router back edge and max_iterations, started nightly by a scheduled
trigger; the story fires it and ends open on the approved report.

  uv run python -m scripts.docs.stories record {a|b} --server URL --out DIR [--state FILE]

The runner (capture_media.record) opens the default workspace's main
session; the ask goes to the primer agent there. Each ask asks for a
FRESH session per fire, so the run session is a row the fired trigger
creates, and the runner opens the run the fire started, reading its id
from the fire_now response's artefact_id ({fired_session}), because the
agent may have run a newer unrelated session during setup and the newest
session row is not authoritative. The story fires the trigger its
trigger_match names (the newest trigger whose slug or name holds the
match, story A the digest and story B the nightly report, because the
agent may also build a newer second trigger such as a watch), and it
fails naming the slugs seen when none matches. Both asks also state the
time zone (UTC) and the delivery (the session's final answer in the
console) up front, so the recording run never parks on an agent question
(the first live run parked on exactly these). The turn signal is the
session doc's always-visible state chip (nv-session-state-chip): Running
while a turn is in flight, Ready or Ended once it has settled (an agent
run rests Ready, a graph run ends Ended). The fire may settle before the
goto lands (a fast run ends in well under a minute), so the wait accepts
Running, Ready or Ended, and the settle step then holds the take on
Ready or Ended.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

import typer

from scripts.docs.capture_media import Step, Story, record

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

CHIP = "nv-session-state-chip"  # the always-visible state chip of the session doc


def _story_steps(ask: str) -> list[Step]:
    """The shape both stories share: ask the primer agent in the main
    session (the runner opens it); wait the setup turn; fire the trigger
    the agent named; open the run the fire started and wait it out; end
    open on that run, in the workspace it lives in. The fired run is the
    session the fire_now response names ({fired_session}), not the
    newest session (the agent may have run a newer unrelated session
    during setup). The run settles to Ready (an agent run rests) or
    Ended (a graph run ends completed); the settle step accepts both, and
    the live-state step before it accepts Running too, because the fire
    may have settled before the goto lands.
    """
    return [
        Step(kind="ask_primer", text=ask),
        # The setup turn: Running while the agent builds the sessions,
        # the trigger and (for B) the graph; Ready when it has landed.
        Step(kind="wait", selector=CHIP, text="Running", timeout_s=300),
        Step(kind="wait", selector=CHIP, text="Ready", timeout_s=900),
        # The triggers view: fire the trigger the story names (the newest
        # trigger whose slug or name holds the story's trigger_match).
        Step(kind="goto", selector="#/w/{wid}?overlay=triggers"),
        Step(kind="wait", selector="triggers-table", timeout_s=60),
        Step(kind="fire_now", selector="trigger-row-fire-{match_trigger}",
             timeout_s=120),
        # The run session the fire started, opened and waited on. The
        # goto waits out the claim (the run's row lands a moment after
        # the fire), so it gets a wide timeout of its own.
        Step(kind="goto", selector="#/w/{wid}?doc=session:{fired_session}",
             timeout_s=120),
        # The run may have settled before the goto lands, so the
        # live-state wait accepts Running, Ready or Ended; the settle
        # step then holds the take on Ready or Ended, whichever the run
        # settles to, so the final answer is in the transcript.
        Step(kind="wait", selector=CHIP,
             texts=("Running", "Ready", "Ended"), timeout_s=300),
        Step(kind="wait", selector=CHIP, texts=("Ready", "Ended"),
             timeout_s=900),
        # The run may live in a workspace the agent created, and the
        # story ends by focusing that workspace so the run's row is in
        # the rail.
        Step(kind="goto", selector="#/w/{fired_ws}?doc=session:{fired_session}",
             timeout_s=120),
        # The rail shows a workspace's sessions only while its row is
        # expanded (the rail's own state, empty in a fresh take), so the
        # story clicks the workspace row to select and expand it, then
        # opens the run's row.
        Step(kind="click", selector="nv-rail-ws:{fired_ws}", timeout_s=60),
        # End the take open on the result (the run session's row).
        Step(kind="open_result", selector="nv-rail-ws-session:{fired_session}",
             timeout_s=60),
    ]


STORY_A: Story = Story(name="story-a", steps=_story_steps(ASK_A),
                       trigger_match="digest")
STORY_B: Story = Story(name="story-b", steps=_story_steps(ASK_B),
                       trigger_match="nightly")

app = typer.Typer(add_completion=False, help="Record the two homepage story recordings.")


@app.callback()
def _main() -> None:
    # The callback keeps this a group even though it holds one command,
    # so the CLI stays `stories record {a|b}` (the plan's interface).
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
    """Drive one story (a or b) in a recording browser and save its WebM."""
    story = {"a": STORY_A, "b": STORY_B}.get(which)
    if story is None:
        raise typer.BadParameter("which story: a or b")
    asyncio.run(record(story, server, out, state, scheme))


if __name__ == "__main__":
    app()
