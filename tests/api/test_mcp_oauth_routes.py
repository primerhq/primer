from __future__ import annotations

import json

import pytest

from primer.access.acting import acting_as
from primer.api.registries.provider_registry import _build_default_toolset_factory
from primer.access.person import Person
from primer.common.secret_box import SecretBox
from primer.model.access import Access
from primer.model.mcp_oauth import McpOAuthPendingSignIn
from primer.model.provider import Toolset
from primer.toolset.oauth.service import ToolsetOAuthService
from tests._support.mock_oauth_mcp_fixtures import mock_oauth_mcp  # noqa: F401
from tests.api.test_require_user_admin import _login, _seed
from tests.toolset.oauth._service_helpers import authorize, connect, make_toolset, target_of


#: The cookie the start answer sets to bind the sign-in to the browser that started it.
BINDING_COOKIE = "primer_mcp_oauth"


def _keep_only_the_binding(raw_client) -> None:
    """The callback needs no session, so drop the admin's session cookie; keep the sign-in's binding cookie, which the callback requires."""
    kept = [cookie for cookie in raw_client.cookies.jar if cookie.name == BINDING_COOKIE]
    assert kept, "the start answer set no binding cookie"
    raw_client.cookies.clear()
    for cookie in kept:
        raw_client.cookies.jar.set_cookie(cookie)


@pytest.fixture
async def oauth_app(app, fake_storage_provider, fake_provider_registry):
    await app.state.mcp_oauth.aclose()
    service = ToolsetOAuthService(
        storage_provider=fake_storage_provider,
        secret_box=SecretBox.from_key_material("routes-test-key-0123456789"),
        auth_enabled=False,  # connect() with no person seeds the shared browser row, the system person's on an auth-disabled install
    )
    app.state.mcp_oauth = service
    fake_provider_registry._toolset_factory = _build_default_toolset_factory(oauth=service)
    yield app
    await service.aclose()


async def _login_as(raw_client, app, role: str) -> None:
    await _seed(app, uid=f"u-{role}", username=role, role=role)
    await _login(raw_client, role)


async def _store(app, toolset: Toolset) -> None:
    await app.state.storage_provider.get_storage(Toolset).create(toolset)


async def test_start_is_for_whoever_may_use_the_toolset_not_admin_only(raw_client, oauth_app, mock_oauth_mcp) -> None:
    """A browser sign-in is the caller's own, so any full user who may use the toolset starts one; a user who may not
    use it is answered as for a missing toolset. The admin role is no longer the rule (and an admin still may)."""
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    await _login_as(raw_client, oauth_app, "admin")
    started = await raw_client.post("/v1/toolsets/kb/oauth/start")
    assert started.status_code == 200, started.text
    assert started.json()["authorize_url"]

    raw_client.cookies.clear()
    await _login_as(raw_client, oauth_app, "user")
    refused = await raw_client.post("/v1/toolsets/kb/oauth/start")
    assert refused.status_code == 404 and refused.json()["detail"] == "Toolset 'kb' does not exist", refused.text

    storage = oauth_app.state.storage_provider.get_storage(Toolset)
    await storage.update((await storage.get("kb")).model_copy(update={"access": Access(grants={"u-user": "read"})}))
    started = await raw_client.post("/v1/toolsets/kb/oauth/start")
    assert started.status_code == 200, started.text
    assert started.json()["authorize_url"]


async def test_start_for_a_toolset_without_oauth_is_400(raw_client, oauth_app, mock_oauth_mcp) -> None:
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth=None))
    await _login_as(raw_client, oauth_app, "admin")
    response = await raw_client.post("/v1/toolsets/kb/oauth/start")
    assert response.status_code == 400
    assert "no OAuth settings" in response.text


async def test_start_for_a_builtin_toolset_is_400(raw_client, oauth_app) -> None:
    await _login_as(raw_client, oauth_app, "admin")
    response = await raw_client.post("/v1/toolsets/system/oauth/start")
    assert response.status_code == 400
    assert "no OAuth settings" in response.text


async def test_start_for_a_missing_toolset_is_404(raw_client, oauth_app) -> None:
    await _login_as(raw_client, oauth_app, "admin")
    assert (await raw_client.post("/v1/toolsets/missing/oauth/start")).status_code == 404


@pytest.mark.parametrize(("headers", "address"), [
    pytest.param({}, "http://test", id="no-browser"),
    pytest.param({"Origin": "http://test"}, "http://test", id="opened-directly"),
    pytest.param({"Origin": "https://test"}, "https://test", id="a-proxy-ends-https"),
    pytest.param({"Origin": "https://p.example:8443", "X-Forwarded-Host": "p.example:8443"}, "https://p.example:8443", id="a-proxy-says-the-host"),
    pytest.param({"Origin": "https://p.example", "Sec-Fetch-Site": "same-origin"}, "https://p.example", id="a-proxy-says-nothing"),
    pytest.param({"Origin": "https://other.example", "Sec-Fetch-Site": "cross-site"}, "http://test", id="another-sites-page"),
    pytest.param({"Origin": "https://test", "Sec-Fetch-Site": "same-site"}, "http://test", id="a-page-beside-ours"),
    pytest.param({"Origin": "null", "Sec-Fetch-Site": "same-origin"}, "http://test", id="no-address"),
])
async def test_start_without_a_public_url_uses_the_browsers_address(raw_client, oauth_app, mock_oauth_mcp, headers, address) -> None:
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    await _login_as(raw_client, oauth_app, "admin")
    response = await raw_client.post("/v1/toolsets/kb/oauth/start", headers=headers)
    assert response.json()["redirect_uri"] == f"{address}/v1/toolsets/kb/oauth/callback"


async def test_start_uses_the_public_url(raw_client, oauth_app, mock_oauth_mcp) -> None:
    oauth_app.state.mcp_oauth._public_url = "https://primer.example"  # noqa: SLF001
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    await _login_as(raw_client, oauth_app, "admin")
    response = await raw_client.post("/v1/toolsets/kb/oauth/start")
    assert response.json()["redirect_uri"] == "https://primer.example/v1/toolsets/kb/oauth/callback"


async def test_a_browser_callback_redirects_to_the_toolsets_page(raw_client, oauth_app, mock_oauth_mcp) -> None:
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    await _login_as(raw_client, oauth_app, "admin")
    started = (await raw_client.post("/v1/toolsets/kb/oauth/start")).json()
    back = authorize(started["authorize_url"])
    _keep_only_the_binding(raw_client)
    response = await raw_client.get(
        "/v1/toolsets/kb/oauth/callback",
        params=back,
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/console/platform/toolsets/kb"


async def test_an_api_callback_answers_json(raw_client, oauth_app, mock_oauth_mcp) -> None:
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    await _login_as(raw_client, oauth_app, "admin")
    started = (await raw_client.post("/v1/toolsets/kb/oauth/start")).json()
    back = authorize(started["authorize_url"])
    _keep_only_the_binding(raw_client)
    response = await raw_client.get("/v1/toolsets/kb/oauth/callback", params=back)
    assert response.status_code == 200, response.text
    assert response.json()["status"]["state"] == "connected"


async def test_a_replayed_callback_is_invalid_state(raw_client, oauth_app, mock_oauth_mcp) -> None:
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    await _login_as(raw_client, oauth_app, "admin")
    back = authorize((await raw_client.post("/v1/toolsets/kb/oauth/start")).json()["authorize_url"])
    _keep_only_the_binding(raw_client)
    binding = list(raw_client.cookies.jar)
    assert (await raw_client.get("/v1/toolsets/kb/oauth/callback", params=back)).status_code == 200
    for cookie in binding:                              # a replay that still carries the binding: the state itself is single use
        raw_client.cookies.jar.set_cookie(cookie)
    replay = await raw_client.get("/v1/toolsets/kb/oauth/callback", params=back)
    assert replay.status_code == 400
    assert replay.json()["extensions"]["code"] == "invalid_state"


def _set_cookie_of(response, name: str) -> str:
    headers = [value for value in response.headers.get_list("set-cookie") if value.startswith(f"{name}=")]
    assert len(headers) == 1, response.headers.get_list("set-cookie")
    return headers[0]


async def test_the_start_answer_binds_the_sign_in_to_the_browser(raw_client, oauth_app, mock_oauth_mcp) -> None:
    """The start answer sets a short-lived HttpOnly, SameSite=Lax cookie, scoped to the callback path, that the callback requires. Lax is
    what lets it arrive: the provider sends the browser back with a cross-site, top-level GET."""
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    await _login_as(raw_client, oauth_app, "admin")
    started = await raw_client.post("/v1/toolsets/kb/oauth/start")
    assert started.status_code == 200, started.text
    cookie = _set_cookie_of(started, BINDING_COOKIE)
    attributes = {part.strip().split("=", 1)[0].lower(): part.strip() for part in cookie.split(";")[1:]}
    assert attributes["path"] == "Path=/v1/toolsets/kb/oauth/callback"
    assert attributes["max-age"] == "Max-Age=600", "the cookie lives as long as the pending sign-in"
    assert "httponly" in attributes and attributes["samesite"].lower() == "samesite=lax"
    assert "secure" not in attributes, "an http deployment would never send a Secure cookie back"
    value = cookie.split(";", 1)[0].split("=", 1)[1]
    assert len(value) >= 43 and value not in started.text, "the binding is a nonce of its own, kept out of the JSON answer"


async def test_the_binding_cookie_is_secure_behind_https(raw_client, oauth_app, mock_oauth_mcp) -> None:
    oauth_app.state.mcp_oauth._public_url = "https://primer.example"  # noqa: SLF001
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    await _login_as(raw_client, oauth_app, "admin")
    started = await raw_client.post("/v1/toolsets/kb/oauth/start")
    assert "secure" in _set_cookie_of(started, BINDING_COOKIE).lower().replace(" ", "").split(";")


async def test_a_callback_without_the_binding_cookie_is_invalid_state_and_spends_nothing(raw_client, oauth_app, mock_oauth_mcp) -> None:
    """Anyone who obtains the authorize URL (a browser history, a shared link, a provider-side log) can complete it with their own account
    at the provider. Without the cookie of the browser that started the sign-in the callback is refused, the pending sign-in is NOT spent (so the
    admin's own callback still works), and no token is written."""
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    await _login_as(raw_client, oauth_app, "admin")
    back = authorize((await raw_client.post("/v1/toolsets/kb/oauth/start")).json()["authorize_url"])
    _keep_only_the_binding(raw_client)
    binding = list(raw_client.cookies.jar)
    raw_client.cookies.clear()

    for headers in ({}, {"Accept": "text/html"}):
        refused = await raw_client.get("/v1/toolsets/kb/oauth/callback", params=back, headers=headers, follow_redirects=False)
        if headers:
            assert refused.status_code == 303
            assert refused.headers["location"] == (
                "/console/platform/toolsets/kb?sign_in_error=invalid_state"
            )
        else:
            assert refused.status_code == 400 and refused.json()["extensions"]["code"] == "invalid_state"
    assert await oauth_app.state.mcp_oauth.store.get_tokens("kb") is None

    for cookie in binding:
        raw_client.cookies.jar.set_cookie(cookie)
    response = await raw_client.get("/v1/toolsets/kb/oauth/callback", params=back)
    assert response.status_code == 200, response.text
    assert response.json()["status"]["state"] == "connected"


async def test_a_callback_carrying_another_browsers_cookie_is_invalid_state(raw_client, oauth_app, mock_oauth_mcp) -> None:
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    await _login_as(raw_client, oauth_app, "admin")
    back = authorize((await raw_client.post("/v1/toolsets/kb/oauth/start")).json()["authorize_url"])
    _keep_only_the_binding(raw_client)
    [cookie] = list(raw_client.cookies.jar)
    cookie.value = "a-nonce-this-browser-was-never-given-0123456789abcdef"
    raw_client.cookies.jar.set_cookie(cookie)
    response = await raw_client.get("/v1/toolsets/kb/oauth/callback", params=back)
    assert response.status_code == 400 and response.json()["extensions"]["code"] == "invalid_state"
    assert await oauth_app.state.mcp_oauth.store.get_tokens("kb") is None


async def test_a_completed_callback_clears_the_binding_cookie(raw_client, oauth_app, mock_oauth_mcp) -> None:
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    await _login_as(raw_client, oauth_app, "admin")
    back = authorize((await raw_client.post("/v1/toolsets/kb/oauth/start")).json()["authorize_url"])
    _keep_only_the_binding(raw_client)
    response = await raw_client.get("/v1/toolsets/kb/oauth/callback", params=back)
    assert response.status_code == 200, response.text
    cleared = _set_cookie_of(response, BINDING_COOKIE).lower()
    assert "max-age=0" in cleared and "path=/v1/toolsets/kb/oauth/callback" in cleared
    assert not [cookie for cookie in raw_client.cookies.jar if cookie.name == BINDING_COOKIE]


async def test_a_client_credentials_start_sets_no_binding_cookie(raw_client, oauth_app, mock_oauth_mcp) -> None:
    oauth = {"grant": "client_credentials", "static_client": {"client_id": "cc-client", "client_secret": "cc-secret"}}
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth=oauth))
    await _login_as(raw_client, oauth_app, "admin")
    started = await raw_client.post("/v1/toolsets/kb/oauth/start")
    assert started.status_code == 200, started.text
    assert not [value for value in started.headers.get_list("set-cookie") if value.startswith(f"{BINDING_COOKIE}=")]


async def test_a_declined_callback_is_access_denied(raw_client, oauth_app, mock_oauth_mcp) -> None:
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    await _login_as(raw_client, oauth_app, "admin")
    mock_oauth_mcp.state.deny_next_authorize = True
    back = authorize((await raw_client.post("/v1/toolsets/kb/oauth/start")).json()["authorize_url"])
    _keep_only_the_binding(raw_client)
    response = await raw_client.get("/v1/toolsets/kb/oauth/callback", params=back)
    assert response.status_code == 400
    assert response.json()["extensions"]["code"] == "access_denied"


async def test_an_unknown_toolset_callback_reads_like_a_bad_state(raw_client, oauth_app) -> None:
    response = await raw_client.get(
        "/v1/toolsets/missing/oauth/callback",
        params={"code": "x", "state": "not-a-state"},
    )
    assert response.status_code == 400
    assert response.json()["extensions"]["code"] == "invalid_state"


async def test_a_callback_for_a_toolset_deleted_after_start_is_invalid_state(raw_client, oauth_app, mock_oauth_mcp) -> None:
    toolset = make_toolset(mock_oauth_mcp.mcp_url, oauth={})
    await _store(oauth_app, toolset)
    await _login_as(raw_client, oauth_app, "admin")
    back = authorize((await raw_client.post("/v1/toolsets/kb/oauth/start")).json()["authorize_url"])
    await oauth_app.state.storage_provider.get_storage(Toolset).delete("kb")
    _keep_only_the_binding(raw_client)
    response = await raw_client.get("/v1/toolsets/kb/oauth/callback", params=back)
    assert response.status_code == 400
    assert response.json()["extensions"]["code"] == "invalid_state"


async def test_status_is_user_tier_and_never_serves_a_token(raw_client, oauth_app, mock_oauth_mcp) -> None:
    # Public: the status route needs read on the toolset (access control); this test is about the token never being served.
    from primer.model.access import Access

    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}).model_copy(update={"access": Access(public=True)}))
    await _login_as(raw_client, oauth_app, "user")
    response = await raw_client.get("/v1/toolsets/kb/oauth/status")
    assert response.status_code == 200
    assert response.json()["state"] == "needs_sign_in"
    assert response.json()["redirect_uri"] is None, "without PRIMER_PUBLIC_URL only a start knows the address"
    assert "access_token" not in response.text and "refresh_token" not in response.text


async def test_disconnect_is_for_whoever_may_use_the_toolset_not_admin_only(raw_client, oauth_app, mock_oauth_mcp) -> None:
    """A user who may not use the toolset is answered as for a missing one; a user who may use it ends their own
    browser sign-in, and nobody else's."""
    toolset = make_toolset(mock_oauth_mcp.mcp_url, oauth={})
    await _store(oauth_app, toolset)
    await _login_as(raw_client, oauth_app, "user")
    await connect(oauth_app.state.mcp_oauth, toolset)
    response = await raw_client.post("/v1/toolsets/kb/oauth/disconnect")
    assert response.status_code == 404 and response.json()["detail"] == "Toolset 'kb' does not exist", response.text

    storage = oauth_app.state.storage_provider.get_storage(Toolset)
    await storage.update((await storage.get("kb")).model_copy(update={"access": Access(grants={"u-user": "read"})}))
    await connect(oauth_app.state.mcp_oauth, toolset, person=Person("u-user", "user"))
    response = await raw_client.post("/v1/toolsets/kb/oauth/disconnect")
    assert response.status_code == 200 and response.json()["state"] == "needs_sign_in", response.text
    store = oauth_app.state.mcp_oauth.store
    assert await store.get_tokens(target_of(toolset, Person("u-user", "user")).key, toolset_id="kb", user_id="u-user") is None
    assert await store.get_tokens("kb") is not None, "the user's disconnect leaves every other sign-in alone"


async def test_disconnect_deletes_the_tokens(raw_client, oauth_app, mock_oauth_mcp) -> None:
    """The admin's Disconnect ends the admin's own browser sign-in; the shared row of another sign-in is not theirs."""
    toolset = make_toolset(mock_oauth_mcp.mcp_url, oauth={})
    await _store(oauth_app, toolset)
    admin = Person("u-admin", "admin")
    await _login_as(raw_client, oauth_app, "admin")
    await connect(oauth_app.state.mcp_oauth, toolset, person=admin)
    await connect(oauth_app.state.mcp_oauth, toolset)
    response = await raw_client.post("/v1/toolsets/kb/oauth/disconnect")
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "needs_sign_in"
    store = oauth_app.state.mcp_oauth.store
    assert await store.get_tokens(target_of(toolset, admin).key, toolset_id="kb", user_id="u-admin") is None
    assert await store.get_tokens("kb") is not None


async def test_deleting_a_toolset_forgets_its_sign_in(raw_client, oauth_app, mock_oauth_mcp) -> None:
    toolset = make_toolset(mock_oauth_mcp.mcp_url, oauth={})
    await _store(oauth_app, toolset)
    await connect(oauth_app.state.mcp_oauth, toolset)
    await _login_as(raw_client, oauth_app, "admin")
    response = await raw_client.delete("/v1/toolsets/kb")
    assert response.status_code == 204, response.text
    assert await oauth_app.state.mcp_oauth.store.get_tokens("kb") is None


async def test_a_listing_that_needs_sign_in_is_409(raw_client, oauth_app, mock_oauth_mcp) -> None:
    ts = make_toolset(mock_oauth_mcp.mcp_url, oauth={})
    ts.access = Access(grants={"u-user": "read"})
    await _store(oauth_app, ts)
    await _login_as(raw_client, oauth_app, "user")
    response = await raw_client.get("/v1/toolsets/kb/tools")
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["type"] == "/errors/mcp-sign-in-required"
    assert body["detail"] == "the MCP server kb needs the person this run acts for to sign in (Toolsets > kb > Connect in the console)"
    assert body["extensions"]["toolset_id"] == "kb"


async def test_the_catalogue_carries_the_auth_state(raw_client, oauth_app, mock_oauth_mcp) -> None:
    ts = make_toolset(mock_oauth_mcp.mcp_url, oauth={})
    ts.access = Access(grants={"u-user": "read"})
    await _store(oauth_app, ts)
    await _login_as(raw_client, oauth_app, "user")
    response = await raw_client.get("/v1/tools")
    assert response.status_code == 200, response.text
    entry = next(item for item in response.json()["items"] if item["id"] == "kb")
    assert entry["auth"]["state"] == "needs_sign_in"
    assert entry["available"] is False
    assert entry["unavailable_reason"] == "the MCP server kb needs the person this run acts for to sign in (Toolsets > kb > Connect in the console)"


async def test_a_rest_listing_sends_the_signed_in_users_token(raw_client, oauth_app, mock_oauth_mcp) -> None:
    """The auth middleware makes the signed-in user the acting person, so a REST listing of a browser-OAuth toolset
    sends that user's own token, never the admin's that is stored beside it."""
    ts = make_toolset(mock_oauth_mcp.mcp_url, oauth={})
    ts.access = Access(grants={"u-user": "read"})
    await _store(oauth_app, ts)
    service = oauth_app.state.mcp_oauth
    user, admin = Person("u-user", "user"), Person("u-admin", "admin")
    await _login_as(raw_client, oauth_app, "user")
    await connect(service, ts, person=admin)
    await connect(service, ts, person=user)
    row = await service.store.get_tokens(target_of(ts, user).key, toolset_id="kb", user_id="u-user")
    mock_oauth_mcp.state.seen_tokens.clear()

    listed = await raw_client.get("/v1/toolsets/kb/tools")
    catalogue = await raw_client.get("/v1/tools")

    assert listed.status_code == 200, listed.text
    assert catalogue.status_code == 200, catalogue.text
    entry = next(item for item in catalogue.json()["items"] if item["id"] == "kb")
    assert entry["available"] is True and entry["auth"]["state"] == "connected"
    assert set(mock_oauth_mcp.state.seen_tokens) == {service.store.unseal(row.access_token_enc)}


async def test_the_post_callback_is_gone(raw_client, oauth_app) -> None:
    response = await raw_client.post("/v1/toolsets/kb/oauth/callback", params={"code": "x", "state": "y"})
    assert response.status_code == 405


async def test_a_tool_cannot_start_a_browser_sign_in(oauth_app, mock_oauth_mcp) -> None:
    """A generated tool's browser-sign-in start is refused with the tag the person needs; no pending sign-in is stored."""
    await _seed(oauth_app, uid="u-admin", username="admin", role="admin")
    await _store(oauth_app, make_toolset(mock_oauth_mcp.mcp_url, oauth={}))
    provider = oauth_app.state.generated_route_toolsets.providers["toolset_oauth"]

    with acting_as(Person("u-admin", "admin")):
        refused = await provider.call(tool_name="start_toolset_sign_in", arguments={"toolset_id": "kb"})
    assert refused.is_error
    payload = json.loads(refused.output)
    assert payload["status"] == 400
    assert "<Connect toolset=\"kb\" />" in payload["detail"]
    assert "authorize_url" not in payload
    pending = oauth_app.state.storage_provider.get_storage(McpOAuthPendingSignIn)
    assert not any(row.toolset_id == "kb" for row in pending._data.values()), (
        "a refused browser sign-in stored a pending sign-in"
    )

    with acting_as(Person("u-admin", "admin")):
        status = await provider.call(tool_name="toolset_sign_in_status", arguments={"toolset_id": "kb"})
    assert not status.is_error
    body = json.loads(status.output)
    assert body["state"] == "needs_sign_in"
    assert body["redirect_uri"] is None

    oauth_app.state.mcp_oauth._public_url = "https://primer.example"  # noqa: SLF001
    with acting_as(Person("u-admin", "admin")):
        status = await provider.call(tool_name="toolset_sign_in_status", arguments={"toolset_id": "kb"})
    assert json.loads(status.output)["redirect_uri"] == "https://primer.example/v1/toolsets/kb/oauth/callback"


async def test_a_client_credentials_toolset_connects_through_the_same_tool(oauth_app, mock_oauth_mcp) -> None:
    """A client-credentials toolset connects through the same tool door: no authorize URL, and it is connected at once."""
    await _seed(oauth_app, uid="u-admin", username="admin", role="admin")
    await _store(oauth_app, make_toolset(
        mock_oauth_mcp.mcp_url,
        oauth={"grant": "client_credentials", "static_client": {"client_id": "cc-client", "client_secret": "cc-secret"}},
    ))
    provider = oauth_app.state.generated_route_toolsets.providers["toolset_oauth"]

    with acting_as(Person("u-admin", "admin")):
        started = await provider.call(tool_name="start_toolset_sign_in", arguments={"toolset_id": "kb"})
    assert not started.is_error, started.output
    payload = json.loads(started.output)
    assert payload["authorize_url"] is None
    assert payload["status"]["state"] == "connected"
