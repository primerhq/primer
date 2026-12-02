"""The ranged-read helper: one text body's line window, and its pattern index.

``ranged_read`` is the shared selection behind ``system__get_document_content`` and its REST
route (and the pattern budget the ``workspace__read`` pattern shares its compile path with);
these tests pin its contract: byte-identical with nothing set, the window's fields with any set,
the pattern's matching lines and their 1-indexed numbers, the 500 cap, and the two user-regex
failures (an invalid pattern and a pattern the guard refuses) as the errors the caller answers
with a bad request.
"""

from __future__ import annotations

import pytest

from primer.common.line_window import RANGED_MATCH_CAP, ranged_read
from primer.common.user_regex import UserRegexError

BODY = "\n".join(f"line {i}" for i in range(1, 11))  # lines 1..10
BODY_CRLF = "a\r\nb\r\nc"


def test_none_set_is_byte_identical_to_the_unranged_body() -> None:
    assert ranged_read(BODY) == {"text": BODY}


def test_offset_only() -> None:
    out = ranged_read(BODY, offset=4)
    assert out["text"] == "\n".join(f"line {i}" for i in range(5, 11))
    assert out["total_lines"] == 10
    assert out["start_line"] == 5
    assert out["end_line"] == 10
    assert out["truncated"] is False


def test_limit_only() -> None:
    out = ranged_read(BODY, limit=3)
    assert out["text"] == "line 1\nline 2\nline 3"
    assert (out["start_line"], out["end_line"]) == (1, 3)
    assert out["truncated"] is True


def test_offset_and_limit_past_the_end() -> None:
    out = ranged_read(BODY, offset=8, limit=100)
    assert out["text"] == "line 9\nline 10"
    assert (out["start_line"], out["end_line"]) == (9, 10)
    assert out["truncated"] is False
    # A window that starts past the last line is empty, and nothing exists after it.
    out = ranged_read(BODY, offset=40)
    assert out["text"] == ""
    assert out["total_lines"] == 10
    assert out["truncated"] is False


def test_pattern_only() -> None:
    out = ranged_read(BODY, pattern="line 1")
    assert out["text"] == "line 1\nline 10"
    assert out["matches"] == [
        {"line": 1, "text": "line 1"},
        {"line": 10, "text": "line 10"},
    ]
    assert (out["start_line"], out["end_line"]) == (1, 10)
    assert out["truncated"] is False


def test_pattern_inside_a_window() -> None:
    # The pattern only reaches the window's lines.
    out = ranged_read(BODY, offset=4, limit=5, pattern="line 7")
    assert out["text"] == "line 7"
    assert out["matches"] == [{"line": 7, "text": "line 7"}]
    assert (out["start_line"], out["end_line"]) == (5, 9)
    assert out["truncated"] is True  # lines exist after the window


def test_pattern_outside_the_window_matches_nothing() -> None:
    # line 1 matches the pattern but is outside the window: nothing is returned for it.
    out = ranged_read(BODY, offset=4, limit=5, pattern="line 1")
    assert out["text"] == ""
    assert out["matches"] == []
    assert out["truncated"] is True  # lines exist after the window


def test_matches_are_1_indexed_document_lines() -> None:
    out = ranged_read("x\ny\nx", offset=2, limit=1, pattern="x")
    assert out["matches"] == [{"line": 3, "text": "x"}]
    assert (out["start_line"], out["end_line"]) == (3, 3)  # the window, 1-indexed


def test_the_match_cap_caps_and_truncates() -> None:
    body = "\n".join("m" * 3 for _ in range(RANGED_MATCH_CAP + 50))
    out = ranged_read(body, pattern="m")
    assert len(out["matches"]) == RANGED_MATCH_CAP
    assert len(out["text"].split("\n")) == RANGED_MATCH_CAP
    assert out["truncated"] is True
    assert out["total_lines"] == RANGED_MATCH_CAP + 50


def test_an_invalid_pattern_is_the_user_regex_error() -> None:
    with pytest.raises(UserRegexError):
        ranged_read(BODY, pattern="a[b")


def test_a_pattern_the_guard_refuses_is_the_user_regex_error() -> None:
    with pytest.raises(UserRegexError):
        ranged_read(BODY, pattern="(?:a{65535}){65535}")


def test_universal_newlines() -> None:
    out = ranged_read(BODY_CRLF, limit=2)
    assert out["text"] == "a\nb"
    assert out["total_lines"] == 3
