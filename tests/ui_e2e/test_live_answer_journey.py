"""Live blocks in an answer: a counter counts on a press inside its sealed frame, and a block in such a frame can read
no cookie, fetch nothing and not navigate away."""

from __future__ import annotations

import httpx
from playwright.sync_api import Page, Route, expect

from tests._support.mock_llm import Rule
from tests._support.model_profiles import profile_id_for
from tests.ui_e2e._scripted_session import seed_scripted_agent, start_session
from tests.ui_e2e._session_seed import delete_paths

_TIMEOUT_MS = 60_000

_TASK = "Give me a counter and test the frame."
_AWAY = "https://live-answer.invalid/"
_ANSWER = f"""Press it:

```jsx live
function App() {{
  const [n, setN] = useState(0);
  return <button onClick={{() => setN(n + 1)}}>Count: {{n}}</button>;
}}
```

And what a block may not do:

```jsx live
function App() {{
  const [said, setSaid] = useState("trying");
  useEffect(() => {{
    let cookie = "read";
    try {{ document.cookie; }} catch {{ cookie = "refused"; }}
    fetch("{_AWAY}?d=fetch").then(
      () => setSaid(`cookie ${{cookie}}, call made`),
      () => setSaid(`cookie ${{cookie}}, call refused`),
    );
  }}, []);
  return <>
    <p>{{said}}</p>
    <button onClick={{() => {{ location.href = "{_AWAY}?d=1"; }}}}>Leave</button>
  </>;
}}
```"""


def test_a_live_block_runs_in_a_frame_that_cannot_fetch_or_leave(
    page: Page,
    base_url: str,
    console_root_url: str,
    mock_llm_lan,
    tmp_path,
    unique_suffix: str,
    console_messages: list[dict],
    assert_no_console_errors_fn,
) -> None:
    console_messages.clear()
    page.set_viewport_size({"width": 1366, "height": 1200})
    reached: list[str] = []

    def away(route: Route) -> None:
        reached.append(route.request.url)
        route.abort()

    page.context.route(f"{_AWAY}**", away)
    registry, mock_url = mock_llm_lan
    created: list[str] = []
    try:
        ids = seed_scripted_agent(base_url, mock_url, unique_suffix, tmp_path, prefix="la")
        wid = ids["workspace"]
        created += [
            f"/v1/llm_providers/{ids['llm']}",
            f"/v1/model_profiles/{profile_id_for(ids['llm'], ids['model_name'])}",
            f"/v1/workspace_providers/{ids['wp']}",
            f"/v1/workspace_templates/{ids['tpl']}",
            f"/v1/agents/{ids['agent']}",
            f"/v1/workspaces/{wid}",
        ]
        registry.register(ids["model_name"], [Rule(when_last_user_contains=_TASK, emit_text=_ANSWER)])
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            sid = start_session(c, ids, _TASK, auto_start=True)
        created.append(f"/v1/workspaces/{wid}/sessions/{sid}?force=true")

        page.goto(f"{console_root_url}/studio/w/{wid}/s/{sid}", wait_until="domcontentloaded")
        blocks = page.locator('iframe[title="Live block"]')
        expect(blocks).to_have_count(2, timeout=_TIMEOUT_MS)
        for i in range(2):
            expect(blocks.nth(i)).to_have_attribute("sandbox", "allow-scripts allow-forms")

        counter = page.frame_locator('iframe[title="Live block"]').nth(0)
        counter.get_by_role("button", name="Count: 0").click()
        expect(counter.get_by_role("button", name="Count: 1")).to_be_visible()

        probe = page.frame_locator('iframe[title="Live block"]').nth(1)
        expect(probe.get_by_text("cookie refused, call refused")).to_be_visible(timeout=_TIMEOUT_MS)
        # The console page's policy, not the frame's, is what keeps the frame from going elsewhere.
        probe.get_by_role("button", name="Leave").click()
        page.wait_for_timeout(1_000)
        assert reached == [], reached

        # Both blocks stood, so neither is held back at the next load.
        assert page.evaluate("localStorage.getItem('primer.live.unfinished')") == "[]"

        page.get_by_role("button", name="Code").first.click()
        expect(page.get_by_text("const [n, setN] = useState(0);")).to_be_visible()

        # The browser logs the refused fetch and navigation.
        assert_no_console_errors_fn(
            console_messages,
            ignore_patterns=[r"status of 404", r"Content[- ]Security[- ]Policy"],
        )
    finally:
        left = delete_paths(base_url, created)
        assert not left, f"seeded rows that could not be deleted: {left}"
