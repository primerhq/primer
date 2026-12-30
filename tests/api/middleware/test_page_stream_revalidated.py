"""What a page's pass opened may stream for hours: it ends when the viewer takes the permission back."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from starlette.responses import StreamingResponse

from primer.model.page_artifact import NeedEverything
from tests.api.middleware.test_open_connections_revalidated import INTERVAL, _Http, _probe_stream, _until
from tests.api.test_artifact_gate import People, _allowed_pass, app, people  # noqa: F401  (fixtures are used by name)


@pytest.fixture
def streaming(app):  # noqa: F811
    """The artifact-gate test app with a probe stream route and a short revalidation interval."""
    app.state.config.auth.revalidate_interval_s = INTERVAL

    async def stream():
        return StreamingResponse(_probe_stream(), media_type="text/event-stream")

    app.add_api_route("/v1/_probe/stream", stream, methods=["GET"], tags=["health"])
    app.openapi_schema = None
    app.openapi()       # made here and not by the first request, which would start seconds later
    return app


async def test_an_open_stream_of_a_page_ends_when_the_permission_is_taken_back(streaming: FastAPI, people: People) -> None:  # noqa: F811
    page, token = await _allowed_pass(streaming, people.bob, NeedEverything())
    async with _Http(streaming, "/v1/_probe/stream", [(b"authorization", f"Bearer {token}".encode())]) as opened:
        assert opened.status == 200
        assert await _until(lambda: opened.chunks > 3)
        assert not opened.task.done()
        taken = await people.bob.delete(f"/a/_permission/{page.id}")
        assert taken.status_code == 204
        assert await opened.ended_within()


async def test_an_open_stream_of_a_page_goes_on_while_it_is_allowed(streaming: FastAPI, people: People) -> None:  # noqa: F811
    _, token = await _allowed_pass(streaming, people.bob, NeedEverything())
    async with _Http(streaming, "/v1/_probe/stream", [(b"authorization", f"Bearer {token}".encode())]) as opened:
        assert opened.status == 200
        assert await _until(lambda: opened.chunks > 3)
        seen = opened.chunks
        assert await _until(lambda: opened.chunks > seen + 40)
        assert not opened.task.done()
