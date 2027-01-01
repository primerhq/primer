"""The live browser with a real ``agent-browser``, on the server's machine and in a Docker workspace: the agent asks for
a sign-in, the person does it in the pop-up and hands back, the next session of the workspace is signed in, and Take
control pauses a running turn."""

from __future__ import annotations

import os
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from playwright.sync_api import Locator, Page, Playwright, expect

from primer.model.workspace import BROWSER_RUNTIME_IMAGE
from tests._support.mock_llm import AfterTool, Rule
from tests._support.model_profiles import profile_id_for
from tests.ui_e2e._scripted_session import seed_scripted_agent, start_session
from tests.ui_e2e._session_seed import delete_paths

_TIMEOUT_MS = 90_000

_NAME, _PASSWORD, _SECRET = "alice", "open-sesame", "pineapple-7391"
_COOKIE = "journey_signed_in"
_HANDED_BACK = "I am done with the browser"
_SIGN_IN_TASK = "Read the secret word behind the sign-in."
_AGAIN_TASK = "Read the secret word once more."
_LONG_TASK = "Open the site and then wait."

# Each control fills a third of the window, so a click by fraction of the picture lands whatever its size.
_BOX = "position:fixed;left:0;width:100vw;height:33vh;box-sizing:border-box;font-size:6vh"
_SIGN_IN_PAGE = f"""<!doctype html><title>Sign in</title><body style="margin:0">
<form method="post" action="/login">
<input name="user" placeholder="name" style="{_BOX};top:0">
<input name="password" type="password" placeholder="password" style="{_BOX};top:33vh">
<button style="{_BOX};top:66vh">Sign in</button>
</form>
<script>document.querySelector('[name=user]').addEventListener('focus', () => fetch('/say', {{method: 'POST', body: 'focus'}}))</script>
"""
_WELCOME_PAGE = f"""<!doctype html><title>Welcome</title><body style="margin:0">
<h1>Welcome. The secret word is {_SECRET}.</h1>
<button style="{_BOX};top:66vh" onclick="fetch('/say', {{method: 'POST', body: 'pressed'}})">Press</button>
"""


@contextmanager
def _site(host: str) -> Iterator[tuple[str, list[str]]]:
    """A site with a sign-in on this machine, reached at ``host`` from a container too, and what its visitors did."""
    said: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            signed_in = f"{_COOKIE}=1" in self.headers.get("Cookie", "")
            self._answer(200, _WELCOME_PAGE if signed_in else _SIGN_IN_PAGE)

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
            if self.path == "/say":
                said.append(body)
                self._answer(200, "")
                return
            form = parse_qs(body)
            if form.get("user") != [_NAME] or form.get("password") != [_PASSWORD]:
                self._answer(200, _SIGN_IN_PAGE)
                return
            said.append("signed in")
            self._answer(303, "", {"Location": "/", "Set-Cookie": f"{_COOKIE}=1; Path=/; Max-Age=3600; HttpOnly"})

        def _answer(self, status: int, html: str, headers: dict[str, str] | None = None) -> None:
            data = html.encode()
            self.send_response(status)
            for name, value in {"Content-Type": "text/html; charset=utf-8", "Content-Length": str(len(data)), **(headers or {})}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://{host}:{server.server_port}/", said
    finally:
        server.shutdown()
        server.server_close()


def _exec(call_id: str, command: str) -> dict:
    return {"emit_tool": "workspace__exec", "emit_args": {"command": command, "description": call_id}, "emit_tool_call_id": call_id}


def _rules(url: str) -> list[Rule]:
    opened, read = f"agent-browser open {url}", "agent-browser get text body"
    return [
        # First: after a Take control the hand back is a new message, whatever the history holds.
        Rule(when_last_user_contains=_HANDED_BACK, emit_text="Back to work."),
        Rule(when_last_user_contains=_SIGN_IN_TASK, when_tool_result=False, **_exec("open1", opened)),
        AfterTool("open1", emit_tool="system__ask_user", emit_args={"prompt": "Please sign in on the page."}, emit_tool_call_id="ask1"),
        AfterTool("ask1", **_exec("read1", read)),
        AfterTool("read1", when_last_tool_result_contains=_SECRET, emit_text=f"I read it, the word is {_SECRET}."),
        Rule(when_last_user_contains=_AGAIN_TASK, when_tool_result=False, **_exec("open2", opened)),
        AfterTool("open2", **_exec("read2", read)),
        AfterTool("read2", when_last_tool_result_contains=_SECRET, emit_text=f"Already signed in, the word is {_SECRET}."),
        Rule(when_last_user_contains=_LONG_TASK, when_tool_result=False, **_exec("open3", opened)),
        AfterTool("open3", **_exec("wait3", "sleep 90")),
        AfterTool("wait3", emit_text="I waited long enough."),
    ]


def _wait_for(happened: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + _TIMEOUT_MS / 1000
    while not happened():
        assert time.monotonic() < deadline, what
        time.sleep(0.5)


def _press_until(page: Page, picture: Locator, down: float, happened: Callable[[], bool]) -> None:
    """Press the picture at a fraction of its height until the site says it arrived.

    Input opens a moment after the state line says so, and a command that Stop cut off can hold it some seconds.
    """
    deadline = time.monotonic() + _TIMEOUT_MS / 1000
    while not happened():
        assert time.monotonic() < deadline, f"a press at {down} of the picture never reached the page"
        box = picture.bounding_box()
        assert box is not None, "the picture is gone"
        picture.click(position={"x": box["width"] / 2, "y": box["height"] * down})
        page.wait_for_timeout(1_000)


def _workspace(c: httpx.Client, where: str, ids: dict, suffix: str, chromium: str, created: list[str]) -> str:
    """A workspace whose agents can start a browser: a privileged local one, or a container of the image that has one."""
    provider = ids["wp"]
    template = {"id": f"lb-browser-{suffix}", "description": "live browser journey"}
    if where == "docker":
        provider = f"lb-docker-{suffix}"
        made = c.post("/v1/workspace_providers", json={
            "id": provider, "provider": "container",
            "config": {
                "kind": "container", "runtime": "docker",
                "connection": {"kind": "socket", "socket_path": "/var/run/docker.sock"},
                "reachability": {"kind": "host_port", "bind_host": "127.0.0.1"},
            },
        })
        assert made.status_code == 201, made.text
        created.append(f"/v1/workspace_providers/{provider}")
        template["backend"] = {"kind": "container", "image": BROWSER_RUNTIME_IMAGE}
    else:
        template["backend"] = {"kind": "local", "privileged": True}
        template["env"] = {
            "AGENT_BROWSER_EXECUTABLE_PATH": chromium,
            # The runner forbids the user namespaces Chromium's own sandbox needs.
            "AGENT_BROWSER_ARGS": "--no-sandbox",
            "AGENT_BROWSER_IDLE_TIMEOUT_MS": "300000",
        }
    made = c.post("/v1/workspace_templates", json={**template, "provider_id": provider})
    assert made.status_code == 201, made.text
    created.append(f"/v1/workspace_templates/{template['id']}")
    made = c.post("/v1/workspaces", json={"template_id": template["id"]}, timeout=180.0)
    assert made.status_code == 201, made.text
    created.append(f"/v1/workspaces/{made.json()['id']}")
    return made.json()["id"]


@pytest.mark.parametrize("where", ["local", "docker"])
def test_a_person_signs_in_for_the_agent_and_takes_control(
    where: str,
    page: Page,
    playwright: Playwright,
    base_url: str,
    console_root_url: str,
    mock_llm_lan,
    tmp_path: Path,
    unique_suffix: str,
    console_messages: list[dict],
    assert_no_console_errors_fn,
) -> None:
    # CI installs it, so there a missing tool is a failure.
    if not os.environ.get("CI"):
        if where == "docker":
            pytest.skip("needs the browser image of this checkout, which the CI job builds")
        if shutil.which("agent-browser") is None:
            pytest.skip("npm install -g agent-browser@0.45.1")
    console_messages.clear()
    page.set_viewport_size({"width": 1366, "height": 1200})
    registry, mock_url = mock_llm_lan
    created: list[str] = []
    try:
        ids = seed_scripted_agent(base_url, mock_url, unique_suffix, tmp_path, prefix="lb", tools=["system__ask_user"])
        created += [
            f"/v1/llm_providers/{ids['llm']}",
            f"/v1/model_profiles/{profile_id_for(ids['llm'], ids['model_name'])}",
            f"/v1/workspace_providers/{ids['wp']}",
            f"/v1/workspace_templates/{ids['tpl']}",
            f"/v1/agents/{ids['agent']}",
            f"/v1/workspaces/{ids['workspace']}",
        ]
        host = urlsplit(mock_url).hostname or "127.0.0.1"
        with _site(host) as (url, said), httpx.Client(base_url=base_url, timeout=60.0) as c:
            wid = _workspace(c, where, ids, unique_suffix, playwright.chromium.executable_path, created)
            registry.register(ids["model_name"], _rules(url))

            def start(task: str) -> str:
                sid = start_session(c, ids, task, auto_start=True, workspace=wid)
                created.append(f"/v1/workspaces/{wid}/sessions/{sid}?force=true")
                page.goto(f"{console_root_url}/studio/w/{wid}/s/{sid}", wait_until="domcontentloaded")
                return sid

            popup = page.get_by_role("dialog", name="Browser")
            picture = popup.get_by_test_id("browser-page").locator("img")

            # The agent asks; the person opens the browser from the card, signs in and hands back.
            start(_SIGN_IN_TASK)
            page.get_by_test_id("gate-card").get_by_role("button", name="Open browser").click(timeout=_TIMEOUT_MS)
            expect(popup.get_by_text("The agent asks: Please sign in on the page.")).to_be_visible(timeout=_TIMEOUT_MS)
            _press_until(page, picture, 0.16, lambda: "focus" in said)
            page.keyboard.type(_NAME, delay=50)
            page.keyboard.press("Tab")
            page.keyboard.type(_PASSWORD, delay=50)
            _press_until(page, picture, 0.83, lambda: "signed in" in said)
            popup.get_by_role("button", name="Hand back").click()
            expect(popup).to_be_hidden(timeout=_TIMEOUT_MS)
            expect(page.get_by_text(f"I read it, the word is {_SECRET}.")).to_be_visible(timeout=_TIMEOUT_MS)

            # A second session of the workspace starts signed in.
            saved = {"path": ".tmp/browser/sign-ins.json"}
            _wait_for(
                lambda: _COOKIE in c.get(f"/v1/workspaces/{wid}/files/read", params=saved).text, "the sign-in was never saved",
            )
            start(_AGAIN_TASK)
            expect(page.get_by_text(f"Already signed in, the word is {_SECRET}.")).to_be_visible(timeout=_TIMEOUT_MS)

            # Take control of a running turn: the session pauses and the page takes input.
            sid = start(_LONG_TASK)
            _wait_for(
                lambda: "sleep 90" in c.get(f"/v1/sessions/{sid}/messages", params={"limit": 200}).text,
                "the long command never started",
            )
            page.get_by_role("button", name="Open browser").click(timeout=_TIMEOUT_MS)
            expect(popup.get_by_text("The agent is working.")).to_be_visible(timeout=_TIMEOUT_MS)
            popup.get_by_role("button", name="Take control").click()
            expect(popup.get_by_text("You have the browser. The agent is paused.")).to_be_visible(timeout=_TIMEOUT_MS)
            # Counted, as a repeated press during the sign-in can have hit this button already.
            pressed = said.count("pressed")
            _press_until(page, picture, 0.83, lambda: said.count("pressed") > pressed)
            assert c.get(f"/v1/sessions/{sid}").json()["status"] == "paused"
            popup.get_by_role("button", name="Hand back").click()
            expect(popup).to_be_hidden(timeout=_TIMEOUT_MS)
            expect(page.get_by_text("Back to work.")).to_be_visible(timeout=_TIMEOUT_MS)

        assert_no_console_errors_fn(console_messages, ignore_patterns=[r"status of 404"])
    finally:
        left = delete_paths(base_url, created)
        assert not left, f"seeded rows that could not be deleted: {left}"
