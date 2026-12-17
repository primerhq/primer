"""The toolset OAuth save contract against the real REST routes (audit G4: G4-03, G4-04, G4-05).

The bodies these cases send are the ones the console's toolset form builds
(the form itself lives in ``web/`` and its own behavior is pinned by the
web/ vitest suite); what this file pins is the server end of the same
round trip: an unchanged save (masked or null secret) keeps the sign-in,
a grant switch saves without the token endpoint or is refused with its
reason, and the server's 422s name their field.
"""

from __future__ import annotations

import json

from primer.model.provider import Toolset
from tests.api.test_require_user_admin import _login, _seed
from tests.toolset.oauth._service_helpers import target_of, token_row

NO_PROBE = {"allow_unreachable": "true"}
MCP_URL = "http://mcp.example.com/mcp"


def _body(oauth: dict, toolset_id: str = "kb", url: str = MCP_URL) -> dict:
    return {"id": toolset_id, "provider": "mcp",
            "config": {"transport": "http", "config": {"url": url, "headers": {"X-Trace": "t"}, "oauth": oauth}}}


async def _as(raw_client, app, role: str) -> None:
    await _seed(app, uid=f"g4-{role}", username=f"g4-{role}", role=role)
    await _login(raw_client, f"g4-{role}")


async def _create(raw_client, app, oauth: dict, *, connect: bool = True) -> None:
    await _as(raw_client, app, "admin")
    r = await raw_client.post("/v1/toolsets", params=NO_PROBE, json=_body(oauth))
    assert r.status_code == 201, r.text
    if connect:
        stored = await app.state.storage_provider.get_storage(Toolset).get("kb")
        await app.state.mcp_oauth.store.replace_tokens(token_row(app.state.mcp_oauth.store, target_of(stored)))


async def _served(raw_client) -> dict:
    r = await raw_client.get("/v1/toolsets/kb")
    assert r.status_code == 200, r.text
    return r.json()


async def _share_full(raw_client) -> None:
    """The admin owner shares full with the user (seeded by ``_as``) so the
    user's save lands on the form rule under test instead of the
    out-of-access 404; returns to the user's session."""
    await _login(raw_client, "g4-admin")
    r = await raw_client.put(
        "/v1/toolsets/kb/access",
        json={"owners": ["g4-admin"], "grants": {"g4-user": "full"}},
    )
    assert r.status_code == 200, r.text
    await _login(raw_client, "g4-user")


async def _stored_oauth(app) -> dict:
    stored = await app.state.storage_provider.get_storage(Toolset).get("kb")
    return stored.config.config.oauth


PUBLIC_STATIC = {"grant": "authorization_code", "scopes": ["read"], "static_client": {"client_id": "pub-client"}}
CONFIDENTIAL_STATIC = {"grant": "authorization_code", "scopes": ["read"], "static_client": {"client_id": "c1", "client_secret": "s1"}}
CLIENT_CREDENTIALS = {"grant": "client_credentials", "scopes": ["read"], "token_endpoint": "http://mcp.example.com/token",
                      "static_client": {"client_id": "cc", "client_secret": "cc-secret"}}


# ---- G4-03: an unchanged save (null or masked secret) keeps the sign-in ---------


async def test_an_unchanged_admin_save_of_a_public_static_client_keeps_the_sign_in(raw_client, app) -> None:
    await _create(raw_client, app, PUBLIC_STATIC)
    served = await _served(raw_client)
    assert served["config"]["config"]["oauth"]["static_client"]["client_secret"] is None

    r = await raw_client.put("/v1/toolsets/kb", json=served)
    assert r.status_code == 200, r.text
    assert await app.state.mcp_oauth.store.get_tokens("kb") is not None, "an unchanged save signed the toolset out"


async def test_a_users_unchanged_save_of_a_public_static_client_is_accepted(raw_client, app) -> None:
    await _create(raw_client, app, PUBLIC_STATIC)
    await _as(raw_client, app, "user")
    await _share_full(raw_client)
    served = await _served(raw_client)

    r = await raw_client.put("/v1/toolsets/kb", json=served)
    assert r.status_code == 200, r.text
    assert await app.state.mcp_oauth.store.get_tokens("kb") is not None


async def test_an_unchanged_save_of_a_confidential_static_client_keeps_the_sign_in(raw_client, app) -> None:
    await _create(raw_client, app, CONFIDENTIAL_STATIC)
    served = await _served(raw_client)
    assert served["config"]["config"]["oauth"]["static_client"]["client_secret"] == "**********"

    r = await raw_client.put("/v1/toolsets/kb", json=served)
    assert r.status_code == 200, r.text
    assert await app.state.mcp_oauth.store.get_tokens("kb") is not None
    assert (await _stored_oauth(app)).static_client.client_secret.get_secret_value() == "s1"


# ---- G4-04: a browser sign-in sends no token endpoint ----------------------------


async def test_switching_client_credentials_to_browser_sign_in_saves_without_the_token_endpoint(raw_client, app) -> None:
    await _create(raw_client, app, CLIENT_CREDENTIALS, connect=False)
    served = await _served(raw_client)
    body = json.loads(json.dumps(served))
    oauth = body["config"]["config"]["oauth"]
    oauth["grant"] = "authorization_code"
    oauth["token_endpoint"] = None
    oauth["static_client"]["client_secret"] = "browser-secret"

    r = await raw_client.put("/v1/toolsets/kb", json=body)
    assert r.status_code == 200, r.text
    stored = await _stored_oauth(app)
    assert stored.grant == "authorization_code"
    assert stored.token_endpoint is None
    assert stored.static_client.client_secret.get_secret_value() == "browser-secret"


async def test_switching_with_the_masked_secret_kept_is_refused_with_its_reason(raw_client, app) -> None:
    """The stored secret is kept only for its origin, and the token endpoint going away moves it: the server asks for the secret again (the refusal is no longer the silent 'token_endpoint applies to client credentials only')."""
    await _create(raw_client, app, CLIENT_CREDENTIALS, connect=False)
    served = await _served(raw_client)
    body = json.loads(json.dumps(served))
    oauth = body["config"]["config"]["oauth"]
    oauth["grant"] = "authorization_code"
    oauth["token_endpoint"] = None  # the masked client_secret stays as served

    r = await raw_client.put("/v1/toolsets/kb", json=body)
    assert r.status_code == 422, r.text
    assert "token_endpoint applies to client credentials only" not in r.text
    assert "re-enter the secret" in r.text


# ---- G4-05: the server's 422 names its field -------------------------------------


async def test_a_refused_token_endpoint_is_named_under_its_field(raw_client, app) -> None:
    await _create(raw_client, app, CLIENT_CREDENTIALS, connect=False)
    served = await _served(raw_client)
    body = json.loads(json.dumps(served))
    body["config"]["config"]["oauth"]["token_endpoint"] = "ftp://mcp.example.com/token"

    r = await raw_client.put("/v1/toolsets/kb", json=body)
    assert r.status_code == 422, r.text
    locs = [e["loc"] for e in r.json()["extensions"]["errors"]]
    assert any("function-after[_validate_config_matches_transport(), McpConfig]" in loc and "HttpConfig" in loc for loc in locs), locs
    assert all(loc[0] != "body" for loc in locs), locs
    assert any("token_endpoint must be an http or https URL with a host" in json.dumps(e) for e in r.json()["extensions"]["errors"])


async def test_a_refused_url_is_named_under_the_url_field(raw_client, app) -> None:
    await _create(raw_client, app, PUBLIC_STATIC, connect=False)
    served = await _served(raw_client)
    served["config"]["config"]["url"] = ""

    r = await raw_client.put("/v1/toolsets/kb", json=served)
    assert r.status_code == 422, r.text
    assert "String should have at least 1 character" in r.text


async def test_an_error_with_no_field_of_its_own_names_the_oauth_block(raw_client, app) -> None:
    await _create(raw_client, app, PUBLIC_STATIC, connect=False)
    served = await _served(raw_client)
    # The body G4-04 used to send: the OAuth block's own check refuses it, at the `oauth` loc, which no single field owns.
    served["config"]["config"]["oauth"]["token_endpoint"] = "http://mcp.example.com/token"

    r = await raw_client.put("/v1/toolsets/kb", json=served)
    assert r.status_code == 422, r.text
    errors = r.json()["extensions"]["errors"]
    # The refusal lands at the `oauth` loc, which no single field owns (the
    # form draws it in its banner, not under a field), and it is a field-level
    # error, not a body-level one.
    oauth_errors = [e for e in errors if e["loc"][-1] == "oauth"]
    assert oauth_errors and all(
        "token_endpoint applies to client credentials only" in e["msg"] for e in oauth_errors
    ), errors
    assert all(e["loc"][0] != "body" for e in errors), errors