"""What the health route, the workers list, a drain and the log file say about a running server."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime

import httpx
import pytest

_WORKER_FIELDS = ("id", "host", "pid", "started_at", "last_heartbeat", "status")
# The bring-up script writes this log; the path is relative to the repository root.
_LOG_FILE = "tests/.e2e/logs/primer.log"


async def _health(client: httpx.AsyncClient) -> dict:
    resp = await client.get("/v1/health")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _workers(client: httpx.AsyncClient) -> dict[str, dict]:
    resp = await client.get("/v1/workers")
    assert resp.status_code == 200, resp.text
    rows = {row["id"]: row for row in resp.json()["items"]}
    assert rows and len(rows) == len(resp.json()["items"])
    return rows


def _beat(worker: dict) -> datetime:
    return datetime.fromisoformat(worker["last_heartbeat"].replace("Z", "+00:00"))


def _counters(metrics: dict, prefix: str = "") -> dict[str, int]:
    """The ``_total`` values by path; the others (slots in use, sessions by status) are gauges and may go down."""
    found: dict[str, int] = {}
    for key, value in metrics.items():
        if isinstance(value, dict):
            found.update(_counters(value, f"{prefix}{key}."))
        elif isinstance(value, int) and "_total" in f"{prefix}{key}":
            found[f"{prefix}{key}"] = value
    return found


def _has_number(metrics: dict) -> bool:
    return any(
        _has_number(v) if isinstance(v, dict) else isinstance(v, (int, float)) and not isinstance(v, bool)
        for v in metrics.values()
    )


@pytest.mark.asyncio
async def test_health_reports_the_scheduler_and_the_worker_pool(client: httpx.AsyncClient) -> None:
    body = await _health(client)
    assert body["status"] == "ok" and isinstance(body["version"], str) and body["version"], body
    scheduler, pool = body["scheduler"], body["worker_pool"]
    assert scheduler["alive"] is True, scheduler
    assert isinstance(scheduler["metrics"], dict) and isinstance(pool["metrics"], dict), body
    assert _has_number(scheduler["metrics"]) or _has_number(pool["metrics"]), body
    # in_flight is a live gauge: other tests may hold a slot, so only its range is fixed.
    assert isinstance(pool["capacity"], int) and pool["capacity"] > 0, pool
    assert isinstance(pool["in_flight"], int) and 0 <= pool["in_flight"] <= pool["capacity"], pool


@pytest.mark.asyncio
async def test_health_keeps_its_shape_and_counters_over_100_reads(client: httpx.AsyncClient) -> None:
    seen: dict[str, int] = {}
    for _ in range(100):
        body = await _health(client)
        assert {"status", "version", "scheduler", "worker_pool"} <= set(body) and body["status"] == "ok", body
        for part in ("scheduler", "worker_pool"):
            for key, value in _counters(body[part]["metrics"], f"{part}.").items():
                assert value >= seen.get(key, value), (key, seen[key], value)
                seen[key] = value
    assert seen


@pytest.mark.asyncio
async def test_every_worker_row_carries_its_fields(client: httpx.AsyncClient) -> None:
    for row in (await _workers(client)).values():
        assert set(_WORKER_FIELDS) <= set(row), row
        assert row["status"] in ("active", "draining", "dead"), row
        assert isinstance(row["capacity"], int) and row["capacity"] >= 1, row


@pytest.mark.asyncio
async def test_the_workers_list_stays_the_same_over_50_reads(client: httpx.AsyncClient) -> None:
    first = await _workers(client)
    beats = {worker_id: _beat(row) for worker_id, row in first.items()}
    for _ in range(50):
        rows = await _workers(client)
        assert set(rows) == set(first), rows
        for worker_id, row in rows.items():
            assert _beat(row) >= beats[worker_id], row
            beats[worker_id] = _beat(row)


@pytest.mark.asyncio
async def test_an_idle_worker_keeps_beating(client: httpx.AsyncClient) -> None:
    """The bring-up sets a 5 s heartbeat, so it must move within 12 s and never go back."""
    worker_id = next(iter(await _workers(client)))
    beats = [_beat((await _workers(client))[worker_id])]
    for _ in range(5):
        await asyncio.sleep(2.0)
        beats.append(_beat((await _workers(client))[worker_id]))
    assert beats == sorted(beats), beats
    assert beats[-1] > beats[0], beats


@pytest.mark.asyncio
async def test_drains_at_once_and_again_change_only_the_status(client: httpx.AsyncClient) -> None:
    before = await _workers(client)
    worker = next((w for w in before.values() if w["status"] == "active"), next(iter(before.values())))
    assert worker["status"] in ("active", "draining"), worker
    capacity = (await _health(client))["worker_pool"]["capacity"]

    drain = f"/v1/workers/{worker['id']}/drain"
    at_once = await asyncio.gather(client.post(drain), client.post(drain))
    assert [r.status_code for r in at_once] == [204, 204], [r.text for r in at_once]
    for _ in range(2):
        after = (await _workers(client))[worker["id"]]
        assert after["status"] == "draining", after
        assert set(after) == set(worker), after
        for field in ("host", "pid", "started_at", "capacity"):
            assert after[field] == worker[field], (field, after)
        again = await client.post(drain)
        assert again.status_code == 204, again.text
    assert (await _health(client))["worker_pool"]["capacity"] == capacity


@pytest.mark.asyncio
async def test_the_log_file_is_json_lines(client: httpx.AsyncClient) -> None:
    path = os.path.join(os.getcwd(), _LOG_FILE)
    if not os.path.exists(path):
        pytest.skip(f"log file not found at {path}")
    size = os.path.getsize(path)
    for _ in range(50):
        await client.get("/v1/health")
    # The handler rotates at 10 MB.
    assert size <= os.path.getsize(path) < 10 * 1024 * 1024

    with open(path, encoding="utf-8") as handle:
        lines = [line.strip() for line in handle if line.strip()]
    last = json.loads(lines[-1])
    for key in ("timestamp", "level", "logger", "message"):
        assert isinstance(last[key], str), last
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        # extra= fields sit at the top level, never nested.
        assert "extra" not in record, record
