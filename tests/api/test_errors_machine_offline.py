"""MachineOfflineError needs its own error-map entry, or it answers 409 like its WorkspaceRefusedError parent
instead of the 503 the spec requires (spec 2026-12-22-remote-workspace-provider-design, 5.9).
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from primer.api.errors import PROBLEM_JSON_MEDIA_TYPE, register_error_handlers
from primer.model.workspace_refusal import MachineOfflineError, WorkspaceRefusedError


def _make_app() -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)
    return app


def _mount_raiser(app: FastAPI, path: str, exc: Exception) -> None:
    @app.get(path)
    def _raise() -> None:
        raise exc


def test_machine_offline_error_answers_503():
    app = _make_app()
    _mount_raiser(app, "/raise", MachineOfflineError("office-pc", last_seen_at=None))
    response = TestClient(app, raise_server_exceptions=False).get("/raise")
    assert response.status_code == 503
    assert response.headers["content-type"] == PROBLEM_JSON_MEDIA_TYPE
    body = response.json()
    assert body["type"] == "/errors/machine-offline"
    assert body["status"] == 503
    assert "office-pc" in body["detail"]


def test_a_plain_workspace_refused_error_still_answers_409():
    app = _make_app()
    _mount_raiser(app, "/raise", WorkspaceRefusedError("no local workspaces here"))
    response = TestClient(app, raise_server_exceptions=False).get("/raise")
    assert response.status_code == 409
    assert response.json()["type"] == "/errors/workspace-refused"


def test_for_workspace_stays_a_machine_offline_error():
    """WorkspaceRefusedError.for_workspace hardcodes its own class; MachineOfflineError must override it, or a
    caller's ``refusal.for_workspace(ws_id)`` silently downgrades a 503 to a 409."""
    last_seen = datetime(2026, 1, 1, tzinfo=timezone.utc)
    refusal = MachineOfflineError("office-pc", last_seen_at=last_seen, provider_id="workspace-provider-1")

    scoped = refusal.for_workspace("ws-1")

    assert isinstance(scoped, MachineOfflineError)
    assert scoped.workspace_id == "ws-1"
    assert scoped.machine_name == "office-pc"
    assert scoped.last_seen_at == last_seen
    assert scoped.provider_id == "workspace-provider-1"

    app = _make_app()
    _mount_raiser(app, "/raise", scoped)
    response = TestClient(app, raise_server_exceptions=False).get("/raise")
    assert response.status_code == 503
    assert response.json()["type"] == "/errors/machine-offline"


def test_problem_extensions_name_the_machine_and_when_it_was_last_seen():
    last_seen = datetime(2026, 1, 1, tzinfo=timezone.utc)
    seen = MachineOfflineError("office-pc", last_seen_at=last_seen)
    never = MachineOfflineError("office-pc", last_seen_at=None)

    assert seen.problem_extensions["machine_name"] == "office-pc"
    assert seen.problem_extensions["last_seen_at"] == last_seen.isoformat()
    assert never.problem_extensions["last_seen_at"] is None


def test_a_reason_is_in_the_message_the_envelope_and_the_scoped_copy():
    """A machine that answers but cannot do it now is not "offline": the reason is said, and the console reads it."""
    refusal = MachineOfflineError("office-pc", last_seen_at=None, reason="Docker is not running on this machine")
    assert refusal.message == "machine 'office-pc' cannot be used now: Docker is not running on this machine"

    scoped = refusal.for_workspace("ws-1")
    assert scoped.reason == refusal.reason and "cannot be used now" in scoped.message
    assert scoped.problem_extensions["reason"] == "Docker is not running on this machine"
    assert "reason" not in MachineOfflineError("office-pc", last_seen_at=None).problem_extensions
