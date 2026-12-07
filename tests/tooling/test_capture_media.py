"""The media capture script (docs revamp P2) and the death of the fixtures harness.

The old harness (capture_embeds.py, capture_fixtures.py, embed_harness/)
shot the docs media from an offline JSX bundle. It is gone:
scripts/docs/capture_media.py shoots the live console instead. These tests
pin the encode interface (the story recordings, Task P3, consume it) and
prove the deletion. This file sits in tests/tooling/ (the repo's package
for tests of scripts/ modules): the package name must not shadow the
repo's `scripts` package the tests import.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

import scripts.docs.capture_media as capture_media
from scripts.docs.capture_media import (Shot, Step, Story, _fired_session,
                                        _match_trigger, _refs_for,
                                        _run_step, _step_refs, _wait_pattern,
                                        ffmpeg_commands, speed_up_commands,
                                        speed_up_factor)

ROOT = Path(__file__).resolve().parents[2]


def test_ffmpeg_commands_produce_the_four_outputs_in_order(tmp_path):
    cmds = ffmpeg_commands(tmp_path / "a.webm", tmp_path, "story-a")
    outs = [c[-1] for c in cmds]
    assert outs == [str(tmp_path / f"story-a.{ext}") for ext in ("mp4", "webm", "gif")] + [
        str(tmp_path / "story-a-poster.webp")]


def test_mp4_is_h264_yuv420p_faststart(tmp_path):
    mp4 = ffmpeg_commands(tmp_path / "a.webm", tmp_path, "s")[0]
    assert "libx264" in mp4 and "yuv420p" in mp4 and "+faststart" in mp4 and "-an" in mp4


def test_gif_is_800_wide_with_a_palette(tmp_path):
    gif = " ".join(ffmpeg_commands(tmp_path / "a.webm", tmp_path, "s")[2])
    assert "scale=800:-1" in gif and "palettegen" in gif


def test_the_story_interfaces_take_the_documented_shapes():
    shot = Shot(
        name="pillar-any-model", path="#/w/{wid}?overlay=providers",
        wait_for="nv-root", clip=None,
    )
    assert (shot.name, shot.path, shot.wait_for, shot.clip) == (
        "pillar-any-model", "#/w/{wid}?overlay=providers", "nv-root", None,
    )
    step = Step(kind="ask_primer", text="set a daily report")
    assert (step.selector, step.texts, step.timeout_s) == ("", (), 0)
    story = Story(name="story-a", steps=[step, Step(kind="fire_now")])
    assert [s.kind for s in story.steps] == ["ask_primer", "fire_now"]


def test_the_wait_pattern_matches_any_of_its_labels():
    # The run's settle step accepts Ready or Ended, whichever the run's
    # resting state is (an agent run rests, a graph run ends).
    one = _wait_pattern("Ready", ())
    assert one.fullmatch("Ready") and not one.search("Running")
    pair = _wait_pattern("", ("Ready", "Ended"))
    assert pair.search("Ended") and pair.search("Ready")
    assert not pair.search("Running")


def test_match_trigger_picks_the_digest_over_a_newer_watch():
    # The agent built two triggers, the daily digest first and a */30
    # watch 7 s later, so the newest trigger is not the one the story
    # fires; the match on the story's word picks the digest.
    triggers = [
        {"id": "tr-a1b2c3d4e5f6", "slug": "github-digest-daily",
         "name": "GitHub digest daily 08:00 UTC",
         "created_at": "2026-12-06T18:00:00Z",
         "config": {"kind": "scheduled"}},
        {"id": "tr-f6e5d4c3b2a1", "slug": "github-status-watch",
         "name": "GitHub status watch */30",
         "created_at": "2026-12-06T18:00:07Z",
         "config": {"kind": "scheduled"}},
    ]
    hit = _match_trigger(triggers, "digest")
    assert hit["id"] == "tr-a1b2c3d4e5f6"
    # Story B's match holds the nightly report's slug, however the agent
    # suffixes it.
    nightly = [{"id": "tr-123456789abc", "slug": "pg-nightly-report-0200",
                "name": "Nightly PostgreSQL report 02:00 UTC",
                "created_at": "2026-12-06T02:00:00Z",
                "config": {"kind": "scheduled"}}]
    assert _match_trigger(nightly, "nightly")["id"] == "tr-123456789abc"
    assert _match_trigger(triggers, "nightly") is None
    assert _match_trigger([], "digest") is None


def test_the_fired_session_comes_from_the_fire_response():
    # fire_now answers {skipped, fire_id, results}; each result is a
    # dispatcher envelope whose artefact_id names the session the
    # fresh-session dispatch created (primer/trigger/subscribers).
    body = {"skipped": False, "fire_id": "fire-01", "results": [
        {"subscription_id": "sub-1", "ok": True, "skipped": False,
         "artefact_id": "sess-fired-run"}]}
    assert _fired_session(body) == "sess-fired-run"
    # A skipped envelope (a busy or disabled sub) names no session.
    assert _fired_session({"results": [
        {"ok": True, "skipped": True, "artefact_id": None}]}) == ""
    assert _fired_session({"results": []}) == ""
    assert _fired_session({}) == ""


def test_a_newer_unrelated_session_does_not_win_over_the_fired_one():
    # The agent ran a watch check during setup whose row is NEWER than the
    # fired digest run, so the newest session row is not the run; the
    # fired session comes from the fire's own result (carried across
    # steps), and its workspace from its own row.
    sessions = [
        {"id": "sess-fired-run", "workspace_id": "ws-digest",
         "created_at": "2026-12-07T08:00:05Z"},
        {"id": "sess-watch-check", "workspace_id": "ws-digest",
         "created_at": "2026-12-07T08:00:09Z"},
    ]

    class FakePage:
        async def evaluate(self, expr, *args):
            return {"wid": "ws-default", "main": "sess-prime-main-1",
                    "sessions": sessions, "triggers": []}

    refs = asyncio.run(_step_refs(
        FakePage(), 0, carried={"fired_session": "sess-fired-run"}))
    assert refs["fired_session"] == "sess-fired-run"
    assert refs["fired_ws"] == "ws-digest"
    # Before the fire, nothing is carried, so the placeholders are empty.
    refs = asyncio.run(_step_refs(FakePage(), 0))
    assert refs["fired_session"] == "" and refs["fired_ws"] == ""


def test_a_step_ref_is_re_read_until_filled(monkeypatch):
    # The trigger the story fires exists only once the agent's setup
    # turn has landed, so a step that names it re-reads the refs until
    # the placeholder fills (bounded by the step timeout).
    reads = [{"match_trigger": ""}, {"match_trigger": "tr-abc123def456"}]

    async def fake_step_refs(page, start_ms, match="", carried=None):
        return reads.pop(0)

    class FakePage:
        async def wait_for_timeout(self, ms):
            return None

    monkeypatch.setattr(capture_media, "_step_refs", fake_step_refs)
    step = Step(kind="fire_now",
                selector="trigger-row-fire-{match_trigger}", timeout_s=120)
    got = asyncio.run(_refs_for(FakePage(), step, 0))
    assert got["match_trigger"] == "tr-abc123def456"


def test_a_step_that_cannot_resolve_its_refs_names_the_step_and_slugs(
        monkeypatch):
    # A placeholder that never fills fails the step with the step and the
    # triggers seen named, instead of an opaque click timeout.
    async def fake_step_refs(page, start_ms, match="", carried=None):
        return {"match_trigger": "",
                "trigger_slugs": "github-digest-daily, github-status-watch"}

    class FakePage:
        async def wait_for_timeout(self, ms):
            return None

    monkeypatch.setattr(capture_media, "_step_refs", fake_step_refs)
    step = Step(kind="fire_now", selector="trigger-row-fire-{match_trigger}",
                timeout_s=1)
    # The error lists every slug seen, so the retake's ask can name a
    # better match.
    with pytest.raises(
            RuntimeError,
            match="triggers seen github-digest-daily, github-status-watch"):
        asyncio.run(_refs_for(FakePage(), step, 0))


def test_speed_up_factor_and_command(tmp_path):
    # A 240 s run re-timed to the 12 s hero clip plays 20x faster.
    assert speed_up_factor(240.0, 12.0) == 20.0
    assert speed_up_factor(75.0, 15.0) == 5.0
    cmd = " ".join(speed_up_commands(
        tmp_path / "story-a.webm", tmp_path / "story-a-fast.webm",
        tmp_path / "label.png", 20.0))
    assert "setpts=PTS/20.0000" in cmd
    assert "movie=" + str(tmp_path / "label.png") in cmd
    assert "overlay=" in cmd
    assert "-an" in cmd
    assert cmd.split()[-1] == str(tmp_path / "story-a-fast.webm")


def test_speed_rejects_a_zero_target_before_ffmpeg_runs(tmp_path, monkeypatch):
    # speed_up_factor divides by the target, so 0 would raise and a
    # negative value would give a negative factor; the option bound fails
    # at parse time instead, before ffmpeg runs.
    def explode(*args, **kwargs):
        raise AssertionError("ffmpeg must not run for a zero target")

    monkeypatch.setattr(capture_media.subprocess, "run", explode)
    result = CliRunner().invoke(
        capture_media.app,
        ["speed", str(tmp_path / "a.webm"),
         "--out", str(tmp_path), "--target", "0"])
    # Exit 2 with the Click usage error is the parse-time rejection. Any
    # other exit code means the command body ran (the probe goes through
    # subprocess.check_output, which the guard above does not cover).
    assert result.exit_code == 2
    # GitHub Actions forces colour (rich), which wraps the usage error in
    # ANSI escapes; strip them before matching the phrase.
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "Invalid value for '--target'" in output


def test_a_click_or_open_result_step_without_a_selector_names_the_step():
    # An empty selector used to reach Playwright and fail opaquely; the
    # runner names the offending story step instead.
    for kind in ("click", "open_result"):
        with pytest.raises(ValueError, match=kind):
            asyncio.run(_run_step(None, Step(kind=kind), {}, "http://x"))


def test_a_failed_step_still_saves_the_take(tmp_path, monkeypatch):
    # A step that raises still yields <name>.webm next to the error (the
    # video is moved in the finally) and the error names the failing
    # step.
    class FakeLocator:
        async def fill(self, text):
            raise RuntimeError("the composer is gone")

        async def press(self, key):
            return None

    class FakePage:
        async def goto(self, url, **kwargs):
            return None

        async def wait_for_selector(self, selector, **kwargs):
            return None

        async def evaluate(self, expr, *args):
            if expr.strip() == "Date.now()":
                return 0
            return {"wid": "prime", "main": "sess-prime-main-1",
                    "sessions": [], "triggers": []}

        def get_by_test_id(self, test_id):
            return FakeLocator()

    class FakeContext:
        def __init__(self, record_video_dir):
            self.video_dir = Path(record_video_dir)

        async def new_page(self):
            return FakePage()

        async def close(self):
            # Closing the context finalizes the video.
            self.video_dir.mkdir(parents=True, exist_ok=True)
            (self.video_dir / "fake.webm").write_bytes(b"video")

    class FakeBrowser:
        async def new_context(self, **kwargs):
            return FakeContext(kwargs["record_video_dir"])

        async def close(self):
            return None

    class FakeChromium:
        async def launch(self):
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(capture_media, "async_playwright",
                        lambda: FakePlaywright())
    story = Story(name="story-x", steps=[Step(kind="ask_primer", text="x")])
    with pytest.raises(RuntimeError, match="step 1"):
        asyncio.run(capture_media.record(story, "http://x", tmp_path))
    assert (tmp_path / "story-x.webm").read_bytes() == b"video"
    assert not (tmp_path / ".story-x-video").exists()


def test_the_old_harness_is_gone():
    assert not (ROOT / "scripts/docs/capture_embeds.py").exists()
    assert not (ROOT / "scripts/docs/capture_fixtures.py").exists()
    assert not (ROOT / "scripts/docs/embed_harness").exists()
