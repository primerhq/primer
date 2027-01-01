"""A database written by primer 1.0.4, upgraded by this checkout.

scripts/upgrade/run.sh starts and stops the servers and runs one phase at a time with ``-k``:
before (1.0.4 stopped), upgraded, second (start), works (behaviour), encrypted.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import pkgutil
import sqlite3
import time
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

import primer.model
from primer.api.config import AppConfig
from primer.bootstrap.primer_defaults import primer_agent
from primer.model.common import Identifiable, stored_row_context
from primer.model.except_ import RowDecodeError
from primer.model.provider import StorageProviderType
from primer.secret.at_rest import key_of
from primer.secret.encryption_key import find_key
from primer.storage.migrations import LATEST_VERSION
from primer.storage.sealing import Sealer, open_stored_row
from primer.storage.sqlite import _table_name_for

WORK = Path(os.environ["UPGRADE_DIR"])
BASE = os.environ.get("UPGRADE_BASE_URL", "http://127.0.0.1:8000")
MODEL_TABLE = {"id", "data", "created_at", "updated_at"}


def seed() -> dict:
    return json.loads((WORK / "seed.json").read_text())


# ---- the database, read without primer's storage layer ----------------------


def sql(query: str) -> list[tuple]:
    db = AppConfig().db
    if db.provider is StorageProviderType.POSTGRES:
        import asyncpg

        async def run() -> list[tuple]:
            conn = await asyncpg.connect(
                host=db.config.hostname, port=db.config.port, user=db.config.username,
                password=db.config.password.get_secret_value(), database=db.config.database,
                server_settings={"search_path": db.config.db_schema},
            )
            try:
                return [tuple(row) for row in await conn.fetch(query)]
            finally:
                await conn.close()

        return asyncio.run(run())
    conn = sqlite3.connect(db.config.path)
    try:
        return conn.execute(query).fetchall()
    finally:
        conn.close()


def tables() -> dict[str, set[str]]:
    if AppConfig().db.provider is StorageProviderType.POSTGRES:
        found: dict[str, set[str]] = {}
        for table, column in sql(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()"
        ):
            found.setdefault(table, set()).add(column)
        return found
    return {
        name: {column[1] for column in sql(f'PRAGMA table_info("{name}")')}
        for (name,) in sql("SELECT name FROM sqlite_master WHERE type = 'table'")
    }


def model_tables() -> list[str]:
    return sorted(name for name, columns in tables().items() if MODEL_TABLE <= columns)


def rows(table: str) -> list[tuple[str, dict]]:
    if table not in tables():
        return []
    return [(row_id, json.loads(data)) for row_id, data in sql(f'SELECT id, CAST(data AS TEXT) FROM "{table}"')]


def state() -> tuple:
    (found,) = sql("SELECT schema_version, CAST(last_migration_at AS TEXT), encryption FROM system_state")
    return found


def models_by_table() -> dict[str, list[type[Identifiable]]]:
    for info in pkgutil.walk_packages(primer.model.__path__, "primer.model."):
        importlib.import_module(info.name)
    importlib.import_module("primer.bootstrap.seed")
    found: dict[str, list[type[Identifiable]]] = {}
    pending: list[type[Identifiable]] = [Identifiable]
    while pending:
        model = pending.pop()
        pending.extend(model.__subclasses__())
        if model.__module__.startswith("primer.") and not model.__module__.startswith("primer.storage.migrations"):
            found.setdefault(_table_name_for(model), []).append(model)
    return found


def _why(exc: Exception) -> str:
    """Which fields failed and how, never a stored value."""
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['type']}" for e in exc.errors()[:5])
    return type(exc).__name__


def read_every_row() -> None:
    # SQLite gets a key at its first start, Postgres only from `primer encryption on`.
    found = find_key(AppConfig())
    sealer = Sealer(key_of(found)) if found else Sealer()
    by_table, read, bad = models_by_table(), 0, []
    for table in model_tables():
        for row_id, data in rows(table):
            reasons = []
            for model in by_table.get(table, []):
                try:
                    doc = open_stored_row(sealer, model, table, row_id, {**data, "id": row_id})
                    model.model_validate(doc, context=stored_row_context())
                    read += 1
                    break
                except (ValidationError, RowDecodeError) as exc:
                    reasons.append(f"{model.__name__} ({_why(exc)})")
            else:
                bad.append(f"{table} {row_id}: " + (", ".join(reasons) or "no model reads this table"))
    assert not bad, "rows today's models cannot read:\n" + "\n".join(bad)
    assert read > 20, f"only {read} rows read: the wrong database?"


# ---- the API ----------------------------------------------------------------


class Api:
    def __init__(self) -> None:
        self.http = httpx.Client(base_url=f"{BASE}/v1", timeout=60.0)
        self.http.post("/auth/login", json=seed()["login"]).raise_for_status()

    def get(self, path: str, **kwargs) -> dict:
        response = self.http.get(path, **kwargs)
        assert response.status_code == 200, f"GET {path} answered {response.status_code}: {response.text[:400]}"
        return response.json()

    def post(self, path: str, body: dict | None = None) -> dict:
        response = self.http.post(path, json=body)
        assert response.status_code < 300, f"POST {path} answered {response.status_code}: {response.text[:400]}"
        return response.json() if response.content else {}

    def items(self, sid: str) -> list[dict]:
        return self.get(f"/sessions/{sid}/messages", params={"limit": 1000})["items"]

    def wait(self, what: str, probe, seconds: float = 90.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            found = probe()
            if found is not None:
                return found
            time.sleep(0.5)
        raise AssertionError(f"timed out waiting for {what}")

    def pending(self, sid: str, gate: str) -> dict:
        def probe():
            response = self.http.get(f"/sessions/{sid}/{gate}/pending")
            return response.json() if response.status_code == 200 else None

        return self.wait(f"session {sid} to wait on {gate}", probe)

    def finished(self, sid: str, said: str, more_than: int = 0) -> list[dict]:
        """The log of a session once it rests and has said ``said`` more than ``more_than`` times."""

        def probe():
            row = self.get(f"/sessions/{sid}")
            if row["status"] in ("failed", "cancelled"):
                raise AssertionError(f"session {sid} is {row['status']}: {row.get('ended_detail')}")
            if row.get("parked_status") is not None or row["status"] not in ("waiting", "ended"):
                return None
            items = self.items(sid)
            return items if json.dumps(items).count(said) > more_than else None

        return self.wait(f"session {sid} to say {said}", probe)


@pytest.fixture(scope="module")
def api() -> Api:
    return Api()


def snapshot() -> dict:
    version, migrated_at, _ = state()
    return {"version": version, "migrated_at": migrated_at, "counts": {t: len(rows(t)) for t in model_tables()}}


def log_is_clean(name: str, *, known: str | None = None) -> None:
    """No error in the server's log; ``known`` is a text of the one error that belongs there, which must be there once."""
    lines = (WORK / name).read_text().splitlines()
    assert lines, f"{name} is empty"
    bad = [line for line in lines if " [ERROR] " in line or '"level": "ERROR"' in line or line.startswith("Traceback")]
    if known is not None:
        assert [known in line for line in bad].count(True) == 1, f"{name} does not show the error it should"
        bad = [line for line in bad if known not in line]
    assert not bad, f"{name} has errors:\n" + "\n".join(bad[:20])


# ---- before: 1.0.4 has stopped, nothing newer has started -------------------


def test_before_records_what_the_upgrade_must_keep():
    waiting = {seed()["sessions"][name] for name in ("asking", "approval", "kept", "child")}
    parked = {row_id: data["parked_until"] for row_id, data in rows("sessions") if data.get("parked_status")}
    assert set(parked) == waiting
    (WORK / "parks.json").write_text(json.dumps(parked))
    # So that the checks after the upgrade are not passing on nothing.
    stored = "".join(json.dumps(data) for table in model_tables() for _, data in rows(table))
    assert "session_report" in stored
    assert rows("sessioncanvas") and rows("canvassettings")
    chat_key, responses_key, _, hook_secret = seed()["plain"]
    assert all(value in stored for value in (chat_key, responses_key, hook_secret))


# ---- upgraded: the first start of the new version ---------------------------


def test_upgraded_schema_is_the_latest_and_the_log_is_clean():
    assert state()[0] == LATEST_VERSION
    log_is_clean("new-1.log")


def test_upgraded_only_sqlite_is_encrypted_by_itself():
    by_itself = AppConfig().db.provider is not StorageProviderType.POSTGRES
    assert (bool(state()[2]), find_key(AppConfig()) is not None) == (by_itself, by_itself)


def test_upgraded_every_row_reads_through_todays_models():
    read_every_row()


def test_upgraded_report_subscriptions_are_gone():
    left = [row_id for table in model_tables() for row_id, data in rows(table) if "session_report" in json.dumps(data)]
    assert left == []


def test_upgraded_canvases_are_gone(api):
    assert rows("sessioncanvas") == [] and rows("canvassettings") == []
    assert api.http.get(f"/tool_approval_policies/{seed()['canvas_policy']}").status_code == 404


def test_upgraded_primer_agent(api):
    agent = api.get("/agents/primer")
    edited = seed()["edited_primer_prompt"]
    if edited:
        assert agent["system_prompt"] == edited
        return
    shipped = primer_agent(agent["model"]["profile_id"]).model_dump(mode="json")
    for field in ("description", "system_prompt", "tools", "turn_continuation_steps"):
        assert agent[field] == shipped[field], f"the Primer agent's {field} is not the shipped one"


def test_upgraded_tool_names(api):
    assert sorted(api.get("/agents/upgrade-agent")["tools"]) == sorted([
        "system__ask_user", "system__get_agent", "system__list_object_store_providers",
        "system__set_active_object_store", "object_store_providers__find",
    ])
    assert api.get("/graphs/upgrade-graph")["nodes"][1]["tool_id"] == "system__list_object_store_providers"
    assert api.get(f"/tool_approval_policies/{seed()['policy']}")["tool_name"] == "list_object_store_providers"
    assert sorted(api.get("/mcp_exposure")["allowed_tools"]) == [
        "system__get_active_object_store", "system__list_object_store_providers",
    ]


def test_upgraded_store_is_the_active_one_and_no_new_one_is_made(api):
    assert api.get("/object_store_active_config")["provider_id"] == "upgrade-store"
    assert api.get("/object_store_providers/upgrade-store")["provider"] == "filesystem"
    assert api.http.get("/object_store_providers/object-store-local").status_code == 404


def test_upgraded_provider_limits_and_flavor(api):
    chat, responses = (api.get(f"/llm_providers/upgrade-{name}") for name in ("chat", "responses"))
    assert (chat["limits"]["retry_delay_seconds"], chat["limits"]["retry_backoff_seconds"]) == (5.0, 300.0)
    assert (responses["limits"]["retry_delay_seconds"], responses["limits"]["retry_backoff_seconds"]) == (2.5, 300.0)
    assert "flavor" not in chat["config"] and "flavor" not in responses["config"]


def providers_answer(api: Api) -> None:
    for name in ("upgrade-chat", "upgrade-responses"):
        assert "upgrade-model" in json.dumps(api.get(f"/llm_providers/{name}/discovered_models"))
    # No route calls a saved embedding provider; the probe shows that its secret reference still resolves.
    url = api.get("/embedding_providers/upgrade-embed")["config"]["url"]
    probe = {"provider": "openai", "config": {"url": url, "api_key": "${secret:UPGRADE_EMBED_KEY}"}}
    assert "upgrade-model" in json.dumps(api.post("/embedding_providers/_discover_models", probe))


def test_upgraded_providers_answer(api):
    providers_answer(api)


def test_upgraded_trigger_keeps_its_parent_and_next_fire(api):
    trigger = seed()["cron_trigger"]
    (subscription,) = api.get(f"/triggers/{trigger}/subscriptions")["items"]
    assert subscription["config"]["parent_session_id"] == seed()["sessions"]["parent"]
    assert api.get(f"/triggers/{trigger}")["next_fire_at"]


def test_upgraded_waits_keep_their_end_time():
    before = json.loads((WORK / "parks.json").read_text())
    now = {row_id: data.get("parked_until") for row_id, data in rows("sessions") if row_id in before}
    assert now == before


def test_upgraded_takes_the_snapshot_for_the_second_start():
    (WORK / "snapshot.json").write_text(json.dumps(snapshot()))


# ---- second: another start of the new version changes nothing ---------------


def test_second_start_changes_nothing():
    log_is_clean("new-2.log")
    assert snapshot() == json.loads((WORK / "snapshot.json").read_text())


# ---- works: what was made on 1.0.4 still does its job -----------------------


def test_works_the_old_attachment_is_still_read(api):
    made = seed()
    sid, ws = made["sessions"]["picture"], made["workspace"]
    before = json.dumps(api.items(sid)).count("SEED-SAW-IMAGE")
    assert before
    api.post(f"/workspaces/{ws}/sessions/{sid}/steer", {"instruction": "Look again."})
    api.finished(sid, "SEED-SAW-IMAGE", more_than=before)


@pytest.mark.parametrize("name", ["asking", "child"])
def test_works_a_waiting_question_can_be_answered(api, name):
    sid = seed()["sessions"][name]
    gate = api.pending(sid, "ask_user")
    api.post(f"/sessions/{sid}/ask_user/respond", {"tool_call_id": gate["tool_call_id"], "response": "blue"})
    api.finished(sid, "SEED-FINISHED")


def approve(api: Api, name: str) -> list[dict]:
    """Approve the call a session waits on; the payloads of its tool results once the turn is over."""
    sid = seed()["sessions"][name]
    gate = api.pending(sid, "tool_approval")
    api.post(f"/sessions/{sid}/tool_approval/respond", {"tool_call_id": gate["tool_call_id"], "decision": "approved"})
    return [item["payload"] for item in api.finished(sid, "SEED-FINISHED") if item.get("kind") == "tool_result"]


def test_works_a_waiting_approval_runs_its_call(api):
    (result,) = approve(api, "kept")
    assert not result.get("error"), f"the approved call failed: {result.get('output')}"
    assert "the agent of the upgrade test" in json.dumps(result)


def test_works_an_approval_of_a_renamed_call_ends_in_an_error(api):
    # An approval is for one exact call: nothing runs it under its new name, and the turn goes on.
    (result,) = approve(api, "approval")
    assert result.get("error"), f"the call ran: {result.get('output')}"
    assert "list_artifact_storage_providers" in str(result.get("output"))


def test_works_the_policy_still_stops_the_renamed_tool(api):
    sid = api.post(f"/workspaces/{seed()['workspace']}/sessions", {
        "binding": {"kind": "agent", "agent_id": "upgrade-agent"},
        "initial_instructions": "SEED-GATE", "auto_start": True,
    })["id"]
    assert "list_object_store_providers" in api.pending(sid, "tool_approval")["tool_name"]


def test_works_a_trigger_fire_starts_a_child(api):
    fired = api.post(f"/triggers/{seed()['cron_trigger']}/fire_now")
    started = [result.get("artefact_id") for result in fired["results"]]
    assert started and all(started), fired
    assert api.get(f"/sessions/{started[0]}")["parent_session_id"] == seed()["sessions"]["parent"]
    api.finished(started[0], "SEED-DONE")


def test_works_deleting_the_parent_asks_about_its_children(api):
    made = seed()
    parent = made["sessions"]["parent"]
    api.finished(parent, "SEED-DONE")
    path = f"/workspaces/{made['workspace']}/sessions/{parent}"
    refused = api.http.delete(path)
    assert refused.status_code == 409 and "has-children" in refused.text, refused.text[:400]
    assert api.http.delete(path, params={"children": "keep"}).status_code == 204


def test_works_without_another_error_in_the_log():
    log_is_clean("new-2.log", known="list_artifact_storage_providers")


# ---- encrypted: after `primer encryption on` and a restart ------------------


def test_encrypted_no_secret_is_plain_in_the_database():
    assert state()[2], "the database is not marked as encrypted"
    plain = seed()["plain"]
    found = [
        f"{table} {row[0]}"
        for table in tables() for row in sql(f'SELECT * FROM "{table}"')
        if any(value in str(column) for value in plain for column in row)
    ]
    assert found == [], "rows that still hold a plain secret"


def test_encrypted_every_row_reads_with_the_key():
    read_every_row()


def test_encrypted_providers_still_answer(api):
    providers_answer(api)


def test_encrypted_the_log_is_clean():
    log_is_clean("new-3.log")
