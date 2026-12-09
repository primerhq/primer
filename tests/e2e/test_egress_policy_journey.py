"""The egress allowlist setting applies without a restart (egress-allowlist-setting plan, Task 3).

Three scripted agent sessions (one per phase) each call ``web__http_request`` once, at the e2e server itself:
loopback, a private address the guard refuses by default. The mock LLM's registry is the polling surface (a
deadline, 0.5 s apart, no fixed sleep): the tool's result comes back in the request that follows the tool call,
and the guard's live list is what flips it.

* With nothing allowed, the loopback call is refused, and the refusal names the setting;
* an admin's ``PUT /v1/egress_policy {"allow": ["127.0.0.1"]}`` -> the same call succeeds within 5 s (a PUT
  applies to its own process at once and to every other process within the 5 s lifespan refresh);
* a ``PUT {"allow": []}`` that removes the entry -> refused again within 5 s;
* a floor entry (``169.254.0.0/16``) is a 422 that names it and stores nothing.

No hand-written wiki: the workspace, the scripted agents and the mock LLM are all provisioned by this test (no
``/v1/setup/seed``, no wiki content read), so the journey runs on a bare bring-up.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_terminal,
)

pytestmark = pytest.mark.asyncio

_REFUSED_MARK = "resolves to a private address"


def _scenario_requests(registry, scenario: str) -> list[dict]:
    return [req for req in registry.requests if req.get("model") == scenario]


def _last_tool_result(req: dict) -> str:
    for m in reversed(req.get("messages") or []):
        if m.get("role") == "tool":
            return str(m.get("content") or "")
    return ""


async def _turn_tool_result(registry, scenario: str, predicate, timeout_s: float) -> str:
    """Poll the mock's requests (a deadline, short apart) for the turn's tool result and return it."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        for req in reversed(_scenario_requests(registry, scenario)):
            result = _last_tool_result(req)
            if result and predicate(result):
                return result
        await asyncio.sleep(0.5)
    raise AssertionError(f"no {scenario!r} tool result matched within {timeout_s:g}s")


async def test_the_egress_allowlist_applies_without_a_restart(
    client, base_url: str, mock_llm, tmp_path, unique_suffix: str,
) -> None:
    registry, mock_base_url = mock_llm
    suf = unique_suffix
    target = f"{base_url}/v1/health"
    wid = await make_local_workspace(client, suffix=f"egress{suf}", root=tmp_path / "workspaces")

    rules = [
        Rule(when_tool_result=False, emit_tool="web__http_request", emit_args={"url": target}),
        Rule(emit_text="checked"),
    ]
    agents: dict[str, dict] = {}
    for phase in ("a", "b", "c"):
        agents[phase] = {
            "scenario": f"scripted:egress-{phase}-{suf}",
            **(await make_scripted_agent(
                client, registry, mock_base_url,
                suffix=f"egress{phase}{suf}", scenario=f"scripted:egress-{phase}-{suf}",
                tools=["web__http_request"], rules=rules,
            )),
        }

    async def _check(phase: str, timeout_s: float) -> str:
        agent = agents[phase]
        sid = await start_agent_session(
            client, workspace_id=wid, agent_id=agent["agent_id"],
            instructions="Check the local health endpoint.",
        )
        result = await _turn_tool_result(registry, agent["scenario"], lambda r: True, timeout_s)
        await wait_terminal(client, sid, timeout_s=30)
        return result

    # Phase 1: nothing allowed, so the loopback call is refused; the refusal names the setting.
    r1 = await _check("a", timeout_s=15.0)
    assert _REFUSED_MARK in r1, r1
    assert "Allowed internal addresses" in r1, "the refusal points at the setting"

    # Phase 2: an admin PUTs the entry; the same call succeeds within 5 s (poll, not sleep).
    r = await client.put("/v1/egress_policy", json={"allow": ["127.0.0.1"]})
    assert r.status_code == 200, r.text
    assert r.json()["allow"] == ["127.0.0.1"]
    r2 = await _check("b", timeout_s=5.0)
    # The tool result is a JSON payload whose "body" carries the server's
    # compact health JSON as a string (quotes escaped in the raw text), so
    # parse it instead of substring-matching the raw result.
    payload = json.loads(r2)
    assert payload["status"] == 200 and '"status":"ok"' in payload["body"], r2
    assert _REFUSED_MARK not in r2

    # Phase 3: a PUT that removes the entry refuses it again within 5 s.
    r = await client.put("/v1/egress_policy", json={"allow": []})
    assert r.status_code == 200, r.text
    assert r.json()["allow"] == []
    r3 = await _check("c", timeout_s=5.0)
    assert _REFUSED_MARK in r3, r3

    # Phase 4: a floor entry is a 422 that names it and stores nothing.
    r = await client.put("/v1/egress_policy", json={"allow": ["169.254.0.0/16"]})
    assert r.status_code == 422, r.text
    assert r.json()["extensions"]["error"] == "validation-error"
    assert "169.254.0.0/16" in r.json()["extensions"]["message"]
    r = await client.get("/v1/egress_policy")
    assert r.status_code == 200
    assert r.json()["allow"] == [], "the refused PUT stored nothing"
