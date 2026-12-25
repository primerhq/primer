"""Lines of a session's messages.jsonl."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tests._support.fake_workspaces import FakeWorkspaceIO


def record_line(seq, kind, **payload):
    return json.dumps({"seq": seq, "kind": kind, "payload": payload,
                       "created_at": "2026-08-16T00:00:00+00:00"})


def message_line(role, text):
    return json.dumps({"role": role, "parts": [{"type": "text", "text": text}]})


def messages_path(session_id: str) -> str:
    return f".state/sessions/{session_id}/messages.jsonl"


def record_lines(records: list[dict]) -> list[str]:
    return [json.dumps(r) for r in records]


def read_records(io: FakeWorkspaceIO, session_id: str) -> list[dict]:
    return [json.loads(line) for line in io.read_lines(session_id)]
