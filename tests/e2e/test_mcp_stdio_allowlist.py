"""An MCP stdio command outside ``mcp_stdio_allowed_commands`` is a clean 503.

The row is accepted, since the allowlist is checked when a session opens, and ``/tools`` then answers
service-unavailable, never an internal error. The bringup allows only npx, python and uv.
"""

from __future__ import annotations

import httpx
import pytest


@pytest.mark.asyncio
async def test_t0245_mcp_stdio_command_outside_allowlist_returns_503(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    """``GET /tools`` on a command outside the allowlist is a 503 that names the allowlist."""
    toolset_id = f"ts-t245-{unique_suffix}"

    # Any unique command: the allowlist holds only npx, python and uv.
    disallowed = f"nope-not-allowed-{unique_suffix}"

    r = await client.post(
        "/v1/toolsets",
        json={
            "id": toolset_id,
            "provider": "mcp",
            "config": {
                "transport": "stdio",
                "config": {
                    "command": [disallowed, "--no-such-flag"],
                    "env": {},
                },
            },
        },
    )
    assert r.status_code == 201, r.text

    try:
        r = await client.get(f"/v1/toolsets/{toolset_id}/tools")
        assert r.status_code == 503, (
            f"GET /v1/toolsets/{toolset_id}/tools returned "
            f"{r.status_code} (expected 503 from allowlist refusal): "
            f"{r.text}"
        )
        body = r.json()

        assert "type" in body, body
        assert "title" in body, body
        assert "status" in body, body
        assert body["status"] == 503, body

        err_type = body["type"]
        assert "internal" not in err_type, (
            f"503 envelope type leaked /errors/internal: {body!r}"
        )
        # ConfigError maps to 503.
        assert err_type.endswith("/errors/service-unavailable"), (
            f"Expected /errors/service-unavailable; got type={err_type!r}"
        )

        # The detail must name the allowlist and the command, so an operator can act.
        detail = body.get("detail", "") or ""
        assert "allowlist" in detail.lower() or "allowed" in detail.lower(), (
            f"503 detail doesn't mention allowlist: {detail!r}"
        )
        assert disallowed in detail, (
            f"503 detail doesn't echo the rejected command "
            f"{disallowed!r}: {detail!r}"
        )
    finally:
        try:
            await client.delete(f"/v1/toolsets/{toolset_id}")
        except Exception:  # noqa: BLE001
            pass
