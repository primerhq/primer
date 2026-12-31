"""A published page that calls a tool and runs an agent: what the page hears, and what primer asks the viewer above it.

The toolset, its policy and the agent belong to one test, and the runs work in the page's own workspace, so all of it goes again with
that test.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import NamedTuple

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from tests._support.mock_llm import AfterTool, Rule
from tests._support.model_profiles import profile_id_for
from tests.e2e.tool_jobs.harness import SLOW_SERVER
from tests.ui_e2e._scripted_session import seed_scripted_agent
from tests.ui_e2e._session_seed import delete_paths

_SLOW = 60_000
_ASKED = "Allow this call?"
INDEX = """<!doctype html>
<h1>Running</h1>
<button id="call">Call</button> <button id="run">Run</button> <button id="more">More</button>
<p id="question"></p> <button id="this-week">This week</button>
<pre id="live"></pre>
<output id="result"></output>
<script src="/a/_client/primer.js"></script>
<script type="module" src="page.js"></script>
"""
#: The page, with the names of its tool and its agent to fill in.
SCRIPT = """
const by = (id) => document.getElementById(id);
const show = (text) => { by("result").textContent = text; };
const on = (id, work) => by(id).addEventListener("click", () => {
  show("working");
  work().then(show, (error) => show("no: " + error.code));
});
const there = { workspace: "artifact" };
const rest = ({ status, text }) => status + ": " + text;
let run;
on("call", async () => {
  const args = { marker: "MARKER", seconds: 0, label: "page" };
  const { output, is_error } = await primer.callTool("TOOL", args, there);
  return is_error + ": " + output;
});
on("run", async () => {
  run = await primer.runAgent("AGENT", "Report, please", there);
  run.on("text_delta", ({ delta }) => { by("live").textContent += delta; });
  run.on("question", ({ id, prompt }) => {
    by("question").textContent = prompt;
    by("this-week").onclick = () => run.answer("This week", id);
  });
  return rest(await run.done());
});
on("more", async () => {
  await run.send("And before?");
  return rest(await run.done());
});
show("ready");
"""


def rules(tool: str, marker: str) -> list[Rule]:
    """The agent asks the person, writes with the tool that needs a yes, and reports. Asked for more, it only answers."""
    return [
        Rule(when_last_user_contains="And before?", emit_text="Nothing before that."),
        AfterTool("call_write", emit_text="The report is written.", text_chunk_words=1),
        AfterTool(
            "call_ask", emit_tool=tool, emit_args={"marker": marker, "seconds": 0, "label": "agent"}, emit_tool_call_id="call_write",
        ),
        Rule(emit_tool="system__ask_user", emit_args={"prompt": "Which week?"}, emit_tool_call_id="call_ask"),
    ]


class Made(NamedTuple):
    url: str
    tool: str


@pytest.fixture
def made(base_url: str, tmp_path, unique_suffix: str, mock_llm_lan) -> Iterator[Made]:
    """The page, allowed to call one tool that needs approval and to run one agent that uses it too."""
    registry, mock_url = mock_llm_lan
    toolset = f"pr-{unique_suffix}"
    tool, marker = f"{toolset}__slow_write", str(tmp_path / "starts.txt")
    created: list[str] = []
    try:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            r = c.post("/v1/toolsets", json={"id": toolset, "provider": "mcp", "config": {
                "transport": "stdio", "config": {"command": ["python", str(SLOW_SERVER)]},
            }})
            assert r.status_code == 201, r.text
            created.append(f"/v1/toolsets/{toolset}")
            r = c.post("/v1/tool_approval_policies", json={
                "id": f"pol-{toolset}", "toolset_id": toolset, "tool_name": "slow_write", "enabled": True, "approval": {"type": "required"},
            })
            assert r.status_code == 201, r.text
            created.append(f"/v1/tool_approval_policies/pol-{toolset}")
            assert c.post("/v1/tool_approval_policies/invalidate").status_code == 202

            ids = seed_scripted_agent(base_url, mock_url, unique_suffix, tmp_path, prefix="pr", tools=["system__ask_user", tool])
            # The workspace goes first, with its sessions: an agent that one of them runs is not deleted.
            created += [
                f"/v1/llm_providers/{ids['llm']}", f"/v1/model_profiles/{profile_id_for(ids['llm'], ids['model_name'])}",
                f"/v1/agents/{ids['agent']}", f"/v1/workspace_providers/{ids['wp']}", f"/v1/workspace_templates/{ids['tpl']}",
                f"/v1/workspaces/{ids['workspace']}",
            ]
            registry.register(ids["model_name"], rules(tool, marker))
            script = SCRIPT.replace("MARKER", marker).replace("TOOL", tool).replace("AGENT", ids["agent"])
            for name, text, media_type in (("index.html", INDEX, "text/html"), ("page.js", script, "text/javascript")):
                put = c.put(
                    f"/v1/workspaces/{ids['workspace']}/stored_files/content", params={"path": f"site/{name}"},
                    content=text.encode(), headers={"content-type": media_type},
                )
                assert put.status_code == 200, put.text
            page = c.post("/v1/_test/artifacts", json={
                "workspace_id": ids["workspace"], "path": "site", "title": f"Running {unique_suffix}",
                "needs": [{"kind": "tool", "id": tool}, {"kind": "agent", "id": ids["agent"]}],
            })
            if page.status_code == 404 and page.json()["detail"] == "Not Found":
                pytest.skip("the server has no test endpoints (PRIMER_ENABLE_TEST_ENDPOINTS=1)")
            assert page.status_code == 200, page.text
        yield Made(f"{base_url}/a/{page.json()['slug']}", tool)
    finally:
        left_over = delete_paths(base_url, created)
        assert not left_over, f"seeded rows that could not be deleted: {left_over}"


def _shows(page: Page, text: str) -> None:
    """What the page's own ``#result`` says."""
    expect(page.frame_locator("iframe").locator("#result")).to_have_text(text, timeout=_SLOW)


def _press(page: Page, button: str) -> None:
    page.frame_locator("iframe").locator(f"#{button}").click()


def _approval(page: Page, made: Made, label: str) -> Locator:
    """The pop-up, with the page, the tool and what it is called with."""
    popup = page.get_by_role("dialog", name=_ASKED)
    expect(popup).to_be_visible(timeout=_SLOW)
    expect(popup).to_contain_text("Running")
    expect(popup).to_contain_text(made.tool)
    expect(popup.get_by_label("Arguments")).to_contain_text(f'"label": "{label}"')
    return popup


def _allow_the_page(page: Page) -> None:
    question = page.get_by_role("dialog", name="Let this page use primer as you?")
    question.get_by_role("button", name="Allow").click(timeout=_SLOW)


def test_a_tool_that_needs_a_yes_is_approved_above_the_page(page: Page, made: Made) -> None:
    """The page gets what the tool answered after a yes, and that there is none after the pop-up was closed."""
    page.goto(made.url)
    _shows(page, "ready")

    _press(page, "call")
    _allow_the_page(page)
    _approval(page, made, "page").get_by_role("button", name="Approve").click(timeout=_SLOW)
    _shows(page, "false: write finished page")

    _press(page, "call")
    popup = _approval(page, made, "page")
    expect(popup.get_by_role("button", name="Approve")).to_be_enabled(timeout=_SLOW)
    page.keyboard.press("Escape")
    _shows(page, "no: rejected")
    expect(popup).to_be_hidden()


def test_a_page_runs_an_agent_and_primer_asks_what_the_page_may_not_answer(page: Page, made: Made) -> None:
    """The page hears the question and answers it. The approval comes up above it, and then the text arrives piece by piece."""
    page.goto(made.url)
    _shows(page, "ready")

    _press(page, "run")
    _allow_the_page(page)
    inside = page.frame_locator("iframe")
    expect(inside.locator("#question")).to_have_text("Which week?", timeout=_SLOW)
    expect(page.get_by_role("dialog")).to_be_hidden()
    _press(page, "this-week")

    _approval(page, made, "agent").get_by_role("button", name="Approve").click(timeout=_SLOW)
    _shows(page, "done: The report is written.")
    expect(inside.locator("#live")).to_have_text("The report is written.")

    _press(page, "more")
    _shows(page, "done: Nothing before that.")
