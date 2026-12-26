"""The policy desk recipe: a cross-encoder reranks a clause search, and the agent cites the top clause.

A verbose escalation decoy and two paraphrases share the question's words, so plain vector search ranks a decoy first
while the rerank collection lifts the terse 72-hour clause. It needs the real embedder, cross-encoder and pgvector.
Assert on rank order and the cited ``meta.path``, never on scores or wording.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)
from tests._support.smk import smk
from tests._support.testconfig import load_config, requires
from tests.e2e.conftest import pgvector_ssp_config as _pgvector_dsn_cfg
from tests._support.e2e_bodies import embedder_cfg as _embedder_cfg

pytestmark = [
    pytest.mark.asyncio,
    requires("cross_encoder", "embedder", "pgvector"),
]


def _cross_encoder_cfg() -> dict:
    return load_config()["cross_encoder"]


_PGVECTOR_DSN = _pgvector_dsn_cfg()

# The answer is the terse 72-hour clause. The escalation decoy and its two paraphrases share the question's words but
# say who escalates, not by when, which keeps plain vector search on a decoy.

_BREACH_PATH = "breach-notification.md"
_DECOY_PATHS = [
    "escalation-path.md",
    "escalation-roster.md",
    "escalation-runbook.md",
]
_ACCESS_PATH = "access-control.md"
_RETENTION_PATH = "retention-window.md"

_BREACH_DOC = (
    "A personal data breach must be notified to the regulator within 72 "
    "hours of discovery."
)

_DECOY_BODIES = [
    (
        "When a personal data breach occurs, the team must notify the Data "
        "Protection Officer, who decides whether to notify the regulator. The "
        "notification escalation path and regulator notification roster set out "
        "who is responsible for each breach notification and how the notify-the-"
        "regulator decision and deadline are escalated."
    ),
    (
        "The breach escalation roster names who must notify the regulator. On "
        "any personal data breach, staff notify the Data Protection Officer, who "
        "escalates the regulator notification decision and the notification "
        "deadline along the escalation path."
    ),
    (
        "Escalation runbook for a personal data breach: notify the Data "
        "Protection Officer first; the officer drives the notify-the-regulator "
        "decision, the breach notification, and the escalation of the "
        "notification deadline to the regulator."
    ),
]

_ACCESS_DOC = (
    "Access to production systems requires multi-factor authentication and is "
    "reviewed quarterly by the security team."
)
_RETENTION_DOC = (
    "Breach notification records and regulator correspondence are retained for "
    "six years after a breach was notified to the regulator."
)

_POLICY_QUERY = "What is the deadline to notify the regulator of a personal data breach?"


def _corpus() -> dict[str, str]:
    docs = {
        _BREACH_PATH: _BREACH_DOC,
        _ACCESS_PATH: _ACCESS_DOC,
        _RETENTION_PATH: _RETENTION_DOC,
    }
    for path, body in zip(_DECOY_PATHS, _DECOY_BODIES, strict=True):
        docs[path] = body
    return docs


async def _make_embedder(client: httpx.AsyncClient, suffix: str) -> str:
    cfg = _embedder_cfg()
    eid = f"emb-pol-{suffix}"
    r = await client.post(
        "/v1/embedding_providers",
        json={
            "id": eid,
            "provider": "openai",
            "models": [{"name": cfg["model"]}],
            "config": {
                "url": cfg["base_url"],
                "api_key": cfg["api_key"],
                "flavor": "lmstudio",
            },
            "limits": {"max_concurrency": 2},
        },
    )
    assert r.status_code in (200, 201, 409), r.text
    return eid


async def _make_ssp(client: httpx.AsyncClient, suffix: str) -> str:
    sid = f"ssp-pol-{suffix}"
    r = await client.post(
        "/v1/ssp",
        json={"id": sid, "provider": "pgvector", "config": _PGVECTOR_DSN},
    )
    assert r.status_code in (200, 201, 409), r.text
    return sid


async def _make_cross_encoder(
    client: httpx.AsyncClient, suffix: str,
) -> tuple[str, str]:
    cfg = _cross_encoder_cfg()
    cid = f"ce-pol-{suffix}"
    model = cfg["model"]
    r = await client.post(
        "/v1/cross_encoder_providers",
        json={
            "id": cid,
            "provider": "huggingface",
            "models": [{"name": model}],
            "config": {"token": None},
            "limits": {"max_concurrency": 1},
        },
    )
    assert r.status_code in (200, 201, 409), r.text
    return cid, model


async def _seed(client: httpx.AsyncClient, collection_id: str) -> None:
    for path, content in _corpus().items():
        r = await client.put(
            f"/v1/collections/{collection_id}/documents",
            params={"path": path},
            json={"content": content},
        )
        assert r.status_code in (200, 201), r.text


async def _search_with_retry(
    client: httpx.AsyncClient, cid: str, query: str, *,
    top_k: int, attempts: int = 15, delay_s: float = 1.0,
) -> list[dict]:
    """Retry the search until hits land: the embedding is a real remote call."""
    last: list[dict] = []
    for _ in range(attempts):
        r = await client.post(
            f"/v1/collections/{cid}/search",
            json={"query": query, "top_k": top_k},
        )
        assert r.status_code == 200, r.text
        last = r.json().get("hits", [])
        if len(last) >= min(top_k, 4):
            return last
        await asyncio.sleep(delay_s)
    return last


def _src(hit: dict) -> str:
    return str(hit.get("meta", {}).get("path", ""))


async def _make_collection(
    client: httpx.AsyncClient, *, coll_id: str, desc: str, eid: str,
    model: str, ssp: str, search: dict | None,
) -> None:
    """Create a collection with search on; ``search`` merges rank-time extras such as the cross-encoder.

    Search is a second call: create drops the vector fields and would leave the collection grep-only.
    """
    r = await client.post(
        "/v1/collections", json={"id": coll_id, "description": desc},
    )
    assert r.status_code in (200, 201), r.text
    r = await client.put(
        f"/v1/collections/{coll_id}/search",
        json={
            "embedder": {"provider_id": eid, "model": model},
            "vector_store_provider_id": ssp,
            **(search or {}),
        },
    )
    assert r.status_code in (200, 201, 202), r.text


@smk("SMK-COOKBOOK-17")
async def test_policy_desk_rerank(
    authed_client, mock_llm, unique_suffix, tmp_path,
):
    registry, base_url = mock_llm
    sfx = unique_suffix
    cfg = _embedder_cfg()
    model = cfg["model"]

    cleanup: list[str] = []
    try:
        eid = await _make_embedder(authed_client, sfx)
        sid_ssp = await _make_ssp(authed_client, sfx)
        ce_id, ce_model = await _make_cross_encoder(authed_client, sfx)

        cross_encoder = {
            "provider_id": ce_id,
            "model": ce_model,
            "top_n": 50,
            "batch_size": 32,
        }

        # Same corpus and embedder; only the cross-encoder differs.
        ctrl_id = f"policy-ctrl-{sfx}"
        rerank_id = f"policy-rerank-{sfx}"
        await _make_collection(
            authed_client, coll_id=ctrl_id,
            desc="Control: plain vector ranking, no rerank.",
            eid=eid, model=model, ssp=sid_ssp, search=None)
        cleanup.append(f"/v1/collections/{ctrl_id}")
        await _make_collection(
            authed_client, coll_id=rerank_id,
            desc="High-precision compliance KB: cross-encoder rerank.",
            eid=eid, model=model, ssp=sid_ssp,
            search={"cross_encoder": cross_encoder})
        cleanup.append(f"/v1/collections/{rerank_id}")

        for cid in (ctrl_id, rerank_id):
            await _seed(authed_client, cid)

        # Control: plain vector ranks a decoy first.
        ctrl_hits = await _search_with_retry(
            authed_client, ctrl_id, _POLICY_QUERY, top_k=4)
        assert ctrl_hits, "control search returned no hits"
        ctrl_order = [_src(h) for h in ctrl_hits]
        ctrl_top = ctrl_order[0]
        assert ctrl_top != _BREACH_PATH, (
            "control (plain vector) unexpectedly ranked the precise breach "
            f"clause first; the corpus must make vector get it wrong: {ctrl_order}"
        )

        rr_hits = await _search_with_retry(
            authed_client, rerank_id, _POLICY_QUERY, top_k=4)
        assert rr_hits, "rerank search returned no hits"
        rr_order = [_src(h) for h in rr_hits]

        assert rr_order[0] == _BREACH_PATH, (
            "cross-encoder rerank did not promote the precise breach clause to "
            f"the top.\n  control (vector): {ctrl_order}\n  rerank (cer): "
            f"{rr_order}"
        )
        assert rr_order[0] != ctrl_top, (
            "rerank top hit equals the control top hit; the cross-encoder did "
            f"not reorder.\n  control: {ctrl_order}\n  rerank: {rr_order}"
        )

        scenario = f"scripted:policy-{sfx}"
        grounded_answer = (
            "A personal data breach must be reported to the supervisory "
            f"authority within 72 hours. (Source: {_BREACH_PATH})"
        )
        agent = await make_scripted_agent(
            authed_client, registry, base_url, suffix=f"pol{sfx}",
            scenario=scenario,
            tools=["system__search_collection"],
            system_prompt=[
                "You are a compliance policy desk. Answer the question by first "
                "calling search_collection on the policy KB, then answer grounded "
                "on the top reranked hit and cite its document path."
            ],
            rules=[
                Rule(when_tool_result=False,
                     emit_tool="system__search_collection",
                     emit_args={"collection_id": rerank_id,
                                "query": _POLICY_QUERY, "top_k": 4}),
                Rule(when_tool_result=True, emit_text=grounded_answer),
            ],
        )

        wid = await make_local_workspace(
            authed_client, suffix=f"pol{sfx}", root=tmp_path)
        run = await start_agent_session(
            authed_client, workspace_id=wid, agent_id=agent["agent_id"],
            instructions=_POLICY_QUERY,
        )
        final = await wait_completed(authed_client, run, timeout_s=120)
        assert final.get("session_state") == "parked", final

        msgs_file = tmp_path / wid / ".state" / "sessions" / run / "messages.jsonl"
        assert msgs_file.exists(), f"session messages.jsonl missing at {msgs_file}"
        transcript = msgs_file.read_text(encoding="utf-8")

        # The agent saw the live reranked result, so its citation is grounded and not scripted.
        assert "system__search_collection" in transcript, (
            "agent did not call search_collection"
        )
        assert '"role":"tool"' in transcript or '"role": "tool"' in transcript, (
            "agent never received a tool result"
        )
        assert _BREACH_PATH in transcript, (
            f"reranked search did not surface {_BREACH_PATH} to the agent"
        )

        last_assistant = ""
        for line in transcript.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("role") == "assistant":
                for part in obj.get("parts", []):
                    if part.get("type") == "text" and part.get("text"):
                        last_assistant = part["text"]
        assert _BREACH_PATH in last_assistant, (
            f"final answer did not cite {_BREACH_PATH}: {last_assistant!r}"
        )
    finally:
        for url in reversed(cleanup):
            await authed_client.delete(url)
        for url in (
            f"/v1/cross_encoder_providers/ce-pol-{sfx}",
            f"/v1/ssp/ssp-pol-{sfx}",
            f"/v1/embedding_providers/emb-pol-{sfx}",
        ):
            try:
                await authed_client.delete(url)
            except Exception:
                pass
