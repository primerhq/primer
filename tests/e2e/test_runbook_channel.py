"""The onboard-a-channel runbook on a private server with a scripted Slack wire.

Auth, MCP, approvals, worker, the Slack SDK and adapter, routing and the reply relay are real. Only the Socket Mode
handshake is replaced: the child takes raw Slack events over a fixture route.
"""

from __future__ import annotations

import json

import pytest

from primer.bootstrap.seed import default_policy_id
from primer.model.workspace_session import SessionInfo
from tests._support.mock_llm import Rule
from tests._support.mock_slack_wire import SlackWire, slack_server
from tests._support.runbook_instance import gate_policy, page_body, read_run, running_instance, until

PAGE = "runbooks/onboard-a-channel"
ALLOWED = {
    "system__wiki_read", "system__describe_tool", "system__create_channel_provider", "system__get_channel_provider",
    "system__list_channel_providers", "system__create_channel", "system__update_channel", "system__get_channel",
    "system__create_channel_binding", "system__list_channel_bindings", "system__delete_channel_binding",
    "system__set_reply_binding", "system__clear_reply_binding",
    "trigger__create", "trigger__get", "trigger__list", "trigger__fire_now", "trigger__delete",
    "workspaces__create_workspace", "workspaces__get_workspace", "workspaces__list_workspace_sessions",
    "workspaces__get_workspace_session",
}
TOKENS = {"app_token": "xapp-runbook-private", "bot_token": "xoxb-runbook-private"}


class ReplyRule(Rule):
    """The responder agent answers from the message it was really given."""

    def matches(self, request: dict) -> bool:
        last = next((m.get("content") for m in reversed(request.get("messages", [])) if m.get("role") == "user"), None)
        if not isinstance(last, str) or not last.startswith(("help:", "manual:")):
            return False
        self.emit_text = "RESULT:" + json.dumps({"received": last, "answer": "CHANNEL:" + last})
        return True


@pytest.mark.asyncio
async def test_user_onboards_a_channel_and_receives_real_worker_replies(
    mock_llm, unique_suffix, tmp_path, unused_tcp_port,
):
    registry, _ = mock_llm
    provider, channel, workspace = (f"runbook-{kind}-{unique_suffix}" for kind in ("slack", "room", "work"))
    external = "C" + unique_suffix.upper()
    reply_model = f"runbook-responder-{unique_suffix}"
    registry.register(reply_model, [ReplyRule()])
    source = {"kind": "channel", "provider_id": provider, "channel_id": channel, "interactive": True}

    def new_trigger(label: str) -> dict:
        return {"slug": f"runbook-{label.replace('_', '-')}-{unique_suffix}", "name": label, "config": source}

    wire = SlackWire()
    with slack_server(wire) as slack_url:
        child = ("tests._support.runbook_channel_server", "--slack-url", slack_url)
        async with running_instance(tmp_path, unused_tcp_port, "channel", (PAGE,), mock_llm, command=child) as server:
            await server.add_driver("runbook-channel", f"runbook-channel-{unique_suffix}")
            await server.add_agent("runbook-responder", reply_model, [], "Answer the message.")
            await server.seed()
            await server.gate("trigger", "create", "delete")
            people = [await server.add_user(f"runbook-{role}") for role in ("owner", "reader", "stranger")]
            owner, reader, stranger = people
            default_before = await server.default_access(owner)
            await server.allow(ALLOWED)
            call, as_reader, as_admin = [await server.mcp(c) for c in (owner.client, reader.client, server.admin)]

            assert page_body(PAGE) in (await call("system__wiki_read", {"path": PAGE}))["body"]
            await call("system__list_channel_providers", {"limit": 200}, error="tool_unavailable")
            registered = await as_admin("system__create_channel_provider", {"entity": {
                "id": provider, "provider": "slack", "config": TOKENS,
            }})
            reread = await as_admin("system__get_channel_provider", {"id": provider})
            assert registered["id"] == reread["id"] == provider
            for answer in (registered, reread):
                assert all(set(answer["config"][field]) == {"*"} for field in TOKENS), answer
            await server.share("channel_providers", provider)
            target = await call("workspaces__create_workspace", {"id": workspace, "template_id": "runbook-template"})
            assert target["access"]["owners"] == [owner.user_id]
            room_body = {"id": channel, "provider_id": provider, "provider": "slack", "external_id": external,
                         "label": "Private room", "config": {"chats": {"enabled": False}}}
            room = await call("system__create_channel", {"entity": room_body})
            assert room["access"]["owners"] == [owner.user_id]
            policies = {name: await gate_policy(call, "trigger", name) for name in ("create", "delete")}
            assert policies == {name: default_policy_id("trigger", name) for name in policies}
            await call("trigger__create", new_trigger("create"), error="tool_unavailable")

            async def triggers():  # as the administrator, who sees every owner's rows
                return await as_admin("trigger__list", {"kind": "channel"})

            async def stage(label, operation, person, arguments, **outcome):
                return await server.stage(
                    person, label, f"trigger__{operation}", arguments,
                    policy_id=policies[operation], state=triggers, **outcome,
                )

            rejected = await stage("reject_create", "create", owner, new_trigger("reject_create"),
                                   decision="rejected", refused=True)
            assert rejected["rejected"] is True and rejected["tool_name"] == "create"
            denied = await stage("denied_create", "create", stranger, new_trigger("denied_create"), refused=True)
            assert denied["type"] == "not-found"
            created = await stage("create", "create", owner, new_trigger("create"))
            trigger = created["id"]
            assert created["config"] == source and created["access"]["owners"] == [owner.user_id]
            assert created["owner"]["type"] == "user" and created["owner"]["role"] == "user"
            assert created["owner"]["user_id"] == owner.user_id
            assert any(row["id"] == trigger and row["config"] == source for row in await triggers())

            binding_arguments = {
                "trigger_id": trigger, "event_matcher": {"event_type": "message.posted", "text_pattern": "^help:"},
                "config": {"kind": "agent_fresh_session", "workspace_id": workspace, "agent_id": "runbook-responder"},
                "payload_template": "{{ event.text }}", "reply_target": "source_thread",
            }
            binding = await call("system__create_channel_binding", binding_arguments)
            bound_by = binding["owner"]
            assert (bound_by["type"], bound_by["role"], bound_by["user_id"]) == ("user", "user", owner.user_id)
            assert binding["trigger_id"] == trigger and binding["config"] == binding_arguments["config"]
            assert binding["event_matcher"]["event_type"] == "message.posted"
            assert binding["event_matcher"]["text_pattern"] == "^help:" and binding["enabled"] is True
            assert binding["payload_template"] == "{{ event.text }}" and binding["reply_target"] == "source_thread"
            listed = await call("system__list_channel_bindings", {"trigger_id": trigger})
            assert any(b["id"] == binding["id"] and b["owner"]["user_id"] == owner.user_id for b in listed)

            for plural, identifier in (("channels", channel), ("triggers", trigger)):
                view = (await owner.client.get(f"/v1/{plural}/{identifier}/access")).json()
                response = await owner.client.put(f"/v1/{plural}/{identifier}/access", json={
                    "owners": [owner.user_id], "grants": {reader.user_id: "read"}, "public": False, "rev": view["rev"],
                })
                assert response.status_code == 200, response.text
            for scoped, arguments in (
                ("system__create_channel_binding", binding_arguments),
                ("system__delete_channel_binding", {"trigger_id": trigger, "subscription_id": binding["id"]}),
                ("trigger__fire_now", {"id": trigger}),
            ):
                assert "forbidden" in await as_reader(scoped, arguments, error="tool_failed")
            assert len(await call("system__list_channel_bindings", {"trigger_id": trigger})) == 1
            manual_fire = await call("trigger__fire_now", {"id": trigger})
            assert manual_fire["results"]
            assert all(r["skipped"] and r["error_code"] == "skipped_no_match" for r in manual_fire["results"])

            def session_info(value: dict) -> SessionInfo:
                info = SessionInfo.model_validate(value)
                assert info.workspace_id == workspace and info.agent_id == "runbook-responder"
                return info

            async def sessions() -> list[SessionInfo]:
                page = await call("workspaces__list_workspace_sessions", {"workspace_id": workspace, "limit": 200})
                return [session_info(item) for item in page["items"]]

            def posts() -> list[dict]:
                return [q["payload"] for q in wire.requests if q["method"] == "chat.postMessage"]

            async def deliver(event: dict):
                return await server.admin.post(f"/__fixture__/channel-event/{channel}", json=event)

            assert await sessions() == []
            inbound = {"channel": external, "user": "UHUMAN", "ts": "1731600001.000002",
                       "thread_ts": "1731600001.000001", "text": f"help: Cedar {unique_suffix}"}
            assert (await deliver(inbound)).status_code == 409  # the fixture route never builds a listener
            saved = await call("system__update_channel", {
                "id": channel, "entity": {**room_body, "config": {"chats": {"enabled": True}}},
            })
            assert saved["id"] == channel and saved["config"]["chats"]["enabled"] is True
            assert saved["access"]["owners"] == room["access"]["owners"]
            unmatched = {**inbound, "ts": "1731600002.000002", "thread_ts": "1731600002.000001",
                         "text": "not a help request"}

            async def listening():
                response = await deliver(unmatched)
                return None if response.status_code == 409 else response

            response = await until(listening, "updating the channel never started its listener", 45)
            assert response.status_code == 200 and response.json()["routed"] is True
            await call("system__set_reply_binding", {"workspace_id": workspace, "channel_id": channel})
            standing = (await call("workspaces__get_workspace", {"id": workspace}))["reply_binding"]
            assert standing["channel_id"] == channel
            assert await sessions() == [] and posts() == []
            response = await deliver(inbound)
            assert response.status_code == 200 and response.json()["routed"] is True
            spawned = await sessions()
            assert len(spawned) == 1
            inbound_session = spawned[0].session_id

            async def replied(session_id: str, text: str) -> tuple[dict, list[dict]]:
                row = await server.completed(owner, session_id)

                async def posted():
                    return [p for p in posts() if "CHANNEL:" + text in p.get("text", "")] or None

                sent = await until(posted, f"session {session_id} never posted its answer to the channel")
                assert all(p["channel"] == external and p.get("thread_ts") for p in sent), sent
                reply = read_run(await server.messages(owner.client, session_id)).reply()
                assert reply == {"received": text, "answer": "CHANNEL:" + text}
                key = {"workspace_id": workspace, "session_id": session_id}
                native = await call("workspaces__get_workspace_session", key)
                info = session_info(native["info"])
                assert info.session_id == session_id and info.ended_reason == "completed"
                assert native["status"] == info.status.value == "ended"
                assert row["workspace_id"] == workspace and row["binding"]["agent_id"] == "runbook-responder"
                return row, sent

            row, sent = await replied(inbound_session, inbound["text"])
            assert all(p["thread_ts"] == inbound["thread_ts"] for p in sent), sent
            assert row["metadata"]["trigger_id"] == trigger and row["metadata"]["subscription_id"] == binding["id"]
            assert row["metadata"]["reply_binding"]["channel_id"] == channel
            assert row["metadata"]["reply_binding"]["anchor"] == inbound["thread_ts"]
            manual_session = await server.start(owner, "runbook-responder", f"manual: Cedar {unique_suffix}", workspace)
            assert manual_session != inbound_session
            row, sent = await replied(manual_session, f"manual: Cedar {unique_suffix}")
            assert not row["metadata"].get("reply_binding")
            assert all(p["thread_ts"] != inbound["thread_ts"] for p in sent), sent

            await call("system__delete_channel_binding", {"trigger_id": trigger, "subscription_id": binding["id"]})
            assert await call("system__list_channel_bindings", {"trigger_id": trigger}) == []
            await call("system__clear_reply_binding", {"workspace_id": workspace})
            assert (await call("workspaces__get_workspace", {"id": workspace}))["reply_binding"] is None
            assert await stage("delete", "delete", owner, {"id": trigger}) == {"ok": True}
            assert trigger not in {row["id"] for row in await triggers()}
            for plural, identifier, client in (
                ("workspaces", workspace, owner.client), ("channels", channel, owner.client),
                ("channel_providers", provider, server.admin),
            ):
                assert (await client.delete(f"/v1/{plural}/{identifier}")).status_code == 204
                assert (await client.get(f"/v1/{plural}/{identifier}")).status_code == 404
            assert await server.default_access(owner) == default_before
