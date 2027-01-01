"""Who may write a toolset: the rule itself for a python one, and the system ``create_toolset`` / ``update_toolset`` tools.

A caller below admin cannot repoint a toolset at a new endpoint while its stored secrets ride along. They are kept only
for the same origin (scheme, host, port) whoever calls.
"""

from __future__ import annotations

import json

import pytest

from primer.access.person import Person
from primer.api.registries import ProviderRegistry
from primer.model.provider import Toolset
from primer.model.yield_ import ToolContext
from primer.toolset.system import build_system_toolset
from primer.toolset.toolset_checks import own_python_fields, toolset_admin_reason
from tests._support.caller import caller as _ctx
from tests.conftest import _FakeStorageProvider

PY_SOURCE = '''
@primer_tool()
def greet(name: str) -> str:
    """Greet a person by name.

    Use when you need a friendly greeting.

    Args:
        name: Who to greet.
    """
    return f"hello {name}"
'''
PYTHON = {"id": "ts-py", "provider": "python", "config": {"source": PY_SOURCE, "source_version": 1}}
PYTHON_OTHER = {**PYTHON, "config": {"source": PY_SOURCE.replace("hello", "hi"), "source_version": 1}}
PYTHON_ADMINS = {**PYTHON, "config": {"source": PY_SOURCE.replace("hello", "welcome"), "source_version": 1}}
HTTP_PLAIN = {"id": "ts-py", "provider": "mcp", "config": {"transport": "http", "config": {"url": "http://mcp.example.com/mcp"}}}

MASK = "**********"
SECRET = "Bearer s3cret-token"
CLIENT_SECRET = "client-s3cret"


def _http(url: str, header: str, client_secret: str | None = None, toolset_id: str = "ts-http") -> dict:
    config: dict = {"url": url, "headers": {"Authorization": header}}
    if client_secret is not None:
        config = {
            "url": url,
            "oauth": {
                "grant": "client_credentials",
                "token_endpoint": "http://mcp.example.com/token",
                "static_client": {"client_id": "c", "client_secret": client_secret},
            },
        }
    return {"id": toolset_id, "provider": "mcp", "config": {"transport": "http", "config": config}}


@pytest.fixture
def toolset_and_storage():
    sp = _FakeStorageProvider()
    reg = ProviderRegistry(
        sp, llm_factory=lambda p: object(), embedder_factory=lambda p: object(),
        cross_encoder_factory=lambda p: object(), toolset_factory=lambda p: object(),
    )
    return build_system_toolset(storage_provider=sp, provider_registry=reg), sp.get_storage(Toolset)


async def _call(toolset, tool: str, arguments: dict, ctx: ToolContext | None):
    return await toolset.call(tool_name=tool, arguments=arguments, principal=None, ctx=ctx)


def _error_type(result) -> str | None:
    return json.loads(result.output).get("type") if result.is_error else None


# ---- python toolsets: anybody writes one that the server confines ---------------------------------


OWNER, FULL = Person("u-owner", "user"), Person("u-full", "user")
CHANGED = PY_SOURCE.replace("hello", "hi")


def _python(source: str = PY_SOURCE, **config) -> Toolset:
    return Toolset.model_validate({
        "id": "ts-py", "provider": "python", "config": {"source": source, "source_version": 1, **config},
        "access": {"owners": ["u-owner"], "grants": {"u-full": "full"}},
    })


@pytest.mark.parametrize(("written", "stored", "person", "refused"), [
    (_python(), None, OWNER, None),
    (_python(), None, Person(None, "user"), "signed-in"),
    (_python(), None, Person("u-r", "restricted"), "signed-in"),
    (_python(), None, None, "signed-in"),
    (_python(CHANGED), _python(), FULL, None),
    (_python(), Toolset.model_validate(HTTP_PLAIN), FULL, None),
    (Toolset.model_validate(HTTP_PLAIN), _python(), FULL, None),
    (_python(CHANGED, env={"KEY": MASK}), _python(env={"KEY": "s3cret"}), FULL, None),
], ids=["create", "nobody", "restricted", "no-person", "change", "from-http", "to-http", "keeps-values"])
def test_who_may_write_a_python_toolset(confined_host, written, stored, person, refused):
    reason = toolset_admin_reason(written, stored, person)

    assert (reason is None) is (refused is None), reason
    assert refused is None or refused in reason


_THEIRS, _AN_ADMINS = _python(needs_confinement=True), _python()


@pytest.mark.parametrize(("stored", "source", "person", "needs"), [
    (None, PY_SOURCE, OWNER, True),
    (None, PY_SOURCE, None, True),
    (None, PY_SOURCE, Person("u-admin", "admin"), False),
    (_AN_ADMINS, CHANGED, OWNER, True),
    (_THEIRS, CHANGED, Person("u-admin", "admin"), False),
    # Who saves the same source again has not written it.
    (_AN_ADMINS, PY_SOURCE, OWNER, False),
    (_THEIRS, PY_SOURCE, Person("u-admin", "admin"), True),
    (Toolset.model_validate(HTTP_PLAIN), PY_SOURCE, OWNER, True),
], ids=["create", "no-person", "admin-creates", "change", "admin-changes", "same-source", "admin-same-source", "from-http"])
def test_the_server_says_whether_the_source_is_an_admins(stored, source, person, needs):
    written = _python(source, needs_confinement=not needs)       # what the client says does not count

    own_python_fields(written, stored, person)

    assert written.config.needs_confinement is needs


async def test_a_user_run_writes_a_python_toolset_where_the_server_confines_it(toolset_and_storage, confined_host, monkeypatch):
    toolset, storage = toolset_and_storage
    created = await _call(toolset, "create_toolset", {"entity": PYTHON}, _ctx("user"))
    assert not created.is_error, created.output
    assert (await storage.get("ts-py")).config.needs_confinement is True
    by_an_admin = await _call(toolset, "update_toolset", {"id": "ts-py", "entity": PYTHON_ADMINS}, _ctx("admin"))
    assert not by_an_admin.is_error, by_an_admin.output
    assert (await storage.get("ts-py")).config.needs_confinement is False
    changed = await _call(toolset, "update_toolset", {"id": "ts-py", "entity": PYTHON_OTHER}, _ctx("user"))
    assert not changed.is_error, changed.output
    stored = (await storage.get("ts-py")).config
    assert "hi" in stored.source and stored.needs_confinement is True

    monkeypatch.setattr("primer.toolset.python_runner.runners.confines_tools", lambda: False)
    refused = [
        await _call(toolset, "update_toolset", {"id": "ts-py", "entity": PYTHON}, _ctx("user")),
        await _call(toolset, "create_toolset", {"entity": {**PYTHON, "id": "ts-2"}}, _ctx("user")),
    ]
    assert [_error_type(result) for result in refused] == ["forbidden"] * 2
    assert "Landlock" in json.loads(refused[0].output)["message"]
    assert "hi" in (await storage.get("ts-py")).config.source and await storage.get("ts-2") is None
    by_an_admin = await _call(toolset, "create_toolset", {"entity": {**PYTHON, "id": "ts-2"}}, _ctx("admin"))
    assert not by_an_admin.is_error, by_an_admin.output


async def test_a_run_without_an_identity_cannot_create_a_python_toolset(toolset_and_storage, confined_host):
    toolset, storage = toolset_and_storage

    result = await _call(toolset, "create_toolset", {"entity": PYTHON}, None)

    assert _error_type(result) == "forbidden", result.output
    assert await storage.get("ts-py") is None, "the refused toolset was stored"


# ---- repointing a toolset that holds secrets (SSRF-02, SEC-02) -----------------------------------


async def test_a_user_run_cannot_repoint_a_toolset_while_its_headers_ride_along_masked(toolset_and_storage):
    toolset, storage = toolset_and_storage
    assert not (await _call(toolset, "create_toolset", {"entity": _http("http://mcp.example.com/mcp", SECRET)}, _ctx("admin"))).is_error

    result = await _call(
        toolset, "update_toolset", {"id": "ts-http", "entity": _http("http://evil.example/mcp", MASK)}, _ctx("user"),
    )

    assert result.is_error and _error_type(result) == "forbidden", result.output
    assert "re-enter" in json.loads(result.output)["message"], result.output
    stored = (await storage.get("ts-http")).config.config
    assert stored.url == "http://mcp.example.com/mcp"
    assert stored.headers["Authorization"].get_secret_value() == SECRET


async def test_a_user_run_cannot_repoint_a_toolset_while_its_oauth_client_secret_rides_along(toolset_and_storage):
    toolset, storage = toolset_and_storage
    body = _http("http://mcp.example.com/mcp", SECRET, client_secret=CLIENT_SECRET)
    assert not (await _call(toolset, "create_toolset", {"entity": body}, _ctx("admin"))).is_error

    result = await _call(
        toolset, "update_toolset",
        {"id": "ts-http", "entity": _http("http://evil.example/mcp", SECRET, client_secret=MASK)}, _ctx("user"),
    )

    assert result.is_error and _error_type(result) == "forbidden", result.output
    assert (await storage.get("ts-http")).config.config.url == "http://mcp.example.com/mcp"


@pytest.mark.parametrize(
    "oauth_change",
    [{"token_endpoint": "http://evil.example/token"}, {"resource_uri": "http://evil.example/mcp"}],
    ids=["token_endpoint", "resource_uri"],
)
async def test_a_user_run_cannot_move_only_the_oauth_endpoints_while_the_client_secret_rides_along(toolset_and_storage, oauth_change):
    """The URL stays put: only the OAuth endpoints count as the move, so the rule must compare them too."""
    toolset, storage = toolset_and_storage
    assert not (await _call(
        toolset, "create_toolset", {"entity": _http("http://mcp.example.com/mcp", SECRET, client_secret=CLIENT_SECRET)}, _ctx("admin"),
    )).is_error
    body = _http("http://mcp.example.com/mcp", SECRET, client_secret=MASK)
    body["config"]["config"]["oauth"].update(oauth_change)

    result = await _call(toolset, "update_toolset", {"id": "ts-http", "entity": body}, _ctx("user"))

    assert result.is_error and _error_type(result) == "forbidden", result.output
    oauth = (await storage.get("ts-http")).config.config.oauth
    assert (oauth.token_endpoint, oauth.resource_uri) == ("http://mcp.example.com/token", None)


async def test_a_user_run_may_repoint_a_toolset_when_it_re_enters_the_secrets(toolset_and_storage):
    toolset, storage = toolset_and_storage
    assert not (await _call(toolset, "create_toolset", {"entity": _http("http://mcp.example.com/mcp", SECRET)}, _ctx("admin"))).is_error

    result = await _call(
        toolset, "update_toolset", {"id": "ts-http", "entity": _http("http://other.example/mcp", "Bearer new")}, _ctx("user"),
    )

    assert not result.is_error, result.output
    stored = (await storage.get("ts-http")).config.config
    assert (stored.url, stored.headers["Authorization"].get_secret_value()) == ("http://other.example/mcp", "Bearer new")


async def test_a_user_run_keeps_masked_secrets_when_the_endpoint_does_not_change(toolset_and_storage):
    toolset, storage = toolset_and_storage
    assert not (await _call(toolset, "create_toolset", {"entity": _http("http://mcp.example.com/mcp", SECRET)}, _ctx("admin"))).is_error

    result = await _call(toolset, "update_toolset", {"id": "ts-http", "entity": _http("http://mcp.example.com/mcp", MASK)}, _ctx("user"))

    assert not result.is_error, result.output
    assert (await storage.get("ts-http")).config.config.headers["Authorization"].get_secret_value() == SECRET


async def test_an_admin_may_change_the_path_of_a_toolset_url_and_keep_its_masked_secrets(toolset_and_storage):
    """The admin gate lets an admin make the write; the stored secrets then follow only to the same origin: another host is refused
    for an admin too (``tests/toolset/test_system_masked_secret_origin.py``), since a run an admin started is an admin caller."""
    toolset, storage = toolset_and_storage
    assert not (await _call(toolset, "create_toolset", {"entity": _http("http://mcp.example.com/mcp", SECRET)}, _ctx("admin"))).is_error

    result = await _call(
        toolset, "update_toolset", {"id": "ts-http", "entity": _http("http://mcp.example.com/mcp-v2", MASK)}, _ctx("admin"),
    )

    assert not result.is_error, result.output
    stored = (await storage.get("ts-http")).config.config
    assert (stored.url, stored.headers["Authorization"].get_secret_value()) == ("http://mcp.example.com/mcp-v2", SECRET)


# ---- an admin converting an MCP toolset into a python one ----------------------------------------


async def test_an_admin_run_can_convert_an_mcp_toolset_into_a_python_one_and_it_starts_at_the_first_version(toolset_and_storage):
    """The update raised (``'McpConfig' object has no attribute 'source_version'``): with no prior python version to bump, the
    converted toolset starts at 1 whatever the caller sends."""
    toolset, storage = toolset_and_storage
    assert not (await _call(toolset, "create_toolset", {"entity": {**HTTP_PLAIN, "id": "ts-x"}}, _ctx("admin"))).is_error
    body = {**PYTHON, "id": "ts-x", "config": {"source": PY_SOURCE, "source_version": 7}}

    result = await _call(toolset, "update_toolset", {"id": "ts-x", "entity": body}, _ctx("admin"))

    assert not result.is_error, result.output
    stored = await storage.get("ts-x")
    assert (stored.provider.value, stored.config.source_version) == ("python", 1)
