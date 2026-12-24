"""Editing in the console keeps every setting the form does not show.

An agent, an approval policy and a workspace template are seeded with settings
their forms have no field for, one thing is changed in a real browser against a
live server, and the row is read back: nothing else may have moved. The policy
says who may approve a tool call, so an edit that dropped its approvers would be
a security loss.

The tests skip when the server does not serve ``/console/``.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._support.model_profiles import agent_model, seed_llm_provider_with

_TIMEOUT_MS = 30_000


@pytest.fixture(scope="module")
def console_root_url(base_url: str) -> str:
    """The SPA root, or a clean skip when the server has no build to serve."""
    url = f"{base_url}/console/"
    try:
        with httpx.Client(timeout=10.0) as c:
            resp = c.get(url)
    except httpx.HTTPError as exc:
        pytest.skip(f"server at {base_url} not reachable: {exc}")
    if resp.status_code != 200:
        pytest.skip(
            f"{url} answered {resp.status_code}: the server has no "
            "console build (run pnpm build inside web/)"
        )
    return url.rstrip("/")


def _save(page: Page, path: str) -> None:
    with page.expect_response(
        lambda r: r.request.method == "PUT" and r.url.endswith(path),
        timeout=_TIMEOUT_MS,
    ) as answer:
        page.get_by_role("button", name="Save changes").click()
    assert answer.value.status == 200, answer.value.text()


def test_editing_an_agent_keeps_the_settings_its_form_does_not_show(
    page: Page, base_url: str, console_root_url: str, unique_suffix: str,
) -> None:
    provider_id = f"llm-keep-{unique_suffix}"
    agent_id = f"ag-keep-{unique_suffix}"
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = seed_llm_provider_with(c, {
            "id": provider_id, "provider": "ollama",
            "config": {"url": "http://127.0.0.1:9999"},
            "models": [{"name": "fake-model", "context_length": 4096}],
            "limits": {"max_concurrency": 1},
        })
        assert r.status_code == 201, r.text
        r = c.post("/v1/agents", json={
            "id": agent_id, "model": agent_model(provider_id, "fake-model"),
            "description": "before the journey", "default_priority": 40,
            "temperature": 0.4, "max_output_tokens": 1024, "max_tool_turns": None,
            "reasoning_only_retries": 1, "max_turn_seconds": 3600,
            "turn_continuation_steps": 2,
            "tools": ["system__invoke_agent", "web__web_search"],
            "system_prompt": ["You triage refunds.", "Be brief."],
            "compaction_prompt": ["Keep the cited sources."],
            "compaction_tool_access": True, "compaction_trigger_ratio": 0.7,
            "compaction_prune_per_output_tokens": 1000,
            "compaction_prune_total_threshold": 5000,
            "allow_external_tools": True, "use_workspace_instructions": False,
            "response_format": {"type": "object"}, "tts_voice": "alloy",
        })
        assert r.status_code == 201, r.text
        before = c.get(f"/v1/agents/{agent_id}").json()
    try:
        page.goto(
            f"{console_root_url}/platform/agents/{agent_id}",
            wait_until="domcontentloaded",
        )
        description = page.get_by_label("Description")
        expect(description).to_have_value("before the journey", timeout=_TIMEOUT_MS)
        description.fill("edited by the journey")
        _save(page, f"/v1/agents/{agent_id}")

        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            after = c.get(f"/v1/agents/{agent_id}").json()
        assert after == {**before, "description": "edited by the journey"}
    finally:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            c.delete(f"/v1/agents/{agent_id}")
            c.delete(f"/v1/llm_providers/{provider_id}")


def test_switching_a_gate_on_keeps_who_may_approve_it(
    page: Page, base_url: str, console_root_url: str, unique_suffix: str,
) -> None:
    policy_id = f"pol-keep-{unique_suffix}"
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.post("/v1/tool_approval_policies", json={
            "id": policy_id, "toolset_id": "web", "tool_name": "web_search",
            "enabled": False, "approval": {"type": "required"},
            "timeout_seconds": 90, "preview_args": ["query"],
            "approvers": {"kind": "roles", "roles": ["admin"], "users": []},
        })
        assert r.status_code == 201, r.text
        before = c.get(f"/v1/tool_approval_policies/{policy_id}").json()
    try:
        page.goto(
            f"{console_root_url}/platform/approvals",
            wait_until="domcontentloaded",
        )
        # A seeded install has more gates than one page, so page to this one.
        rows = page.get_by_role("list", name="policies").get_by_role("listitem")
        row = rows.filter(has_text="web - web_search")
        next_page = page.get_by_role("button", name="Next")
        expect(rows.first).to_be_visible(timeout=_TIMEOUT_MS)
        while row.count() == 0 and next_page.is_enabled():
            first = rows.first.inner_text()
            next_page.click()
            expect(rows.first).not_to_have_text(first, timeout=_TIMEOUT_MS)
        row.get_by_role("button", name="Edit").click(timeout=_TIMEOUT_MS)
        sheet = page.get_by_role("dialog")
        expect(sheet.get_by_label("Tool name")).to_have_value(
            "web_search", timeout=_TIMEOUT_MS
        )
        sheet.get_by_role("switch", name="Enabled").click()
        _save(page, f"/v1/tool_approval_policies/{policy_id}")

        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            after = c.get(f"/v1/tool_approval_policies/{policy_id}").json()
        assert after == {**before, "enabled": True}
    finally:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            c.delete(f"/v1/tool_approval_policies/{policy_id}")


def test_editing_a_template_keeps_what_its_form_does_not_show(
    page: Page, base_url: str, console_root_url: str, unique_suffix: str,
    tmp_path,
) -> None:
    wp_id = f"wp-keep-{unique_suffix}"
    tpl_id = f"tpl-keep-{unique_suffix}"
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.post("/v1/workspace_providers", json={
            "id": wp_id, "provider": "local",
            "config": {"kind": "local", "root_path": str(tmp_path)},
        })
        assert r.status_code == 201, r.text
        r = c.post("/v1/workspace_templates", json={
            "id": tpl_id, "description": "before the journey",
            "provider_id": wp_id, "backend": {"kind": "local"},
            "files": [{
                "path": "notes.txt",
                "source": {"kind": "inline", "content": "keep me"},
            }],
            "env": {"API_TOKEN": "made-up-value"},
            # One command of two lines: the form shows it as two.
            "init_commands": ["echo one\necho two"],
            "strict_write_locking": True,
            "resources": {"cpu_cores": 1, "memory_bytes": 1073741824},
        })
        assert r.status_code == 201, r.text
        before = c.get(f"/v1/workspace_templates/{tpl_id}").json()
    try:
        page.goto(
            f"{console_root_url}/platform/templates",
            wait_until="domcontentloaded",
        )
        rows = page.get_by_role("list", name="templates").get_by_role("listitem")
        row = rows.filter(has_text=tpl_id)
        next_page = page.get_by_role("button", name="Next")
        expect(rows.first).to_be_visible(timeout=_TIMEOUT_MS)
        while row.count() == 0 and next_page.is_enabled():
            first = rows.first.inner_text()
            next_page.click()
            expect(rows.first).not_to_have_text(first, timeout=_TIMEOUT_MS)
        row.get_by_role("button", name=f"Actions for {tpl_id}").click(
            timeout=_TIMEOUT_MS
        )
        page.get_by_role("menuitem", name="Edit").click()
        description = page.get_by_role("dialog").get_by_label("Description")
        expect(description).to_have_value("before the journey", timeout=_TIMEOUT_MS)
        description.fill("edited by the journey")
        _save(page, f"/v1/workspace_templates/{tpl_id}")

        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            after = c.get(f"/v1/workspace_templates/{tpl_id}").json()
        assert after == {**before, "description": "edited by the journey"}
    finally:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            c.delete(f"/v1/workspace_templates/{tpl_id}")
            c.delete(f"/v1/workspace_providers/{wp_id}")
