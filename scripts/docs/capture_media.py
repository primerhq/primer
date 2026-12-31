"""Capture the README's pictures and the story recordings from a live console.

The console runs at <server>/console against a pinned instance; take the pictures after the recordings, so they hold
real data. `shots` takes the SHOTS list, `encode` runs the four ffmpeg commands for a recording, `speed` re-times one.
A path or a step's selector may name {wid}, {main}, {fired_ws} and {fired_session}.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import typer
from playwright.async_api import Page, async_playwright

app = typer.Typer(add_completion=False, help="Capture the README's pictures and recordings from a live console.")

# Below 1024 px the console starts with its left list shut, and the stories end on that list.
RECORD_VIEWPORT = {"width": 1040, "height": 650}
SHOT_VIEWPORT = {"width": 1280, "height": 800}
SETTLE_MS = 600  # a beat for the page to settle after its wait target appears
HOLD_MS = 3_000  # the take ends on the answer, not on the click before it
POLL_MS = 1_000
WAIT_TIMEOUT_MS = 30_000

# Every test id and fixed label the two scripts look for, so one test can tell when the console stops having one.
# {} is where the console's source puts something of its own.
CONSOLE = {
    "composer": "composer-input",
    "answer": "assistant-turn",
    "question": "gate-card",
    "page": "document-preview",
    "new": "New {}",
    "backend": "Provider backend",
    "documents": "Documents",
    "more": "Show more",
    "fire": "Fire {} now",
    "expand": "Expand{} workspace {}",
    "team": "Multiplexed Chat",
    "toasts": "fixed bottom-4 right-4",
}
_CALM_POLLS = 10  # a child's end wakes its parent a moment later, so one quiet look proves nothing
_MAIN = "/studio/w/{wid}/s/{main}"
# A toast is never part of a story, so every page hides the toast stack.
_TOAST_CSS = f'div[aria-live="polite"].{".".join(CONSOLE["toasts"].split())} {{ display: none !important }}'
_HIDE_TOASTS = (
    "document.addEventListener('DOMContentLoaded', () => { const s = document.createElement('style');"
    f" s.textContent = {json.dumps(_TOAST_CSS)}; document.head.append(s); }});"
)


def _by_test_id(test_id: str) -> str:
    return f'[data-testid="{test_id}"]'


@dataclass(frozen=True)
class Shot:
    """One README picture, written as <name>.webp.

    clicks are (role, name) pairs, run in order before wait_for, for views the console gives no address.
    """

    name: str
    path: str
    wait_for: str
    clicks: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Step:
    """One driven action of a story recording.

    ask_primer sends text and waits until every session rests with the story's trigger made; goto opens the address in
    selector; fire_now fires that trigger; wait waits for the session in selector to rest; show waits for that test
    id; expand opens that workspace in the left list. ask_team sends text and waits for the first session the main one
    starts; read_team opens the main one's Multiplexed Chat from the left list; wait_team waits until nobody works.
    """

    kind: Literal["ask_primer", "goto", "fire_now", "wait", "show", "expand", "ask_team", "read_team", "wait_team"]
    text: str = ""
    selector: str = ""
    timeout_s: int = 0


@dataclass(frozen=True)
class Story:
    """A recording: a named sequence of console steps.

    The agent may build a second trigger (a watch) that is newer than the wanted one, so the story
    fires the newest trigger whose slug or name holds trigger_match.
    """

    name: str
    steps: list[Step]
    trigger_match: str = ""


# pillar-people is last and needs an open question; take it alone with --only.
SHOTS: list[Shot] = [
    Shot("pillar-sessions", _MAIN, _by_test_id(CONSOLE["answer"])),
    # The open list is the picture: the kinds of model the console can talk to.
    Shot("pillar-models", "/platform/providers", "role=option",
         (("button", CONSOLE["new"].format("llm")), ("combobox", CONSOLE["backend"]))),
    # The last click brings the page back to its top, where the reader is.
    Shot("pillar-knowledge", "/platform/collections/system", _by_test_id(CONSOLE["page"]),
         (("button", "the-core-kit"), ("tab", CONSOLE["documents"]))),
    Shot("pillar-people", _MAIN, _by_test_id(CONSOLE["question"])),
]


def ffmpeg_commands(webm: Path, out_dir: Path, name: str) -> list[list[str]]:
    """The four encodes of one story recording, in order: MP4, WebM, GIF, poster.

    The MP4 (H.264, yuv420p, faststart) and WebM (VP9) are the site's
    <video> sources, the 800 px two-pass-palette GIF the README's, and the
    one-frame WebP the video's poster; every encode drops the audio track.
    Ten pictures a second without dithering keep the GIF a third smaller.
    """
    out = Path(out_dir)
    return [
        ["ffmpeg", "-y", "-i", str(webm), "-an", "-c:v", "libx264",
         "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out / f"{name}.mp4")],
        ["ffmpeg", "-y", "-i", str(webm), "-an", "-c:v", "libvpx-vp9", "-crf", "32",
         "-b:v", "0", "-pix_fmt", "yuv420p", str(out / f"{name}.webm")],
        ["ffmpeg", "-y", "-i", str(webm),
         "-vf", "fps=10,scale=800:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];"
                "[s1][p]paletteuse=dither=none:diff_mode=rectangle", str(out / f"{name}.gif")],
        ["ffmpeg", "-y", "-i", str(webm), "-frames:v", "1", "-q:v", "70",
         str(out / f"{name}-poster.webp")],
    ]


async def _api(page: Page, path: str, method: str = "GET") -> dict:
    """The server's JSON answer to `path`, asked from the signed-in page."""
    got = await page.evaluate(
        "async ([path, method]) => { const r = await fetch(path, { method });"
        " return { status: r.status, body: await r.json() }; }", [path, method])
    if got["status"] >= 400:
        raise RuntimeError(f"{method} {path} answered {got['status']}: {got['body']}")
    return got["body"]


async def _refs(page: Page) -> dict[str, str]:
    """The default workspace and its main session, which is ENSURED so a re-run never adds one."""
    wid = (await _api(page, "/v1/auth/status"))["default_workspace_id"]
    main = await _api(page, f"/v1/workspaces/{wid}/main_session", "POST")
    return {"wid": wid, "main": main["id"]}


async def _fail_on_question(page: Page, row: dict) -> None:
    pending = await _api(page, f"/v1/yields/pending?workspace_id={row['workspace_id']}&limit=500")
    for item in pending["items"]:
        if item["session_id"] == row["id"] and item["kind"] in ("ask", "approval"):
            asked = item.get("prompt") or (item.get("approval") or {}).get("tool_name")
            raise RuntimeError(f"session {row['id']} is waiting on you: {asked}")


async def _wait_for_rest(page: Page, sid: str, before: dict, timeout_ms: float) -> dict:
    """Poll the session's row until a turn after `before` has ended, or the session has ({} for a new run); returns it.

    The screen is not read: right after an ask it still shows the state from before it.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        row = await _api(page, f"/v1/sessions/{sid}")
        if row["parked_status"] == "parked":
            await _fail_on_question(page, row)
        error = row["last_turn_error"]
        if error and error != before.get("last_turn_error"):
            raise RuntimeError(f"a turn of session {sid} failed: {error['code']}")
        if row["status"] == "ended" and before.get("status") != "ended":
            if row["ended_reason"] not in (None, "completed"):
                raise RuntimeError(f"session {sid} ended: {row['ended_reason']}")
            return row
        turned = row["turn_no"] > before.get("turn_no", 0)
        if turned and row["turn_status"] == "idle" and not row["parked_status"]:
            return row
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"session {sid} did not come to rest: status {row['status']}, "
                f"turn {row['turn_status']}, parked {row['parked_status']}")
        await page.wait_for_timeout(POLL_MS)


def _match_trigger(triggers: list[dict], match: str) -> dict | None:
    """The newest trigger whose slug or name holds `match`, case-insensitively."""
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

    The newest session row is not the answer: the agent may have run an unrelated one during setup.
    """
    for env in body.get("results") or []:
        if env.get("ok") and not env.get("skipped") and env.get("artefact_id"):
            return env["artefact_id"]
    return ""


def _named(rows: list[dict], row_id: str) -> tuple[str, int]:
    """A row's shown name, and which button of that name is its own: the console lists rows in the server's order."""
    shown = {row["id"]: row.get("name") or row["id"] for row in rows}
    twins = [key for key, name in shown.items() if name == shown[row_id]]
    return shown[row_id], twins.index(row_id)


async def _send(page: Page, text: str) -> None:
    composer = page.get_by_test_id(CONSOLE["composer"])
    await composer.fill(text)
    await composer.press("Enter")


async def _below(page: Page, main: str) -> dict:
    return await _api(page, f"/v1/sessions/{main}/descendants")


async def _wait_for_team(page: Page, main: str, timeout_ms: float) -> None:
    """Poll until the main session and all below it have rested for a while; one that waits for a person fails."""
    deadline = time.monotonic() + timeout_ms / 1000
    calm, turn = 0, None
    while calm < _CALM_POLLS:
        row = await _wait_for_rest(page, main, {}, timeout_ms)
        below = await _below(page, main)
        if below["needs_person"]:
            raise RuntimeError(f"a session below {main} waits for a person")
        # A turn the main one took since the last look may have been a child's report, and the next can follow.
        calm = 0 if below["running"] or row["turn_no"] != turn else calm + 1
        turn = row["turn_no"]
        if time.monotonic() >= deadline:
            raise RuntimeError(f"the sessions below {main} did not come to rest: {below['running']} still work")
        await page.wait_for_timeout(POLL_MS)


async def _setup_done(page: Page, match: str) -> bool:
    """The matching trigger exists and no session is in a turn: a run still going makes the trigger skip a fire."""
    triggers = (await _api(page, "/v1/triggers"))["items"]
    sessions = (await _api(page, "/v1/sessions?limit=200"))["items"]
    return _match_trigger(triggers, match) is not None and all(s["turn_status"] == "idle" for s in sessions)


async def _fire(page: Page, match: str, timeout_ms: float) -> dict[str, str]:
    """Click the matching trigger's fire button; returns the started session and its workspace."""
    triggers = (await _api(page, "/v1/triggers"))["items"]
    hit = _match_trigger(triggers, match)
    if hit is None:
        seen = ", ".join(t.get("slug") or t["id"] for t in triggers) or "none"
        raise RuntimeError(f"no trigger matches {match!r}; triggers seen {seen}")
    name, index = _named(triggers, hit["id"])
    button = page.get_by_role("button", name=CONSOLE["fire"].format(name), exact=True).nth(index)
    async with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/fire_now"), timeout=timeout_ms) as info:
        await button.click(timeout=timeout_ms)
    body = await (await info.value).json()
    sid = _fired_session(body)
    if not sid:
        raise RuntimeError(f"the fire_now response named no started session: {body}")
    row = await _api(page, f"/v1/sessions/{sid}")
    return {"fired_session": sid, "fired_ws": row["workspace_id"]}


async def _run_step(page: Page, step: Step, refs: dict[str, str], base: str,
                    trigger_match: str = "") -> dict[str, str]:
    """Run one step; returns the refs it adds."""
    target = step.selector.format(**refs)
    timeout_ms = step.timeout_s * 1000 or WAIT_TIMEOUT_MS
    if step.kind == "ask_primer":
        before = await _api(page, f"/v1/sessions/{refs['main']}")
        await _send(page, step.text)
        await _wait_for_rest(page, refs["main"], before, timeout_ms)
        # The agent may end a turn on a test run of its own and go on when that run reports back.
        deadline = time.monotonic() + timeout_ms / 1000
        while not await _setup_done(page, trigger_match):
            if time.monotonic() >= deadline:
                raise RuntimeError(f"the setup did not rest with a trigger that matches {trigger_match!r}")
            await page.wait_for_timeout(POLL_MS)
            await _wait_for_rest(page, refs["main"], {}, timeout_ms)
    elif step.kind == "goto":
        await page.goto(base + target, wait_until="domcontentloaded")
    elif step.kind == "fire_now":
        return await _fire(page, trigger_match, timeout_ms)
    elif step.kind == "wait":
        await _wait_for_rest(page, target, {}, timeout_ms)
    elif step.kind == "show":
        await page.get_by_test_id(target).first.wait_for(timeout=timeout_ms)
    elif step.kind == "ask_team":
        before = (await _below(page, refs["main"]))["total"]  # an earlier take left its own
        await _send(page, step.text)
        deadline = time.monotonic() + timeout_ms / 1000
        while (await _below(page, refs["main"]))["total"] <= before:
            if time.monotonic() >= deadline:
                raise RuntimeError("the agent started no session")
            await page.wait_for_timeout(POLL_MS)
    elif step.kind == "read_team":
        # The open session's row; its menu names the view once a session is below it.
        await page.get_by_role("treeitem", selected=True).click(button="right", timeout=timeout_ms)
        await page.wait_for_timeout(SETTLE_MS)  # long enough to be read in the recording
        await page.get_by_role("menuitem", name=CONSOLE["team"]).click(timeout=timeout_ms)
    elif step.kind == "wait_team":
        await _wait_for_team(page, refs["main"], timeout_ms)
    else:  # expand
        name, index = _named((await _api(page, "/v1/workspaces?limit=100"))["items"], target)
        toggle = page.get_by_role("button", name=CONSOLE["expand"].format("", name), exact=True)
        await toggle.nth(index).click(timeout=timeout_ms)
    return {}


async def _click(page: Page, role: str, name: str) -> None:
    """Click the first element of that role and name; a paged list is read on until it holds one."""
    target = page.get_by_role(role, name=name).first
    more = page.get_by_role("button", name=CONSOLE["more"], exact=True)
    await target.or_(more).first.wait_for(timeout=WAIT_TIMEOUT_MS)
    while not await target.count() and await more.count():
        async with page.expect_response(lambda r: "after_path=" in r.url, timeout=WAIT_TIMEOUT_MS):
            # The list reads on by itself once its end is in view; a click could come after the button is gone.
            await more.scroll_into_view_if_needed()
        await page.wait_for_timeout(POLL_MS)  # the new rows render after the answer
    await target.click(timeout=WAIT_TIMEOUT_MS)


async def shoot(shots: list[Shot], server: str, out_dir: Path,
                storage_state: Path | None = None) -> list[Path]:
    """Take every shot, dark; returns the written WebP paths."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    base = server.rstrip("/") + "/console"
    written: list[Path] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(viewport=SHOT_VIEWPORT, color_scheme="dark", timezone_id="UTC",
                                            storage_state=storage_state)
        await context.add_init_script(_HIDE_TOASTS)
        page = await context.new_page()
        try:
            await page.goto(base, wait_until="domcontentloaded")
            refs = await _refs(page)
            for shot in shots:
                await page.goto(base + shot.path.format(**refs), wait_until="domcontentloaded")
                for role, name in shot.clicks:
                    await _click(page, role, name)
                await page.wait_for_selector(shot.wait_for, timeout=WAIT_TIMEOUT_MS)
                await page.wait_for_timeout(SETTLE_MS)
                path = out / f"{shot.name}.webp"
                await page.screenshot(path=str(path), type="webp")
                written.append(path)
        finally:
            await browser.close()
    return written


async def record(story: Story, server: str, out_dir: Path,
                 storage_state: Path | None = None,
                 color_scheme: Literal["dark", "light"] = "dark") -> Path:
    """Drive the story in the default workspace's main session; returns the saved WebM path.

    A step that fails still saves the take, because a failed run is the footage most worth inspecting.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    base = server.rstrip("/") + "/console"
    video_dir = out / f".{story.name}-video"
    # A run that was killed leaves its video here, and it could be taken for this one.
    shutil.rmtree(video_dir, ignore_errors=True)
    video_dir.mkdir()
    dest: Path | None = None
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(
            viewport=RECORD_VIEWPORT, record_video_dir=str(video_dir),
            record_video_size=RECORD_VIEWPORT, color_scheme=color_scheme, timezone_id="UTC",
            storage_state=storage_state)
        await context.add_init_script(_HIDE_TOASTS)
        page = await context.new_page()
        try:
            await page.goto(base, wait_until="domcontentloaded")
            refs = await _refs(page)
            await page.goto(base + _MAIN.format(**refs), wait_until="domcontentloaded")
            await page.wait_for_selector(_by_test_id(CONSOLE["composer"]), timeout=WAIT_TIMEOUT_MS)
            for number, step in enumerate(story.steps, 1):
                try:
                    refs = {**refs, **await _run_step(page, step, refs, base, story.trigger_match)}
                except Exception as err:
                    raise RuntimeError(
                        f"story {story.name} failed at step {number} ({step.kind}): {err}") from err
            await page.wait_for_timeout(HOLD_MS)
        finally:
            await context.close()  # closing the context saves the video
            await browser.close()
            videos = sorted(video_dir.glob("*.webm"))
            if videos:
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

    The hero shows the clip at roughly half of the recording width, so
    the type must still read at half size.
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
    """Capture the README's pictures, dark, from the live console."""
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
