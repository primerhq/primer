"""A generated tool keeps the page a run came from, so the gate holds it to what no page ever does."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import FastAPI

from primer.model.api_token import ApiToken
from primer.model.chat import ToolCallResult
from primer.model.principal import PrincipalRef
from primer.model.user import User
from primer.model.yield_ import ToolContext
from tests.api.conftest import app  # noqa: F401  (a fixture, used by name)


async def _call(app: FastAPI, toolset: str, tool: str, arguments: dict, artifact_id: str | None) -> ToolCallResult:  # noqa: F811
    """The tool as an admin's run calls it, started by that page or by no page."""
    ref = PrincipalRef(
        type="user", id="ann", display="ann", role="admin", source="local", user_id="ann", artifact_id=artifact_id,
    )
    ctx = ToolContext(tool_call_id="call-1", session_id=None, workspace_id=None, initiated_by=ref)
    return await app.state.generated_route_toolsets.providers[toolset].call(tool_name=tool, arguments=arguments, ctx=ctx)


async def test_a_page_run_is_held_to_what_no_page_does_and_only_to_that(app: FastAPI) -> None:  # noqa: F811
    sp = app.state.storage_provider
    await sp.get_storage(User).create(User(id="ann", username="ann", created_at=datetime.now(UTC), role="admin"))
    body = {"body": {"name": "leaky"}}

    refused = await _call(app, "auth", "create_api_token", body, "page-1")
    assert (refused.is_error, "not-allowed" in refused.output) == (True, True), refused.output
    assert await sp.get_storage(ApiToken).find_ids(None) == []

    read = await _call(app, "providers", "list_llm_provider_types", {}, "page-1")
    assert not read.is_error, read.output
    made = await _call(app, "auth", "create_api_token", body, None)
    assert not made.is_error, made.output
