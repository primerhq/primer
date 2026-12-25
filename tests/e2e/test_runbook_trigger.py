"""The wire-a-trigger runbook on a private server: approvals, access, delivery and webhook token visibility."""

from __future__ import annotations

import json

import pytest

from primer.bootstrap.seed import default_policy_id
from primer.model.workspace_session import SessionInfo
from primer.trigger.owner import WEBHOOK_TOKEN_MASK
from primer.trigger.payload import render_payload
from tests._support.mock_llm import Rule
from tests._support.runbook_instance import gate_policy, page_body, read_run, running_instance

PAGE = "runbooks/wire-a-trigger"
ALLOWED = {
    *["trigger__" + name for name in (
        "create", "update", "delete", "get", "list", "fire_now", "create_subscription", "get_subscription",
        "list_subscriptions", "update_subscription", "delete_subscription",
    )],
    "system__wiki_read", "system__describe_tool", "system__get_agent", "workspaces__create_workspace",
    "workspaces__get_workspace", "workspaces__list_workspace_sessions", "workspaces__get_workspace_session",
}


class ReplyRule(Rule):
    """The responder agent answers from the payload it was really given."""

    def matches(self, request: dict) -> bool:
        text = next((m.get("content") for m in reversed(request.get("messages", [])) if m.get("role") == "user"), None)
        if not isinstance(text, str) or not text.startswith("TRIGGER:"):
            return False
        self.emit_text = "RESULT:" + json.dumps({"received": text, "answer": "PROVED:" + text})
        return True


@pytest.mark.asyncio
async def test_user_wires_a_trigger_and_gets_the_workers_answer(mock_llm, unique_suffix, tmp_path, unused_tcp_port):
    registry, _ = mock_llm
    workspace = f"runbook-work-{unique_suffix}"
    reply_model = f"runbook-responder-{unique_suffix}"
    registry.register(reply_model, [ReplyRule()])
    delayed = {"kind": "delayed", "fire_at": "2099-01-01T09:00:00Z"}

    def new_trigger(label: str, config: dict) -> dict:
        return {"slug": f"runbook-{label.replace('_', '-')}-{unique_suffix}", "name": label, "config": config}

    async with running_instance(tmp_path, unused_tcp_port, "trigger", (PAGE,), mock_llm) as server:
        await server.add_driver("runbook-trigger", f"runbook-trigger-{unique_suffix}")
        await server.add_agent("runbook-responder", reply_model, [], "Answer the message.")
        await server.seed()
        await server.gate("trigger", "create", "update", "delete")
        owner, reader, stranger = [await server.add_user(f"runbook-{role}") for role in ("owner", "reader", "stranger")]
        default_before = await server.default_access(owner)
        await server.allow(ALLOWED)
        call, as_reader, as_stranger, as_admin = [
            await server.mcp(c) for c in (owner.client, reader.client, stranger.client, server.admin)
        ]

        served = await call("system__wiki_read", {"path": PAGE})
        assert served["path"] == PAGE and page_body(PAGE) in served["body"]
        target = await call("workspaces__create_workspace", {"id": workspace, "template_id": "runbook-template"})
        assert target["access"]["owners"] == [owner.user_id]
        assert (await call("workspaces__get_workspace", {"id": workspace}))["id"] == workspace
        assert (await call("system__get_agent", {"id": "runbook-responder"}))["id"] == "runbook-responder"
        policies = {name: await gate_policy(call, "trigger", name) for name in ("create", "update", "delete")}
        assert policies == {name: default_policy_id("trigger", name) for name in policies}
        await call("trigger__create", new_trigger("create", delayed), error="tool_unavailable")

        async def triggers():  # as the administrator, who sees every owner's rows
            return await as_admin("trigger__list", {})

        async def stage(label, operation, person, arguments, **outcome):
            return await server.stage(
                person, label, f"trigger__{operation}", arguments,
                policy_id=policies[operation], state=triggers, **outcome,
            )

        async def grant(plural, identifier, level):
            view = (await owner.client.get(f"/v1/{plural}/{identifier}/access")).json()
            response = await owner.client.put(f"/v1/{plural}/{identifier}/access", json={
                "owners": [owner.user_id], "grants": {reader.user_id: level}, "public": False, "rev": view["rev"],
            })
            assert response.status_code == 200, response.text

        def check_created(row: dict, config_kind: str) -> None:
            assert row["config"]["kind"] == config_kind
            creator = row["owner"]
            assert (creator["type"], creator["role"], creator["user_id"]) == ("user", "user", owner.user_id)
            assert row["access"]["owners"] == [owner.user_id]

        def session_info(value: dict) -> SessionInfo:
            info = SessionInfo.model_validate(value)
            assert info.workspace_id == workspace and info.agent_id == "runbook-responder"
            return info

        async def sessions() -> list[str]:
            page = await call("workspaces__list_workspace_sessions", {"workspace_id": workspace, "limit": 200})
            return [session_info(item).session_id for item in page["items"]]

        rejected = await stage("reject_create", "create", owner, new_trigger("reject_create", delayed),
                               decision="rejected", refused=True)
        assert rejected["rejected"] is True and rejected["tool_name"] == "create"
        created = await stage("create", "create", owner, new_trigger("create", delayed))
        check_created(created, "delayed")
        trigger = created["id"]
        assert created["enabled"] is True and created["config"] == delayed
        assert any(row["id"] == trigger and row["config"] == delayed for row in await triggers())
        assert (await call("trigger__get", {"id": trigger}))["owner"]["user_id"] == owner.user_id

        # The reader may reach the whole workspace; only READ on the trigger is what refuses the writes.
        await grant("triggers", trigger, "read")
        await grant("workspaces", workspace, "full")
        disable = {"id": trigger, "enabled": False}
        denied = await stage("denied_update", "update", reader, disable, refused=True)
        assert denied["type"] == "forbidden"
        assert "trigger_not_found" in await as_stranger("trigger__get", {"id": trigger}, error="tool_failed")

        new_subscription = {
            "trigger_id": trigger, "payload_template": "not enabled", "parallelism": "queue", "enabled": False,
            "config": {"kind": "agent_fresh_session", "workspace_id": workspace, "agent_id": "runbook-responder"},
        }
        subscription = await call("trigger__create_subscription", new_subscription)
        assert subscription["enabled"] is False
        assert (subscription["owner"]["type"], subscription["owner"]["role"], subscription["owner"]["user_id"]) == (
            "user", "user", owner.user_id,
        )
        key = {"trigger_id": trigger, "subscription_id": subscription["id"]}
        assert (await call("trigger__get_subscription", key))["id"] == subscription["id"]
        listed = await call("trigger__list_subscriptions", {"trigger_id": trigger})
        assert [s["id"] for s in listed] == [subscription["id"]]
        assert await sessions() == []
        nothing = await call("trigger__fire_now", {"id": trigger})
        assert nothing["skipped"] is False and nothing["fire_id"] and nothing["results"] == []
        assert await sessions() == []

        template = f"TRIGGER:{unique_suffix} {{{{ fire_id }}}} {{{{ trigger_id }}}}"
        update = {**key, "enabled": True, "payload_template": template, "parallelism": "queue"}
        enabled = await call("trigger__update_subscription", update)
        assert enabled["enabled"] is True and enabled["payload_template"] == template
        trigger_row = (await owner.client.get(f"/v1/triggers/{trigger}")).json()
        subscription_row = await call("trigger__get_subscription", key)
        assert subscription_row["trigger_id"] == trigger and subscription_row["parallelism"] == "queue"
        assert subscription_row["config"]["workspace_id"] == workspace
        for scoped, arguments in (
            ("trigger__create_subscription", new_subscription), ("trigger__update_subscription", update),
            ("trigger__delete_subscription", key), ("trigger__fire_now", {"id": trigger}),
        ):
            assert "forbidden" in await as_reader(scoped, arguments, error="tool_failed")
        assert (await owner.client.get(f"/v1/triggers/{trigger}")).json() == trigger_row
        assert await call("trigger__get_subscription", key) == subscription_row
        assert await sessions() == []

        fired = await call("trigger__fire_now", {"id": trigger})
        assert fired["skipped"] is False and fired["fire_id"] and len(fired["results"]) == 1
        delivery = fired["results"][0]
        assert delivery["ok"] is True and delivery["skipped"] is False and delivery["error_code"] is None
        assert delivery["subscription_id"] == subscription["id"] and delivery["artefact_id"]
        session_id = delivery["artefact_id"]
        expected = f"TRIGGER:{unique_suffix} {fired['fire_id']} {trigger}"
        assert render_payload(template, {"fire_id": fired["fire_id"], "trigger_id": trigger}) == expected
        row = await server.completed(owner, session_id)
        assert row["initial_instructions"] == expected and row["workspace_id"] == workspace
        assert row["binding"]["agent_id"] == "runbook-responder"
        assert row["metadata"]["trigger_id"] == trigger and row["metadata"]["subscription_id"] == subscription["id"]
        assert row["metadata"]["fire_id"] == fired["fire_id"]
        reply = read_run(await server.messages(owner.client, session_id)).reply()
        assert reply == {"received": expected, "answer": "PROVED:" + expected}
        assert await sessions() == [session_id]
        native = await call("workspaces__get_workspace_session", {"workspace_id": workspace, "session_id": session_id})
        info = session_info(native["info"])
        assert info.session_id == session_id and info.ended_reason == "completed"
        assert native["status"] == info.status.value == "ended"
        outcome = await call("trigger__get_subscription", key)
        assert outcome["last_fired_at"] and outcome["last_fire_error"] is None

        disabled = await stage("disable", "update", owner, disable)
        assert disabled["id"] == trigger and disabled["enabled"] is False and disabled["next_fire_at"] is None
        assert await call("trigger__fire_now", {"id": trigger}) == {"skipped": True, "fire_id": None, "results": []}
        assert await sessions() == [session_id]
        assert await call("trigger__delete_subscription", key) == {"ok": True}
        assert await call("trigger__list_subscriptions", {"trigger_id": trigger}) == []
        assert "subscription_not_found" in await call("trigger__get_subscription", key, error="tool_failed")

        webhook = await stage("webhook", "create", owner, new_trigger("webhook", {"kind": "webhook"}))
        check_created(webhook, "webhook")
        await grant("triggers", webhook["id"], "read")
        key = {"id": webhook["id"]}
        by_owner, by_admin, by_reader = [await c("trigger__get", key) for c in (call, as_admin, as_reader)]
        assert len(by_owner["config"]["token"]) == 32
        assert by_owner["config"]["token"] == by_admin["config"]["token"] == webhook["config"]["token"]
        assert by_reader["config"]["token"] == WEBHOOK_TOKEN_MASK and set(by_reader["owner"]) == {"display", "role"}
        readers_list = await as_reader("trigger__list", {"kind": "webhook"})
        assert [t["config"]["token"] for t in readers_list if t["id"] == webhook["id"]] == [WEBHOOK_TOKEN_MASK]

        assert await stage("delete", "delete", owner, {"id": trigger}) == {"ok": True}
        assert await stage("delete_webhook", "delete", owner, {"id": webhook["id"]}) == {"ok": True}
        assert not {trigger, webhook["id"]} & {row["id"] for row in await triggers()}
        assert (await owner.client.delete(f"/v1/workspaces/{workspace}")).status_code == 204
        assert (await owner.client.get(f"/v1/workspaces/{workspace}")).status_code == 404
        assert await server.default_access(owner) == default_before
