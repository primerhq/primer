"""ChannelProvider validation for Slack, Telegram and Discord, and Channel uniqueness, in one operator walk.

Bad tokens never persist and secrets are masked on read. A Channel checks its provider exists (422) before uniqueness on
(provider_id, external_id), a 409 naming both and the existing id. Nothing answers 5xx.
"""

from __future__ import annotations

import json

import httpx
import pytest

from tests._support.smk import smk


# Long enough for Discord's length floor without looking like a real token.
_FAKE_DISCORD_TOKEN = "x" * 60
# The Telegram shape, <id>:<hash>, at least 20 characters.
_FAKE_TELEGRAM_TOKEN = "1234567890:abcdefghij1234567890"


@smk("SMK-CHT-05")
@pytest.mark.asyncio
async def test_t0860_channels_cross_platform_validation_journey(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    cp_storage_urls: list[str] = []
    ch_id: str | None = None
    try:
        slack_id = f"cp-slack-t860-{unique_suffix}"
        r = await client.post(
            "/v1/channel_providers",
            json={
                "id": slack_id,
                "provider": "slack",
                "config": {
                    "app_token": "xapp-1-abcdef",
                    "bot_token": "xoxb-1-abcdef",
                    "signing_secret": "supersecret",
                },
            },
        )
        assert r.status_code == 201, r.text
        cp_storage_urls.insert(0, f"/v1/channel_providers/{slack_id}")
        got = await client.get(f"/v1/channel_providers/{slack_id}")
        assert got.status_code == 200, got.text
        got_str = got.text
        # Secret round-trip: raw tokens NEVER appear in GET response.
        assert "xapp-1-abcdef" not in got_str, got_str
        assert "xoxb-1-abcdef" not in got_str, got_str
        assert "supersecret" not in got_str, got_str

        r = await client.post(
            "/v1/channel_providers",
            json={
                "id": f"cp-slack-bad-{unique_suffix}",
                "provider": "slack",
                "config": {
                    "app_token": "wrongprefix-1-abc",  # missing xapp-
                    "bot_token": "xoxb-1-abc",
                },
            },
        )
        assert r.status_code == 422, r.text
        env = r.json()
        assert env["type"].endswith("/validation-error"), env
        env_str = json.dumps(env)
        assert "/errors/internal" not in env_str, env

        r = await client.post(
            "/v1/channel_providers",
            json={
                "id": f"cp-tg-bad-{unique_suffix}",
                "provider": "telegram",
                "config": {"bot_token": "shorttoken"},  # no colon, <20
            },
        )
        assert r.status_code == 422, r.text
        env = r.json()
        assert env["type"].endswith("/validation-error"), env
        env_str = json.dumps(env)
        assert "/errors/internal" not in env_str, env

        tg_id = f"cp-tg-t860-{unique_suffix}"
        r = await client.post(
            "/v1/channel_providers",
            json={
                "id": tg_id,
                "provider": "telegram",
                "config": {"bot_token": _FAKE_TELEGRAM_TOKEN},
            },
        )
        assert r.status_code == 201, r.text
        cp_storage_urls.insert(0, f"/v1/channel_providers/{tg_id}")

        disc_id = f"cp-disc-t860-{unique_suffix}"
        r = await client.post(
            "/v1/channel_providers",
            json={
                "id": disc_id,
                "provider": "discord",
                "config": {"bot_token": _FAKE_DISCORD_TOKEN},
            },
        )
        assert r.status_code == 201, r.text
        cp_storage_urls.insert(0, f"/v1/channel_providers/{disc_id}")
        got = await client.get(f"/v1/channel_providers/{disc_id}")
        assert got.status_code == 200, got.text
        assert _FAKE_DISCORD_TOKEN not in got.text, got.text
        assert got.json()["provider"] == "discord"

        r = await client.post(
            "/v1/channels",
            json={
                "id": f"ch-noprov-{unique_suffix}",
                "provider_id": f"does-not-exist-{unique_suffix}",
                "provider": "slack",
                "external_id": "C0123ABC999",
                "label": "T0860 dead-ref channel",
            },
        )
        assert r.status_code == 422, r.text
        env_str = r.text
        assert "/errors/internal" not in env_str, env_str

        ch_id = f"ch-t860-{unique_suffix}"
        ch_external_id = f"C0123ABC{unique_suffix[:6].upper()}"
        r = await client.post(
            "/v1/channels",
            json={
                "id": ch_id,
                "provider_id": slack_id,
                "provider": "slack",
                "external_id": ch_external_id,
                "label": "T0860 cross-platform channel",
            },
        )
        assert r.status_code == 201, r.text

        r = await client.post(
            "/v1/channels",
            json={
                "id": f"ch-t860-dup-{unique_suffix}",
                "provider_id": slack_id,
                "provider": "slack",
                "external_id": ch_external_id,
                "label": "duplicate pair",
            },
        )
        assert r.status_code == 409, r.text
        env = r.json()
        assert env["type"].endswith("/conflict"), env
        detail = env.get("detail") or ""
        assert slack_id in detail and ch_external_id in detail, (
            f"conflict detail should name both fields; got: {detail!r}"
        )
        assert ch_id in detail, (
            f"conflict detail should name the existing channel id; "
            f"got: {detail!r}"
        )
    finally:
        if ch_id is not None:
            try:
                await client.delete(f"/v1/channels/{ch_id}")
            except Exception:  # noqa: BLE001
                pass
        for url in cp_storage_urls:
            try:
                await client.delete(url)
            except Exception:  # noqa: BLE001
                pass
