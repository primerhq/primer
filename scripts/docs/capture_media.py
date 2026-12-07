"""Capture the docs site's media from a live console.

Replaces the fixtures harness (the offline JSX bundle capture): the site's
screenshots are shot from a signed-in browser against a pinned primer
instance after the story recordings ran, so every view holds real data, in
light and dark, and is regenerated each release.

  uv run python -m scripts.docs.capture_media shots --server URL --out DIR [--state FILE]
  uv run python -m scripts.docs.capture_media encode WEBM --name NAME --out DIR

`shots` captures the SHOTS list (one light and one dark WebP per shot); a
shot's path and wait_for may name {wid} (the default workspace) and {main}
(its main session), resolved from the signed-in console. `encode` runs the
four ffmpeg commands (MP4, WebM, GIF, poster) for one story recording;
`speed` re-times one recording so it lands on a target duration with a
label burned in (the label is rendered with Pillow and overlaid, because
this ffmpeg build has no drawtext). Story steps (record) may also name
{fired_session}, {fired_ws}, {newest_trigger} and {match_trigger}: the
session the story's fire started and the workspace it lives in (read from
the fire_now response's artefact_id, not the newest session, because the
agent may have run a newer unrelated session during setup), the newest
scheduled trigger created after the story started, and the newest trigger
whose slug or name holds the story's `trigger_match` (the trigger the
story fires).
"""
from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

import typer
from playwright.async_api import Page, async_playwright, expect

app = typer.Typer(add_completion=False, help="Capture the docs site's media from a live console.")

# The recordings use the compact console window (the spec crops to it); the
# docs screenshots are desktop-sized.
RECORD_VIEWPORT = {"width": 960, "height": 600}
SHOT_VIEWPORT = {"width": 1280, "height": 800}
SETTLE_MS = 600  # a beat for the panel to settle after its wait target appears
WAIT_TIMEOUT_MS = 30_000
ROOT_TESTID = "nv-root"  # the shell's root: present once the console has booted
COMPOSER_TESTID = "nv-composer-input"  # the composer textarea; Enter submits it


@dataclass(frozen=True)
class Shot:
    """One docs screenshot.

    name is the output base (the shot lands as <name>-light.webp and
    <name>-dark.webp); path is the console URL fragment; wait_for is the
    data-testid that must be visible before the shot; clip is a data-testid
    to crop to (None for the full viewport). path and wait_for may name
    {wid} (the default workspace) and {main} (its main session).
    """

    name: str
    path: str
    wait_for: str
    clip: str | None


@dataclass(frozen=True)
class Step:
    """One driven console action of a story recording.

    kind names the action; text is the ask_primer prompt, or a substring a
    wait must find in its element's text (a label that changes, like the
    session state chip); texts is a set of labels a wait accepts (the run's
    live-state step accepts Running, Ready or Ended, whichever the chip
    shows, because the fire may have settled before the goto lands; the
    settle step accepts Ready or Ended, whichever the run settles to);
    selector is a data-testid (wait, click and
    open_result; fire_now with no selector takes the first trigger's
    fire-now control) or, for goto, the console URL fragment to open;
    timeout_s bounds waits and clicks (0 takes the default). A selector
    may name {wid}, {main}, {fired_session}, {fired_ws}, {newest_trigger}
    and {match_trigger}, read per step from the signed-in console.
    {fired_session} is the session the story's fire_now step started, read
    from the fire_now response's artefact_id (the dispatcher names the
    session it created there; the newest session row is not authoritative,
    because the agent may have run a newer unrelated session during setup);
    {fired_ws} is the workspace that session lives in (the agent may keep
    the run in a workspace of its own, so {fired_ws} is that workspace's
    id, not {wid}). {newest_trigger} is the newest scheduled trigger
    created after the story started, else the newest scheduled trigger.
    {match_trigger} is the newest trigger whose slug or name holds the
    story's trigger_match, the trigger the story fires.
    """

    kind: Literal["ask_primer", "wait", "click", "fire_now", "open_result", "goto"]
    text: str = ""
    texts: tuple[str, ...] = ()
    selector: str = ""
    timeout_s: int = 0


@dataclass(frozen=True)
class Story:
    """A recording: a named sequence of console steps.

    trigger_match names the trigger the story fires. The agent may build
    more than one (a daily digest and a */30 watch), and the newest is
    not necessarily the one the story wants, so the runner fires the
    newest trigger whose slug or name holds the match, and fails naming
    the slugs seen when none matches.
    """

    name: str
    steps: list[Step]
    trigger_match: str = ""


# The console views the docs show: the console home, the four pillars (the
# homepage and /docs/) plus one per guide where the guide needs its own
# console surface. The scheduled and webhook guides share the triggers view;
# the models and knowledge guides reuse the pillar shots. The models pillar
# shot opens the Agent runtimes class of the providers overlay (the take's
# runtime sits under that class; the default LLM class lists nothing for the
# take's person, and the all-classes view is not used because it shows local
# paths), and the people pillar shot expects a pending ask_user (a parked
# question) to be meaningful.
def _shot(name: str, path: str, wait_for: str = ROOT_TESTID) -> Shot:
    return Shot(name=name, path=path, wait_for=wait_for, clip=None)


SHOTS: list[Shot] = [
    _shot("console-home", "#/w/{wid}"),
    _shot("pillar-outlives-chat", "#/w/{wid}?doc=session:{main}", "nv-session-doc:{main}"),
    _shot("pillar-any-model", "#/w/{wid}?overlay=providers:agent_runtime"),
    _shot("pillar-knowledge", "#/w/{wid}?overlay=collections"),
    _shot("pillar-people", "#/w/{wid}?doc=session:{main}", COMPOSER_TESTID),
    _shot("guide-triggers", "#/w/{wid}?overlay=triggers", "triggers-table"),
    _shot("guide-graphs", "#/w/{wid}?overlay=graphs"),
    _shot("guide-workspaces", "#/w/{wid}?overlay=workspaces"),
    _shot("guide-channels", "#/w/{wid}?overlay=channels"),
    _shot("guide-toolsets", "#/w/{wid}?overlay=toolsets"),
]


def ffmpeg_commands(webm: Path, out_dir: Path, name: str) -> list[list[str]]:
    """The four encodes of one story recording, in order: MP4, WebM, GIF, poster.

    The MP4 (H.264, yuv420p, faststart) and WebM (VP9) are the site's
    <video> sources, the 800 px two-pass-palette GIF the README's, and the
    one-frame WebP the video's poster; every encode drops the audio track.
    """
    out = Path(out_dir)
    return [
        ["ffmpeg", "-y", "-i", str(webm), "-an", "-c:v", "libx264",
         "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out / f"{name}.mp4")],
        ["ffmpeg", "-y", "-i", str(webm), "-an", "-c:v", "libvpx-vp9", "-crf", "32",
         "-b:v", "0", "-pix_fmt", "yuv420p", str(out / f"{name}.webm")],
        ["ffmpeg", "-y", "-i", str(webm),
         "-vf", "scale=800:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];"
                "[s1][p]paletteuse", str(out / f"{name}.gif")],
        ["ffmpeg", "-y", "-i", str(webm), "-frames:v", "1", "-q:v", "70",
         str(out / f"{name}-poster.webp")],
    ]


async def _refs(page: Page) -> dict[str, str]:
    """The default workspace and its main session, read in the signed-in page.

    The main session is ENSURED (an existing one is returned, not a new one
    created), so a re-run never adds a session.
    """
    return await page.evaluate(
        """
        async () => {
            const status = await fetch('/v1/auth/status').then((r) => r.json());
            const main = await fetch(
                '/v1/workspaces/' + status.default_workspace_id + '/main_session',
                { method: 'POST' });
            return { wid: status.default_workspace_id, main: (await main.json()).id };
        }
        """
    )


async def _boot(page: Page, base: str) -> None:
    await page.goto(base, wait_until="domcontentloaded")
    await page.wait_for_selector(f'[data-testid="{ROOT_TESTID}"]', timeout=WAIT_TIMEOUT_MS)


def _timeout_ms(step: Step) -> int:
    return step.timeout_s * 1000 if step.timeout_s else WAIT_TIMEOUT_MS


def _wait_pattern(text: str, texts: tuple[str, ...]) -> re.Pattern:
    """The wait's text pattern: one exact label, or any of the labels.

    The run's settle step names a set (Ready or Ended), because an agent
    run rests and a graph run ends, and either settles the story.
    """
    terms = texts or ((text,) if text else ())
    return re.compile("|".join(re.escape(t) for t in terms))


_STEP_PLACEHOLDERS = re.compile(r"\{(\w+)\}")


def _ts_ms(row: str | None) -> int:
    """A row's created_at as epoch milliseconds (0 when unset).

    The page and the instance run on one machine, so created_at and
    Date.now() share a clock.
    """
    if not row:
        return 0
    return int(datetime.fromisoformat(row).timestamp() * 1000)


def _match_trigger(triggers: list[dict], match: str) -> dict | None:
    """The newest trigger whose slug or name holds `match`, case-insensitively.

    The story names the trigger it wants fired, and the agent may also
    build a second one (a watch), whose row is not necessarily the
    newest.
    """
    if not match:
        return None
    hits = [t for t in triggers
            if match.lower() in (t.get("slug") or "").lower()
            or match.lower() in (t.get("name") or "").lower()]
    if not hits:
        return None
    return max(hits, key=lambda t: t.get("created_at") or "")


def _fired_session(body: dict) -> str:
    """The session a fire_now response started, or "" when it named none.

    The response is {skipped, fire_id, results}; each result is a
    dispatcher envelope whose artefact_id names the session the fresh-
    session dispatch created (primer/trigger/subscribers). The newest
    session row is not authoritative (the agent may have run a newer
    unrelated session during setup), so the fire's own result wins.
    """
    for env in body.get("results") or []:
        if env.get("ok") and not env.get("skipped") and env.get("artefact_id"):
            return env["artefact_id"]
    return ""


async def _step_refs(page: Page, start_ms: int, match: str = "",
                     carried: dict[str, str] | None = None) -> dict[str, str]:
    """Per-step refs: the shot refs plus the run's session and trigger.

    {fired_session} is the session the story's fire_now step started (the
    fire_now response's artefact_id, carried across steps); {fired_ws} is
    the workspace that session's row lives in (person-scoped list, no
    workspace filter, because the agent may keep the run in a workspace of
    its own). {newest_trigger} is the newest scheduled trigger created
    after the story started, else the newest scheduled trigger.
    {match_trigger} is the newest trigger whose slug or name holds the
    story's trigger_match. trigger_slugs lists the rows the step's error
    names when a placeholder cannot be resolved.
    """
    data = await page.evaluate(
        """
        async () => {
            const status = await fetch('/v1/auth/status').then((r) => r.json());
            const main = (await (await fetch(
                '/v1/workspaces/' + status.default_workspace_id +
                '/main_session', { method: 'POST' })).json()).id;
            const sessions = (await (await fetch(
                '/v1/sessions?limit=50')).json()).items;
            const triggers = (await (await fetch('/v1/triggers')).json()).items;
            return {
                wid: status.default_workspace_id,
                main: main,
                sessions: sessions,
                triggers: triggers,
            };
        }
        """
    )
    sessions = data.get("sessions") or []
    triggers = data.get("triggers") or []
    fired = (carried or {}).get("fired_session", "")
    fired_row = next((s for s in sessions if s.get("id") == fired), {})
    scheduled = sorted((t for t in triggers
                        if (t.get("config") or {}).get("kind") == "scheduled"),
                       key=lambda t: t.get("created_at") or "", reverse=True)
    fresh_sched = [t for t in scheduled
                   if _ts_ms(t.get("created_at")) > start_ms]
    newest_trigger = (fresh_sched or scheduled)[:1]
    matched = _match_trigger(triggers, match)
    seen = sorted(triggers, key=lambda t: t.get("created_at") or "",
                  reverse=True)
    return {
        "wid": data["wid"],
        "main": data["main"],
        "fired_session": fired,
        "fired_ws": fired_row.get("workspace_id", ""),
        "newest_trigger": newest_trigger[0]["id"] if newest_trigger else "",
        "match_trigger": matched["id"] if matched else "",
        "trigger_slugs": ", ".join(
            t.get("slug") or t.get("id") or "?" for t in seen) or "none",
    }


async def _refs_for(page: Page, step: Step, start_ms: int,
                    match: str = "",
                    carried: dict[str, str] | None = None) -> dict[str, str]:
    """The step's refs, re-read until every placeholder it uses is filled.

    The fired run's row lands in the session list a moment after the fire,
    so a step that names its workspace waits out the claim (bounded by the
    step's timeout) instead of resolving it before the row exists. A
    placeholder that is still empty at the deadline fails the step with the
    step and the triggers seen named.
    """
    needed = _STEP_PLACEHOLDERS.findall(step.selector)
    deadline = time.monotonic() + _timeout_ms(step) / 1000
    while True:
        refs = await _step_refs(page, start_ms, match, carried)
        missing = [n for n in needed if not refs.get(n)]
        if not missing:
            return refs
        if time.monotonic() >= deadline:
            names = ", ".join("{" + n + "}" for n in missing)
            raise RuntimeError(
                f"the {step.kind} step could not resolve {names}; triggers "
                f"seen {refs.get('trigger_slugs') or 'none'}")
        await page.wait_for_timeout(2_000)


async def _run_step(page: Page, step: Step, refs: dict[str, str], base: str,
                    carried: dict[str, str] | None = None) -> None:
    if step.kind == "goto":
        await page.goto(base + step.selector.format(**refs),
                        wait_until="domcontentloaded")
    elif step.kind == "ask_primer":
        composer = page.get_by_test_id(COMPOSER_TESTID)
        await composer.fill(step.text)
        await composer.press("Enter")
    elif step.kind == "wait":
        if step.selector:
            loc = page.get_by_test_id(step.selector.format(**refs)).first
            if step.text or step.texts:
                # The element is already on screen and only its label
                # changes (the session state chip), so wait for the
                # wanted wording instead of the appearance.
                await expect(loc).to_have_text(
                    _wait_pattern(step.text, step.texts),
                    timeout=_timeout_ms(step))
            else:
                await loc.wait_for(state="visible", timeout=_timeout_ms(step))
        elif step.timeout_s:
            await page.wait_for_timeout(step.timeout_s * 1000)
    elif step.kind == "fire_now":
        target = (page.get_by_test_id(step.selector.format(**refs)) if step.selector
                  else page.locator('[data-testid^="trigger-row-fire-"]').first)
        # The fire-now control POSTs /v1/triggers/{id}/fire_now: intercept
        # the click's own response and read the session the fire started
        # (the dispatcher's envelope names it in artefact_id), because the
        # agent may have run a newer unrelated session during setup, so the
        # newest session row is not authoritative.
        async with page.expect_response(
                lambda r: r.request.method == "POST"
                and r.url.endswith("/fire_now"),
                timeout=_timeout_ms(step)) as info:
            await target.click(timeout=_timeout_ms(step))
        body = await (await info.value).json()
        sid = _fired_session(body)
        if not sid:
            raise RuntimeError(
                f"the fire_now response named no started session: {body}")
        if carried is not None:
            carried["fired_session"] = sid
    else:  # click and open_result: click the named element; the story adds a wait to settle it
        if not step.selector:
            # An empty selector would reach Playwright as a bare
            # get_by_test_id('') and fail opaquely; name the step instead.
            raise ValueError(f"the story's {step.kind} step has no selector: {step!r}")
        await page.get_by_test_id(step.selector.format(**refs)).first.click(
            timeout=_timeout_ms(step))


async def shoot(shots: list[Shot], server: str, out_dir: Path,
                storage_state: Path | None = None) -> list[Path]:
    """Shoot every shot in light and dark; returns the written WebP paths."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    base = server.rstrip("/")
    written: list[Path] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(viewport=SHOT_VIEWPORT,
                                            storage_state=storage_state)
        page = await context.new_page()
        try:
            await _boot(page, base)
            refs = await _refs(page)
            for shot in shots:
                target = f'[data-testid="{shot.wait_for.format(**refs)}"]'
                for dark in (False, True):
                    await page.emulate_media(color_scheme="dark" if dark else "light")
                    await page.goto(base + shot.path.format(**refs),
                                    wait_until="domcontentloaded")
                    await page.wait_for_selector(target, timeout=WAIT_TIMEOUT_MS)
                    await page.wait_for_timeout(SETTLE_MS)
                    clip = None
                    if shot.clip is not None:
                        clip = await page.get_by_test_id(shot.clip).first.bounding_box()
                    path = out / f"{shot.name}-{'dark' if dark else 'light'}.webp"
                    await page.screenshot(path=str(path), type="webp", clip=clip)
                    written.append(path)
        finally:
            await browser.close()
    return written


async def record(story: Story, server: str, out_dir: Path,
                 storage_state: Path | None = None,
                 color_scheme: Literal["dark", "light"] = "dark") -> Path:
    """Drive the story in a recording context; returns the saved WebM path.

    The story runs in the default workspace's main session (opened
    before the first step). The ask goes to the primer agent there, and
    the trigger it builds fires the story's run session; the fire_now
    step reads the started session from the fire's own response, so the
    story opens the run the fire started, not merely the newest session.
    The context's color scheme defaults to dark, because the docs site
    defaults to dark and a light clip would look wrong in it. A step that
    fails still saves the take (the partial WebM lands at the same path)
    and the error names the failing step, because a failed run is the
    footage most worth inspecting.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    base = server.rstrip("/")
    video_dir = out / f".{story.name}-video"
    video_dir.mkdir(exist_ok=True)
    dest: Path | None = None
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(
            viewport=RECORD_VIEWPORT, record_video_dir=str(video_dir),
            record_video_size=RECORD_VIEWPORT, color_scheme=color_scheme,
            storage_state=storage_state)
        page = await context.new_page()
        try:
            await _boot(page, base)
            refs = await _refs(page)
            await page.goto(base + "#/w/{wid}?doc=session:{main}".format(**refs),
                            wait_until="domcontentloaded")
            await page.wait_for_selector(
                f'[data-testid="{COMPOSER_TESTID}"]', timeout=WAIT_TIMEOUT_MS)
            start_ms = await page.evaluate("Date.now()")
            carried: dict[str, str] = {}
            for number, step in enumerate(story.steps, 1):
                try:
                    await _run_step(
                        page, step,
                        await _refs_for(page, step, start_ms,
                                        story.trigger_match, carried),
                        base, carried)
                except Exception as err:
                    # Name the failing step; the finally below still
                    # moves the video out of the hidden folder.
                    raise RuntimeError(
                        f"story {story.name} failed at step {number} "
                        f"({step.kind}): {err}") from err
        finally:
            await context.close()  # closing the context saves the video
            await browser.close()
            videos = sorted(video_dir.glob("*.webm"))
            if videos:
                # Save the take on a step failure too, so the footage
                # shows the failure (the error still propagates).
                dest = out / f"{story.name}.webm"
                shutil.move(str(videos[0]), dest)
                shutil.rmtree(video_dir)
    if dest is None:
        raise RuntimeError(f"the recording of {story.name} saved no video")
    return dest


def speed_up_factor(input_s: float, target_s: float) -> float:
    """How many times faster the input plays to land on target_s."""
    return input_s / target_s


def speed_up_commands(webm: Path, out: Path, label: Path, factor: float) -> list[str]:
    """The one ffmpeg command of speed_up, in full.

    setpts re-times the clip uniformly to `factor`x; the label PNG (see
    _label_png) is overlaid bottom right for the whole clip (the overlay
    holds the last frame of the one-frame PNG once it ends); the audio
    track is dropped.
    """
    graph = (f"setpts=PTS/{factor:.4f}[v];movie={label}[m];"
             f"[v][m]overlay=x=W-w-12:y=H-h-12[vout]")
    return ["ffmpeg", "-y", "-i", str(webm), "-filter_complex", graph,
            "-map", "[vout]", "-an", str(out)]


def _label_png(label: str, path: Path) -> None:
    """Render `label` as a PNG with a dark backing box, for the overlay.

    The hero shows the clip at roughly half of the 960 px recording
    width, so the type must read at half width, and 28 px type on a
    960 px frame is about 16 px there.
    """
    from PIL import Image, ImageDraw, ImageFont

    font = None
    for candidate in ("/System/Library/Fonts/Helvetica.ttc",
                      "/System/Library/Fonts/SFNS.ttf"):
        try:
            font = ImageFont.truetype(candidate, 28)
            break
        except OSError:
            continue
    if font is None:
        font = ImageFont.load_default()
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    box = probe.textbbox((0, 0), label, font=font)
    pad_x, pad_y = 14, 8
    img = Image.new("RGBA", (box[2] - box[0] + 2 * pad_x,
                             box[3] - box[1] + 2 * pad_y), (0, 0, 0, 170))
    draw = ImageDraw.Draw(img)
    draw.text((pad_x - box[0], pad_y - box[1]), label, font=font,
              fill=(255, 255, 255, 255))
    img.save(path)


def speed_up(webm: Path, out: Path, target_s: float, label: str) -> Path:
    """Re-time a recording uniformly so it lands on target_s, with `label`
    burned in bottom right; returns the written path.

    This host's ffmpeg has no drawtext (no freetype), so the label is
    rendered to a PNG with Pillow and composited with the overlay filter.
    """
    probe = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(webm)],
        text=True)
    factor = speed_up_factor(float(probe.strip()), target_s)
    out = Path(out)
    png = out.parent / f".{out.name}.label.png"
    try:
        _label_png(label, png)
        subprocess.run(speed_up_commands(webm, out, png, factor), check=True)
    finally:
        png.unlink(missing_ok=True)
    return out


@app.command("shots")
def shots_cmd(server: str = typer.Option(..., "--server"),
              out: Path = typer.Option(..., "--out"),
              state: Path | None = typer.Option(None, "--state",
                                                help="Playwright storage_state of a signed-in browser"),
              only: str | None = typer.Option(None, "--only",
                                              help="shoot only this SHOTS entry (by name)")) -> None:
    """Capture the SHOTS list, light and dark, from the live console."""
    selected = SHOTS if only is None else [s for s in SHOTS if s.name == only]
    if not selected:
        raise typer.BadParameter(
            f"no SHOTS entry named {only!r}; the names are: "
            + ", ".join(s.name for s in SHOTS))
    asyncio.run(shoot(selected, server, out, state))


@app.command("encode")
def encode_cmd(webm: Path, name: str = typer.Option(..., "--name"),
               out: Path = typer.Option(..., "--out")) -> None:
    """Run the MP4, WebM, GIF and poster encodes for one recording."""
    out = Path(out)
    source = webm
    outputs = {str(Path(c[-1]).resolve()) for c in ffmpeg_commands(webm, out, name)}
    staged = False
    if str(webm.resolve()) in outputs:
        # record() saves the recording at exactly this output path, so the
        # WebM re-encode would read and write the same file: stage a copy.
        source = webm.with_name(webm.name + ".in")
        shutil.copy2(webm, source)
        staged = True
    try:
        cmds = ffmpeg_commands(source, out, name)
        for cmd in cmds[:-1]:
            subprocess.run(cmd, check=True)
        subprocess.run(cmds[-1])  # the poster: some ffmpeg builds lack a webp encoder
        poster = out / f"{name}-poster.webp"
        if not poster.exists():
            # This ffmpeg build has no WebP encoder: ffmpeg extracts the
            # first frame and Pillow (which bundles libwebp) encodes the WebP.
            from PIL import Image

            frame = out / f"{name}-poster.png"
            subprocess.run(["ffmpeg", "-y", "-i", str(source), "-frames:v", "1",
                            str(frame)], check=True)
            Image.open(frame).convert("RGB").save(poster, "webp", quality=70)
            frame.unlink()
    finally:
        if staged:
            # The staged copy is internal, not an output: it goes when the
            # encodes are done, even if one of them failed.
            source.unlink()


@app.command("speed")
def speed_cmd(webm: Path, out: Path = typer.Option(..., "--out"),
              target: float = typer.Option(
                  ..., "--target", min=1.0,
                  help="target duration in seconds; the stories used about 15"),
              label: str = typer.Option("sped up", "--label",
                                        help="the burned-in label (e.g. 'sped up 20x')")) -> None:
    """Re-time a recording so it lands on --target, with the label burned in."""
    print(speed_up(webm, out, target, label))


if __name__ == "__main__":
    app()
