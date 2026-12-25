"""What the API answers to a request it refuses: the status, the problem type and, where it matters, what it names."""

from __future__ import annotations

import httpx
import pytest

from tests._support.problem_answers import problem

_NOT_FOUND = (404, "/errors/not-found")
_INVALID = (422, "/errors/validation-error")


def _row(row_id: str, method: str, path: str, answer: tuple[int, str], *mentions: str, **request):
    """``mentions``: words the answer's detail or extensions carry."""
    return pytest.param(method, path, request, *answer, mentions, id=row_id)


_ROWS = [
    _row("unknown-agent", "GET", "/v1/agents/no-such-agent", _NOT_FOUND),
    _row("unknown-llm-provider", "GET", "/v1/llm_providers/no-such-provider", _NOT_FOUND),
    _row("singular-collection-path", "GET", "/v1/llm_provider/anything", _NOT_FOUND),
    _row("agents-find-is-an-id-on-get", "GET", "/v1/agents/find", _NOT_FOUND),
    _row("empty-provider-body", "POST", "/v1/llm_providers", _INVALID, json={}),
    _row(
        "xml-body",
        "POST",
        "/v1/llm_providers",
        _INVALID,
        content=b"<?xml version='1.0'?><provider><id>test</id></provider>",
        headers={"content-type": "application/xml"},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path,request_kwargs,status,type_,mentions", _ROWS)
async def test_the_request_is_refused(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    request_kwargs: dict,
    status: int,
    type_: str,
    mentions: tuple[str, ...],
) -> None:
    body = problem(await client.request(method, path, **request_kwargs), status, type_)
    said = f"{body['detail']} {body.get('extensions')}"
    for word in mentions:
        assert word in said, said
