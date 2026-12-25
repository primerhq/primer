"""An ERROR record never stores a URL credential.

``messages.jsonl`` is served whole by ``GET /v1/sessions/{sid}/messages`` and read by every console, so any source of an
``Error`` or a graph node's failure text may carry a URL with userinfo or a ``?api_key=`` query. The record writer
redacts URL credentials (``primer.common.log.redact_url_secrets``), whatever produced the event.
"""

from __future__ import annotations

import pytest

from primer.graph.base import _GraphErrorEvent
from primer.model.chat import Error
from primer.session.persistence import _CoalesceState, translate_stream_event

LEAKY = (
    "upstream refused https://svc-user:hunter2pw@gateway.internal/v1/chat?api_key=SKSECRET123456&x=1 (try again) "
    "with Authorization: Bearer sk-bearer-ABCDEFGH12345678 and Authorization: Basic dXNlcjpwYXNzd29yZDEyMzQ="
)


def _assert_clean(text: str) -> None:
    assert "hunter2pw" not in text and "SKSECRET123456" not in text, text
    assert "sk-bearer-ABCDEFGH12345678" not in text and "dXNlcjpwYXNzd29yZDEyMzQ=" not in text, "the Bearer and Basic tokens are masked as well"
    assert "gateway.internal" in text and "try again" in text, "the rest of the message must survive"


@pytest.mark.parametrize("fatal", [True, False])
def test_a_stream_error_event_is_recorded_without_url_credentials(fatal):
    record = translate_stream_event(Error(code="server_error", message=LEAKY, fatal=fatal), _CoalesceState())
    record = record[0] if isinstance(record, list) else record

    _assert_clean(record.payload["message"])
    assert record.payload["code"] == "server_error" and record.payload["fatal"] is fatal


def test_a_graph_nodes_failure_text_is_recorded_without_url_credentials():
    record = translate_stream_event(_GraphErrorEvent(code="node_failed", message=LEAKY, node_id="n1", path=None), _CoalesceState())
    record = record[0] if isinstance(record, list) else record

    _assert_clean(record.payload["message"])


def test_an_error_without_credentials_is_recorded_as_it_was():
    record = translate_stream_event(Error(code="x", message="plain words, a number 12345 and https://example.com/a?b=c", fatal=True), _CoalesceState())
    record = record[0] if isinstance(record, list) else record

    assert record.payload["message"] == "plain words, a number 12345 and https://example.com/a?b=c"
