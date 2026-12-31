"""The media capture script: what it encodes, how it reads a run, and the console names it leans on.

No test starts a browser or a server. This file sits in tests/tooling/ (the repo's package for tests of
scripts/ modules): the package name must not shadow the repo's `scripts` package the tests import.
"""
from __future__ import annotations

import asyncio
import re
from collections import Counter
from pathlib import Path

import pytest
from typer.testing import CliRunner

import scripts.docs.capture_media as capture_media
from scripts.docs.capture_media import (CONSOLE, SHOTS, Step, Story, _fire,
                                        _fired_session, _match_trigger,
                                        _run_step, _wait_for_rest,
                                        ffmpeg_commands, speed_up_commands,
                                        speed_up_factor)

ROOT = Path(__file__).resolve().parents[2]


def _row(**over) -> dict:
    """A session row at rest after its first turn."""
    return {"id": "s1", "workspace_id": "ws", "status": "waiting", "turn_status": "idle", "turn_no": 1,
            "parked_status": None, "ended_reason": None, "last_turn_error": None, **over}


class Element:
    """What a FakePage finds by role or test id; page.behind says how many scrolls to the end hide a name."""

    def __init__(self, page, name: str):
        self.page, self.name, self.first = page, name, self

    def nth(self, index):
        return Element(self.page, f"{self.name} #{index}")

    def or_(self, other):
        return self

    async def wait_for(self, **kwargs):
        return None

    async def count(self):
        return int(self.page.loads >= self.page.behind.get(self.name, 0))

    async def click(self, **kwargs):
        self.page.done.append(f"click {self.name}")

    async def scroll_into_view_if_needed(self):
        self.page.loads += 1
        self.page.done.append(f"show {self.name}")

    async def fill(self, text):
        self.page.done.append(f"fill {self.name} after {sum(self.page.reads.values())} reads")

    async def press(self, key):
        self.page.done.append(f"press {key}")


class FakePage:
    """A signed-in page whose fetches answer from a table; a path's last answer repeats."""

    def __init__(self, answers: dict[str, list], behind: dict[str, int] | None = None):
        self.answers = answers
        self.behind = behind or {}
        self.loads = 0
        self.reads: Counter[str] = Counter()
        self.done: list[str] = []

    async def evaluate(self, expr, args):
        path = args[0]
        bodies = self.answers[path]
        body = bodies[min(self.reads[path], len(bodies) - 1)]
        self.reads[path] += 1
        return {"status": 200, "body": body}

    async def goto(self, url, **kwargs):
        self.done.append(f"goto {url}")

    async def wait_for_selector(self, selector, **kwargs):
        self.done.append(f"wait {selector}")

    async def wait_for_timeout(self, ms):
        return None

    async def screenshot(self, path, **kwargs):
        self.done.append(f"shot {Path(path).name}")

    def get_by_test_id(self, test_id):
        return Element(self, test_id)

    def get_by_role(self, role, name="", exact=False, selected=None):
        return Element(self, name or f"open {role}")

    def expect_response(self, predicate, timeout=None):
        """Around a click that the console answers: the fire's answer names the run it started."""
        class Response:
            async def json(self):
                return {"results": [{"ok": True, "artefact_id": "sess-fired"}]}

        class Info:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            @property
            def value(self):
                return asyncio.sleep(0, Response())

        return Info()


def _fake_playwright(monkeypatch, page) -> dict:
    """A browser whose context hands out `page` and saves a video on close; returns the context's options."""
    options: dict = {}

    class Context:
        async def add_init_script(self, script):
            return None

        async def new_page(self):
            return page

        async def close(self):
            (Path(options["record_video_dir"]) / "fake.webm").write_bytes(b"video")

    class Browser:
        async def new_context(self, **kwargs):
            options.update(kwargs)
            return Context()

        async def close(self):
            return None

    class Chromium:
        async def launch(self):
            return Browser()

    class Playwright:
        chromium = Chromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(capture_media, "async_playwright", Playwright)
    return options


_SIGNED_IN = {"/v1/auth/status": [{"default_workspace_id": "ws"}],
              "/v1/workspaces/ws/main_session": [{"id": "s1"}],
              "/v1/sessions/s1": [_row()]}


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


def test_the_shots_are_the_readme_pictures():
    readme = (ROOT / "README.md").read_text()
    assert {s.name for s in SHOTS} == set(re.findall(r"docs/assets/(pillar-\w+)\.webp", readme))


def test_every_console_name_is_still_in_the_console():
    # A console change that drops or renames one of these breaks the scripts, which no other check would see.
    source = "".join(p.read_text() for p in (ROOT / "web/src").rglob("*.tsx")
                     if not p.name.endswith(".test.tsx"))
    for name in CONSOLE.values():
        pattern = ".{0,40}?".join(re.escape(part) for part in name.split("{}"))
        assert re.search(pattern, source), f"web/src no longer has {name!r}"


def test_a_shot_is_dark_and_taken_after_its_clicks_and_wait(tmp_path, monkeypatch):
    # The wiki page is two scrolls to the end down the tree.
    page = FakePage(_SIGNED_IN, behind={"the-core-kit": 2})
    options = _fake_playwright(monkeypatch, page)
    shot = next(s for s in SHOTS if s.name == "pillar-knowledge")
    written = asyncio.run(capture_media.shoot([shot], "http://x/", tmp_path))
    assert written == [tmp_path / "pillar-knowledge.webp"]
    assert (options["color_scheme"], options["timezone_id"]) == ("dark", "UTC")
    assert page.done == ["goto http://x/console", f"goto http://x/console{shot.path}",
                         "show Show more", "show Show more", "click the-core-kit", "click Documents",
                         f"wait {shot.wait_for}", "shot pillar-knowledge.webp"]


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


_ERROR = {"code": "llm_error", "at": "2026-12-06T08:00:00Z"}


@pytest.mark.parametrize(("before", "rows", "asked", "error"), [
    (_row(), [_row(), _row(turn_status="running"), _row(turn_no=2)], "", ""),
    ({}, [_row(status="ended", ended_reason="completed", turn_no=0)], "", ""),
    ({}, [_row(status="running", turn_no=0, parked_status="parked"), _row()], "parked", ""),
    ({}, [_row(turn_no=0, parked_status="parked")], "ask", "waiting on you: Which day"),
    (_row(), [_row(last_turn_error=_ERROR)], "", "failed: llm_error"),
    ({}, [_row(status="ended", ended_reason="failed")], "", "ended: failed"),
], ids=["the state from before the ask", "already ended", "waiting on a timer", "waiting on a question",
        "failed turn", "failed run"])
def test_a_wait_reads_the_run_state_from_the_server(before, rows, asked, error):
    page = FakePage({
        "/v1/sessions/s1": rows,
        "/v1/yields/pending?workspace_id=ws&limit=500": [
            {"items": [{"session_id": "s1", "kind": asked, "prompt": "Which day"}]}],
    })
    wait = _wait_for_rest(page, "s1", before, 60_000)
    if error:
        with pytest.raises(RuntimeError, match=error):
            asyncio.run(wait)
    else:
        asyncio.run(wait)
    assert page.reads["/v1/sessions/s1"] == len(rows)


def test_an_ask_reads_the_turn_before_it_sends_and_waits_for_the_setup():
    # The agent's own test run is still going when the trigger is there.
    page = FakePage({"/v1/sessions/s1": [_row(), _row(), _row(turn_no=2)],
                     "/v1/triggers": [{"items": []}, {"items": [{"id": "tr", "slug": "digest"}]}],
                     "/v1/sessions?limit=200": [{"items": [_row()]}, {"items": [_row(), _row(turn_status="running")]},
                                                {"items": [_row(), _row()]}]})
    asyncio.run(_run_step(page, Step(kind="ask_primer", text="x"), {"main": "s1"}, "http://x", "digest"))
    assert page.done == [f"fill {CONSOLE['composer']} after 1 reads", "press Enter"]
    assert page.reads == {"/v1/sessions/s1": 5, "/v1/triggers": 3, "/v1/sessions?limit=200": 3}


def test_a_team_is_read_from_its_first_session_until_nobody_works():
    # An earlier take left two; the first new one makes three. One rests, works again, then all rest.
    counts = [(2, 0), (2, 0), (3, 1), (5, 0), (5, 1), (5, 0)]
    below = [{"total": total, "running": running, "needs_person": 0} for total, running in counts]
    # The main one takes a turn of its own after three quiet looks.
    main = [_row()] * 5 + [_row(turn_no=2)]
    page = FakePage({"/v1/sessions/s1": main, "/v1/sessions/s1/descendants": below})
    for step in (Step(kind="ask_team", text="x"), Step(kind="read_team"), Step(kind="wait_team")):
        asyncio.run(_run_step(page, step, {"main": "s1"}, "http://x"))
    assert page.done == [f"fill {CONSOLE['composer']} after 1 reads", "press Enter", "click open treeitem",
                         "click Multiplexed Chat"]
    # Two looks until the last one works, three quiet, the main one's turn, ten quiet.
    assert page.reads["/v1/sessions/s1"] == 16
    # Three more, for the first session.
    assert page.reads["/v1/sessions/s1/descendants"] == 19
    page = FakePage({"/v1/sessions/s1": [_row()], "/v1/sessions/s1/descendants": [{**below[-1], "needs_person": 1}]})
    with pytest.raises(RuntimeError, match="waits for a person"):
        asyncio.run(_run_step(page, Step(kind="wait_team"), {"main": "s1"}, "http://x"))


def test_fire_and_expand_click_their_own_button_among_same_names():
    # An earlier take left a trigger and a workspace of the same names: the wanted ones are second in their lists.
    triggers = [{"id": "tr-old", "slug": "digest-1", "name": "Digest", "created_at": "2026-12-05T00:00:00Z"},
                {"id": "tr-new", "slug": "digest-2", "name": "Digest", "created_at": "2026-12-06T00:00:00Z"}]
    workspaces = [{"id": "ws-old", "name": "Digests"}, {"id": "ws-digest", "name": "Digests"}]
    page = FakePage({"/v1/triggers": [{"items": triggers}],
                       "/v1/workspaces?limit=100": [{"items": workspaces}],
                       "/v1/sessions/sess-fired": [_row(id="sess-fired", workspace_id="ws-digest")]})
    refs = asyncio.run(_fire(page, "digest", 1_000))
    assert refs == {"fired_session": "sess-fired", "fired_ws": "ws-digest"}
    asyncio.run(_run_step(page, Step(kind="expand", selector="{fired_ws}"), refs, "http://x"))
    assert page.done == ["click Fire Digest now #1", "click Expand workspace Digests #1"]
    with pytest.raises(RuntimeError, match="triggers seen digest-1, digest-2"):
        asyncio.run(_fire(page, "nightly", 1_000))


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


def test_a_failed_step_still_saves_the_take(tmp_path, monkeypatch):
    # The video is moved in the finally, and the error names the failing step.
    class NoComposer(FakePage):
        def get_by_test_id(self, test_id):
            raise RuntimeError("the composer is gone")

    _fake_playwright(monkeypatch, NoComposer(_SIGNED_IN))
    story = Story(name="story-x", steps=[Step(kind="ask_primer", text="x")])
    # A run that was killed left its video; it sorts before this one's.
    (tmp_path / ".story-x-video").mkdir()
    (tmp_path / ".story-x-video" / "a.webm").write_bytes(b"old")
    with pytest.raises(RuntimeError, match="step 1"):
        asyncio.run(capture_media.record(story, "http://x", tmp_path))
    assert (tmp_path / "story-x.webm").read_bytes() == b"video"
    assert not (tmp_path / ".story-x-video").exists()


def test_the_old_harness_is_gone():
    assert not (ROOT / "scripts/docs/capture_embeds.py").exists()
    assert not (ROOT / "scripts/docs/capture_fixtures.py").exists()
    assert not (ROOT / "scripts/docs/embed_harness").exists()
