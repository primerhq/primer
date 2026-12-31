"""The homepage's story recordings.

The ask goes to the primer agent in the default workspace's main session, the agent sets up the trigger and (for B)
the graph, the story fires the trigger with the console's own button, and it ends on the run's answer. These tests
pin the story shapes.
"""
from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from scripts.docs import stories
from scripts.docs.capture_media import CONSOLE
from scripts.docs.stories import STORY_A, STORY_B, STORY_C, app


def test_story_a_asks_the_primer_agent_and_fires_its_trigger():
    kinds = [s.kind for s in STORY_A.steps]
    assert kinds[0] == "ask_primer" and "fire_now" in kinds and kinds[-1] == "expand"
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


def test_both_stories_fire_the_named_trigger_and_finish_on_the_run_it_started():
    for story, match in ((STORY_A, "digest"), (STORY_B, "nightly")):
        assert story.trigger_match == match
        assert [(s.kind, s.selector) for s in story.steps] == [
            ("ask_primer", ""),
            ("goto", "/platform/triggers"),
            ("fire_now", ""),
            ("goto", "/studio/w/{fired_ws}/s/{fired_session}"),
            ("wait", "{fired_session}"),
            ("show", CONSOLE["answer"]),
            ("expand", "{fired_ws}"),
        ]
        # Every step that waits on the server or the screen is bounded.
        assert all(0 < s.timeout_s <= 900 for s in story.steps if s.kind != "goto")


def test_story_c_starts_a_team_and_reads_it_in_one_chat():
    ask = STORY_C.steps[0].text
    assert "three child sessions at the same time" in ask and "suggested replies" in ask
    assert [s.kind for s in STORY_C.steps] == ["ask_team", "expand", "read_team", "wait_team"]
    assert not STORY_C.trigger_match


def test_the_record_cli_passes_the_color_scheme(monkeypatch):
    # The site defaults to dark, so the take's console scheme defaults to
    # dark and only a --scheme light opt-in changes it.
    calls = []

    async def fake_record(story, server, out, state=None, color_scheme="dark"):
        calls.append((story.name, server, str(out), state, color_scheme))
        return Path("/tmp/nothing.webm")

    monkeypatch.setattr(stories, "record", fake_record)
    runner = CliRunner()
    for which in ("a", "c"):
        res = runner.invoke(app, ["record", which, "--server", "http://x", "--out", "/tmp/x"])
        assert res.exit_code == 0 and (calls[-1][0], calls[-1][4]) == (f"story-{which}", "dark")
    res = runner.invoke(app, ["record", "b", "--server", "http://x",
                              "--out", "/tmp/x", "--scheme", "light"])
    assert res.exit_code == 0 and calls[-1][4] == "light"
    assert calls[-1][0] == "story-b" and calls[-1][3] is None
