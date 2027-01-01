"""Fill a running primer 1.0.4 over its REST API and write what was made to a JSON file.

The bodies are 1.0.4's, not this checkout's. Every step that 1.0.4 refuses stops the run.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import httpx
from mock_models import CHAT_KEY, EMBED_KEY, MODEL, RESPONSES_KEY

HOOK_SECRET = "upgrade-plain-hook-secret-7a4d"
PICTURE = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhWpqAwAAAABJRU5ErkJggg=="
)
AGENT_TOOLS = [
    "system__ask_user",
    "system__get_agent",
    "system__list_artifact_storage_providers",
    "system__set_active_artifact_store",
    "artifact_storage_providers__find",
    "canvas__canvas_apply",
    "system__get_canvas_settings",
]


class Server:
    def __init__(self, base: str) -> None:
        self.http = httpx.Client(base_url=f"{base}/v1", timeout=60.0)

    def call(self, method: str, path: str, **kwargs) -> dict:
        response = self.http.request(method, path, **kwargs)
        if response.status_code >= 300:
            raise SystemExit(f"{method} {path} answered {response.status_code}: {response.text[:600]}")
        return response.json() if response.content else {}

    def wait(self, what: str, probe, seconds: float = 90.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            found = probe()
            if found:
                return found
            time.sleep(0.5)
        raise SystemExit(f"timed out waiting for {what}")

    def rest(self, sid: str) -> dict:
        """The session's row once its turn is over."""

        def probe():
            row = self.call("GET", f"/sessions/{sid}")
            return row if row.get("parked_status") is None and row["status"] in ("waiting", "ended") else None

        return self.wait(f"session {sid} to finish its turn", probe)

    def pending(self, sid: str, gate: str) -> dict:
        def probe():
            response = self.http.get(f"/sessions/{sid}/{gate}/pending")
            return response.json() if response.status_code == 200 else None

        return self.wait(f"session {sid} to wait on {gate}", probe)

    def said(self, sid: str, text: str) -> None:
        items = self.call("GET", f"/sessions/{sid}/messages", params={"limit": 1000})["items"]
        assert text in json.dumps(items), f"session {sid} never said {text}"


def providers(server: Server, mock: str) -> None:
    url = f"{mock}/v1"
    server.call("POST", "/llm_providers", json={
        "id": "upgrade-chat", "provider": "openchat",
        "config": {"url": url, "api_key": CHAT_KEY, "flavor": "lmstudio"},
        "limits": {"max_concurrency": 2},
    })
    server.call("POST", "/llm_providers", json={
        "id": "upgrade-responses", "provider": "openresponses",
        "config": {"url": url, "api_key": RESPONSES_KEY, "flavor": "vllm"},
        "limits": {"max_concurrency": 1, "retry_backoff_seconds": 2.5, "retry_backoff_max_seconds": 40.0},
    })
    server.call("POST", "/secrets", json={
        "name": "UPGRADE_EMBED_KEY", "description": "embedding key of the upgrade test", "value": EMBED_KEY,
    })
    server.call("POST", "/embedding_providers", json={
        "id": "upgrade-embed", "provider": "openai", "models": [{"name": "upgrade-embed-model"}],
        "config": {"url": url, "api_key": "${secret:UPGRADE_EMBED_KEY}", "flavor": "lmstudio"},
        "limits": {"max_concurrency": 1},
    })
    server.call("POST", "/model_profiles", json={
        "id": "upgrade-profile", "description": "the scripted model", "kind": "single",
        "provider_id": "upgrade-chat", "model_name": MODEL, "context_length": 32000,
    })


def definitions(server: Server, store_root: Path, edit_primer: bool) -> dict:
    """The store, the agent, the graph, the policies, the allowlist and the canvas settings."""
    server.call("POST", "/setup/seed")
    primer = server.call("GET", "/agents/primer")
    if edit_primer:
        primer = server.call("PUT", "/agents/primer", json={
            **primer, "system_prompt": [*primer["system_prompt"], "An operator wrote this line."],
        })
    server.call("POST", "/artifact_storage_providers", json={
        "id": "upgrade-store", "provider": "filesystem", "config": {"root": str(store_root)},
    })
    server.call("PUT", "/artifact_storage_active_config", json={"provider_id": "upgrade-store"})
    server.call("PUT", "/canvas_settings", json={"max_events": 55, "media_policy": "none"})
    server.call("POST", "/agents", json={
        "id": "upgrade-agent", "description": "the agent of the upgrade test",
        "model": {"profile_id": "upgrade-profile"}, "tools": AGENT_TOOLS,
        "system_prompt": ["You answer the upgrade test."],
    })
    server.call("POST", "/graphs", json={
        "id": "upgrade-graph", "description": "lists the stores",
        "nodes": [
            {"kind": "begin", "id": "begin"},
            {"kind": "tool_call", "id": "list", "tool_id": "system__list_artifact_storage_providers"},
            {"kind": "end", "id": "end"},
        ],
        "edges": [
            {"kind": "static", "from_node": "begin", "to_node": "list"},
            {"kind": "static", "from_node": "list", "to_node": "end"},
        ],
    })
    policy = server.call("POST", "/tool_approval_policies", json={
        "toolset_id": "system", "tool_name": "list_artifact_storage_providers", "approval": {"type": "required"},
    })
    server.call("POST", "/tool_approval_policies", json={
        "toolset_id": "system", "tool_name": "get_agent", "approval": {"type": "required"},
    })
    canvas_policy = server.call("POST", "/tool_approval_policies", json={
        "toolset_id": "canvas", "tool_name": "canvas_apply", "approval": {"type": "required"},
    })
    server.call("PUT", "/mcp_exposure", json={
        "enabled": True, "mode": "allowlist",
        "allowed_tools": [
            "system__list_artifact_storage_providers",
            "system__get_active_artifact_store",
            "system__get_canvas_settings",
        ],
    })
    return {
        "policy": policy["id"], "canvas_policy": canvas_policy["id"],
        "edited_primer_prompt": primer["system_prompt"] if edit_primer else None,
    }


def sessions(server: Server) -> dict:
    ws = server.call("POST", "/workspaces", json={"template_id": "local-default", "name": "upgrade"})["id"]
    base = f"/workspaces/{ws}/sessions"

    def start(name: str, instruction: str | None = None, **body) -> str:
        if instruction is not None:
            body = {**body, "initial_instructions": instruction, "auto_start": True}
        return server.call("POST", base, json={
            "binding": {"kind": "agent", "agent_id": "upgrade-agent"}, "name": name, **body,
        })["id"]

    finished = start("finished", "SEED-DONE", autonomous=True)
    server.wait("the finished session to end", lambda: server.call("GET", f"/sessions/{finished}")["status"] == "ended")

    server.call("PUT", f"/workspaces/{ws}/files", params={"path": "dot.png"},
                json={"content": PICTURE, "encoding": "base64"})
    picture = start("picture")
    server.call("POST", f"{base}/{picture}/steer", json={"instruction": "Look.", "attachments": [{"path": "dot.png"}]})
    server.rest(picture)
    server.said(picture, "SEED-SAW-IMAGE")

    asking = start("asking", "SEED-ASK")
    server.pending(asking, "ask_user")
    approval = start("approval", "SEED-APPROVAL")
    server.pending(approval, "tool_approval")
    kept = start("kept", "SEED-KEPT")
    server.pending(kept, "tool_approval")

    parent = start("parent", "SEED-DONE")
    server.rest(parent)
    child = start("child", "SEED-ASK", parent_session_id=parent, report_back=True)
    server.pending(child, "ask_user")

    canvas = start("canvas")
    server.call("POST", f"{base}/{canvas}/canvas/ops", json={"source": 'note = Text("hi")\nroot += [note]'})

    return {
        "workspace": ws,
        "sessions": {
            "finished": finished, "picture": picture, "asking": asking, "approval": approval, "kept": kept,
            "parent": parent, "child": child, "canvas": canvas,
        },
    }


def triggers(server: Server, workspace: str, parent: str) -> dict:
    cron = server.call("POST", "/triggers", json={
        "slug": "upgrade-cron", "name": "yearly", "config": {"kind": "scheduled", "cron": "0 3 15 6 *"},
    })
    server.call("POST", f"/triggers/{cron['id']}/subscriptions", json={
        "config": {
            "kind": "agent_fresh_session", "workspace_id": workspace, "agent_id": "upgrade-agent",
            "report_to_session_id": parent,
        },
        "payload_template": "SEED-DONE from the trigger",
    })
    hook = server.call("POST", "/triggers", json={
        "slug": "upgrade-hook", "name": "signed hook", "config": {"kind": "webhook", "hmac_secret": HOOK_SECRET},
    })
    return {"cron_trigger": cron["id"], "hook_trigger": hook["id"]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    parser.add_argument("--mock", default="http://127.0.0.1:8899")
    parser.add_argument("--dir", type=Path, required=True, help="where the store and seed.json go")
    parser.add_argument("--edit-primer", action="store_true", help="change the Primer agent's prompt first")
    args = parser.parse_args()

    server = Server(args.base)
    login = {"username": "upgrade-admin", "password": "upgrade-password-1"}
    server.call("POST", "/auth/register", json=login)
    server.call("POST", "/auth/login", json=login)
    providers(server, args.mock)
    made = definitions(server, args.dir / "store", args.edit_primer)
    made.update(sessions(server))
    made.update(triggers(server, made["workspace"], made["sessions"]["parent"]))
    made["login"] = login
    made["plain"] = [CHAT_KEY, RESPONSES_KEY, EMBED_KEY, HOOK_SECRET]
    (args.dir / "seed.json").write_text(json.dumps(made, indent=2))
    print(json.dumps(made["sessions"]))


if __name__ == "__main__":
    main()
