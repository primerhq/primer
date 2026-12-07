"""The two homepage story recordings (docs revamp P3).

The stories drive the console against a pinned instance. The ask goes to
the primer agent in the default workspace's main session, the agent sets
up the sessions, trigger and (for B) the graph, the story fires the
trigger with the console's fire-now control, and it ends open on the
result its caption promises. The lead records the final takes; these
tests pin the story shapes.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from scripts.docs import stories
from scripts.docs.capture_media import _wait_pattern
from scripts.docs.stories import CHIP, STORY_A, STORY_B, app


def test_story_a_asks_the_primer_agent_and_fires_its_trigger():
    kinds = [s.kind for s in STORY_A.steps]
    assert kinds[0] == "ask_primer" and "fire_now" in kinds and kinds[-1] == "open_result"
    # The digest must always carry content (the first live take's digest
    # answered only "All quiet."): the ask names what the digest holds,
    # and the all-quiet clause is gone.
    ask = STORY_A.steps[0].text.lower()
    assert "githubstatus.com" in ask and "five newest open issues" in ask
    assert "all quiet" not in ask


def test_story_b_builds_a_graph_with_a_router_back_edge_and_a_scheduled_trigger():
    ask = STORY_B.steps[0].text
    assert "critic" in ask.lower() and "researcher" in ask.lower()
    # The fired run's input must be a JSON object (a plain-text template
    # fails with graph_input_invalid), so the ask says so.
    assert "json object" in ask.lower()
    assert "fire_now" in [s.kind for s in STORY_B.steps]


def test_every_wait_step_has_a_timeout_and_a_selector():
    for step in [*STORY_A.steps, *STORY_B.steps]:
        if step.kind == "wait":
            assert step.selector and 0 < step.timeout_s <= 900


def test_both_stories_fire_the_named_trigger_and_settle_on_ready_or_ended():
    # The story fires the trigger its trigger_match names (the newest
    # trigger whose slug or name holds the match), and the run settles on
    # Ready or Ended; the settle step accepts both. The live-state step
    # before it accepts any chip state, because the fire may have settled
    # before the goto lands.
    for story, match in ((STORY_A, "digest"), (STORY_B, "nightly")):
        assert story.trigger_match == match
        fire = next(s for s in story.steps if s.kind == "fire_now")
        assert fire.selector == "trigger-row-fire-{match_trigger}"
        settles = [s.texts for s in story.steps if s.texts]
        assert settles == [("Running", "Ready", "Ended"), ("Ready", "Ended")]


def test_the_story_opens_the_run_the_fire_started_not_the_newest_session():
    # The fired run resolves from the fire_now response ({fired_session}),
    # not the newest session (the agent may have run a newer unrelated
    # session during setup), and the story ends in the run's own
    # workspace ({fired_ws}).
    for story in (STORY_A, STORY_B):
        assert all("{newest_session}" not in s.selector for s in story.steps)
        gotos = [s for s in story.steps if s.kind == "goto"]
        assert any("doc=session:{fired_session}" in s.selector
                   for s in gotos)
        assert any("{fired_ws}" in s.selector
                   and "doc=session:{fired_session}" in s.selector
                   for s in gotos)
        click = next(s for s in story.steps if s.kind == "click")
        assert click.selector == "nv-rail-ws:{fired_ws}"
        result = next(s for s in story.steps if s.kind == "open_result")
        assert result.selector == "nv-rail-ws-session:{fired_session}"


def test_a_run_already_ended_passes_the_wait():
    # The fire can settle before the goto lands (a fast run ends in well
    # under a minute), so the live-state wait accepts a chip that already
    # reads Ended as well as Running or Ready; the settle step still holds
    # the take on Ready or Ended.
    for story in (STORY_A, STORY_B):
        waits = [s for s in story.steps
                 if s.kind == "wait" and s.selector == CHIP and s.texts]
        live = _wait_pattern("", waits[0].texts)
        assert (live.search("Ended") and live.search("Running")
                and live.search("Ready"))
        settle = _wait_pattern("", waits[-1].texts)
        assert settle.search("Ready") and settle.search("Ended")
        assert not settle.search("Running")


def test_the_record_cli_passes_the_color_scheme(monkeypatch):
    # The site defaults to dark, so the take's console scheme defaults to
    # dark and only a --scheme light opt-in changes it.
    calls = []

    async def fake_record(story, server, out, state=None, color_scheme="dark"):
        calls.append((story.name, server, str(out), state, color_scheme))
        return Path("/tmp/nothing.webm")

    monkeypatch.setattr(stories, "record", fake_record)
    runner = CliRunner()
    res = runner.invoke(app, ["record", "a", "--server", "http://x", "--out", "/tmp/x"])
    assert res.exit_code == 0 and calls[-1][4] == "dark"
    res = runner.invoke(app, ["record", "b", "--server", "http://x",
                              "--out", "/tmp/x", "--scheme", "light"])
    assert res.exit_code == 0 and calls[-1][4] == "light"
    assert calls[-1][0] == "story-b" and calls[-1][3] is None
