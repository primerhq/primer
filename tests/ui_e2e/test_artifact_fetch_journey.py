"""What a page can do with primer.fetch: send a body, read the answer in pieces, and stop."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from playwright.sync_api import Frame, Page

from tests.ui_e2e.test_artifact_permission_journey import _open, _say, publish  # noqa: F401  (publish is a fixture)

_EVERYTHING = [{"kind": "everything"}]


@pytest.fixture
def asked(page: Page, publish: Callable[[list[dict[str, Any]]], str]) -> Frame:  # noqa: F811
    """A page of its own, allowed for everything: one call started, the question said yes to, its answer read."""
    frame, _ = _open(page, publish, _EVERYTHING)
    frame.evaluate("() => { window.first = primer.fetch('/v1/agents'); }")
    _say(page, "Allow")
    assert frame.evaluate("() => window.first.then((r) => r.status)") == 200
    return frame


def test_it_sends_json_and_gets_the_answer(asked: Frame) -> None:
    """A POST body crosses to the API, and the answer reads back as JSON."""
    went = asked.evaluate(
        """async () => {
            const r = await primer.fetch("/v1/collections/find", {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({page: {kind: "offset", offset: 0, length: 5}}),
            });
            return [r.status, r.headers.get("content-type"), Array.isArray((await r.json()).items)];
        }"""
    )
    assert went == [200, "application/json", True]


def test_it_reads_an_answer_in_pieces(asked: Frame) -> None:
    """The answer of one call arrives as pieces, and what the pieces add up to is the whole answer."""
    went = asked.evaluate(
        """async () => {
            const r = await primer.fetch("/v1/tools");
            const reader = r.body.getReader();
            let total = 0;
            for (;;) {
                const { done, value } = await reader.read();
                if (done) break;
                total += value.length;
            }
            return [r.status, total];
        }"""
    )
    whole = asked.evaluate(
        "async () => (await (await primer.fetch('/v1/tools')).arrayBuffer()).byteLength"
    )
    assert went == [200, whole]
    assert whole > 0


def test_an_aborted_call_ends_as_fetch_does(asked: Frame) -> None:
    """A call stopped by its signal ends as fetch does, with an AbortError, and so does one started already stopped."""
    went = asked.evaluate(
        """async () => {
            const stop = new AbortController();
            const call = primer.fetch("/v1/agents", {signal: stop.signal});
            stop.abort();
            return call.then(() => "went through", (error) => error.name);
        }"""
    )
    assert went == "AbortError"

    before = asked.evaluate(
        """() => primer.fetch("/v1/agents", {signal: AbortSignal.abort()})
            .then(() => "went through", (error) => error.name)"""
    )
    assert before == "AbortError"


def test_a_form_is_sent_with_its_own_boundary(asked: Frame) -> None:
    """A form body crosses with its own multipart boundary; the route wants JSON, so it answers 422, but primer answered."""
    went = asked.evaluate(
        """async () => {
            const form = new FormData();
            form.append("a", "1");
            return (await primer.fetch("/v1/collections", {method: "POST", body: form})).status;
        }"""
    )
    assert went == 422
