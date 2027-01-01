"""What ``wanted_range`` takes, cuts, and refuses."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from primer.api.stored_file_response import BytesResponse, RangeNotSatisfiable, wanted_range


@pytest.mark.parametrize(
    ("header", "want"),
    [
        (None, None),
        ("items=0-1", None),
        ("bytes=0-1,3-4", None),
        ("bytes=x-1", None),
        ("bytes=" + chr(0x0661) + "-2", None),
        ("bytes=", None),
        ("bytes=-", None),
        ("bytes=4-2", None),
        pytest.param("bytes=" + "9" * 5000 + "-", None, id="a number too long to read"),
        ("bytes=0-9", (0, 10)),
        ("bytes=2-", (2, 10)),
        ("bytes=-3", (7, 10)),
        ("bytes=-30", (0, 10)),
        ("bytes=5-99", (5, 10)),
        ("bytes=9-9", (9, 10)),
    ],
)
def test_wanted_range(header: str | None, want: tuple[int, int] | None) -> None:
    assert wanted_range(header, 10) == want


@pytest.mark.parametrize(("header", "size"), [("bytes=10-", 10), ("bytes=-0", 10), ("bytes=0-", 0), ("bytes=-1", 0)])
def test_wanted_range_refuses(header: str, size: int) -> None:
    with pytest.raises(RangeNotSatisfiable):
        wanted_range(header, size)


def test_wanted_range_of_an_empty_file_without_a_header_is_whole() -> None:
    assert wanted_range(None, 0) is None


@pytest.mark.parametrize(("method", "want"), [("GET", b"abc"), ("HEAD", b"")])
async def test_only_a_get_opens_the_store(method: str, want: bytes) -> None:
    opened, sent = [], []

    @asynccontextmanager
    async def store():
        opened.append(method)

        async def chunks():
            yield b"abc"

        yield chunks()

    async def send(message) -> None:
        sent.append(message)

    response = BytesResponse(store(), status_code=200, headers={"Content-Length": "3"})
    await response({"type": "http", "method": method, "asgi": {"spec_version": "2.4"}}, None, send)

    assert opened == ([method] if want else [])
    assert (b"content-length", b"3") in sent[0]["headers"]
    assert b"".join(m.get("body", b"") for m in sent[1:]) == want
