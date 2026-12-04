"""The docs for the ``misc`` toolset: the pilot that proves the layout (Task 0).

All five misc tools are documented here (``calculate``, ``get_datetime``,
``hash``, ``inform_user``, ``uuid_v4``); ``sleep`` is a ``workspace_ext``
tool, not a misc tool, and joins with its own batch.
Each doc is written from the handler (``primer/toolset/misc.py``): the
returns and the error types are what the handler really answers, and the
example args validate against the tool's args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "calculate": ToolDoc(
        purpose=(
            "Evaluate an arithmetic expression safely: +, -, *, /, //, %, **, "
            "parentheses, unary +/-, the math functions abs, round, min, max, "
            "pow, sqrt, log, log2, log10, exp, sin, cos, tan, asin, acos, "
            "atan, floor and ceil, and the constants pi, e and tau."
        ),
        when=(
            "Use when you need correct arithmetic instead of computing by "
            "hand. It is not a Python eval: no attribute access, no "
            "subscripts, no comprehensions, no string operations."
        ),
        returns=(
            "`{expression, result}`: the expression as given and its numeric "
            "result."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the expression argument is missing or over 1024 characters",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the expression does not parse, or names a function or "
                    "constant outside the allowlist, or yields a non-finite "
                    "or over-large result"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"expression": "(100 - 32) * 5 / 9"},
                returns='{"expression":"(100 - 32) * 5 / 9","result":37.77777777777778}',
            ),
            ToolExample(
                args={"expression": "2 +"},
                returns="error bad-request: syntax error in expression",
            ),
        ),
    ),
    "get_datetime": ToolDoc(
        purpose=(
            "Return the current date and time as ISO 8601 with the Unix "
            "epoch, in the requested timezone."
        ),
        when=(
            "Use when you need the real current time; do not estimate it or "
            "reuse a time from earlier in the conversation."
        ),
        returns=(
            "`{datetime, timezone, unix}`: the ISO 8601 string, the IANA "
            "name in effect (UTC when none is given), and the Unix epoch "
            "seconds."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the timezone argument is not a string",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="the timezone name is not a known IANA zone",
            ),
        ),
        examples=(
            ToolExample(
                args={"timezone": "America/New_York"},
                returns=(
                    '{"datetime":"2026-12-03T09:00:00-05:00","timezone":"America/New_York","unix":1796306400.0}'
                ),
            ),
            ToolExample(
                args={"timezone": "Mars/Olympus_Mons"},
                returns="error bad-request: unknown timezone",
            ),
        ),
    ),
    "hash": ToolDoc(
        purpose=(
            "Compute the hex digest of a string under sha256 (default), "
            "sha1, or md5."
        ),
        when=(
            "Use when you need content addressing or a dedup check. Use "
            "sha256 for addressing; sha1 and md5 exist only for interop "
            "with legacy systems and are not cryptographically safe."
        ),
        returns=(
            "`{algorithm, hex_digest}`: the algorithm used and the "
            "lowercase hex digest of the UTF-8 encoded input."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the input is missing, or the algorithm is not one of "
                    "sha256, sha1 or md5"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"input": "primer tool docs"},
                returns=(
                    '{"algorithm":"sha256","hex_digest":"f5fc4c00d70129b5c7541eccedb6e26d56f4a887ade0458a073df083fee7166c"}'
                ),
            ),
            ToolExample(
                args={"input": "primer tool docs", "algorithm": "sha512"},
                returns="error validation-error: the algorithm must be sha256, sha1 or md5",
            ),
        ),
    ),
    "inform_user": ToolDoc(
        purpose=(
            "Send the human operator a one-way status message (a progress "
            "note, a heads-up) and keep going; it does not wait for a "
            "reply."
        ),
        when=(
            "Use when you want to keep the operator informed mid-task "
            "without blocking; when you need an answer or a decision, use "
            "the ask_user tool instead."
        ),
        returns=(
            "`{delivered_to: <int>}`: how many attached clients received "
            "the message; 0 when nothing is attached, which is still a "
            "success."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the message is missing or over 8000 characters",
            ),
        ),
        examples=(
            ToolExample(
                args={"message": "Migration started; first of three tables done."},
                returns='{"delivered_to": 1}',
            ),
            ToolExample(
                args={"message": ""},
                returns="error validation-error: the message must not be empty",
            ),
        ),
    ),
    "uuid_v4": ToolDoc(
        purpose=(
            "Generate one or more random UUIDv4 identifiers from the OS "
            "CSPRNG."
        ),
        when=(
            "Use when you need a fresh stable identifier (an entity id, a "
            "conversation tag, a dedup key). Do not invent identifiers "
            "yourself: LLM-generated random strings are low entropy."
        ),
        returns=(
            "`{uuids: [...]}`: the generated UUIDv4 strings, in request "
            "order."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="count is outside 1 to 100",
            ),
        ),
        examples=(
            ToolExample(
                args={"count": 2},
                returns=(
                    '{"uuids":["9b2f4c7e-1a3d-4e5f-8b6a-2c4d6e8f0a1b","c7e9a3b5-4f6d-4a8c-b0e2-9d1f3a5b7c9e"]}'
                ),
            ),
            ToolExample(
                args={"count": 0},
                returns="error validation-error: count must be between 1 and 100",
            ),
        ),
    ),
}
