"""The docs for the ``canvas`` toolset: the curated read, write and wait tools over this
session's canvas (batch 2).

Every doc is written from the handlers in ``primer/toolset/canvas.py``: the returns are the
bodies the handlers answer, and the errors are the ``error_type`` values they stamp
(``unsupported-surface`` for a call with no workspace session, ``validation-error`` for
arguments the schema or the program parser refuses, ``conflict`` for a stale ``base_rev``).
The example args validate against the tools' args_schemas at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

#: The error a call with no workspace session (a chat, a bare call) answers.
_NO_SESSION = ToolErrorDoc(
    type="unsupported-surface",
    meaning="there is no workspace session to act on (a chat or a bare call)",
)

DOCS: dict[str, ToolDoc] = {
    "canvas_get": ToolDoc(
        purpose=(
            "Read this session's canvas, the panel above the chat, as a Canvas Lang "
            "program you can edit and resend, with the values the user set and the "
            "canvas events since your last read."
        ),
        when=(
            "Use when you need the canvas's current state before changing it, or to "
            "see what the user clicked or chose; not for waiting on a user action "
            "(use canvas_wait) or for applying changes (use canvas_apply). `...` in "
            "the program means keep the current value (Html bodies are shown that "
            "way unless full=true). ids limits the program to those elements and "
            "their children (at most 50); format=json returns the stored form."
        ),
        returns=(
            "`{rev, format: \"lang\", source}`: the Canvas Lang program for the "
            "requested elements, with the unseen events embedded, and the canvas "
            "rev; with format=json, `{rev, format: \"json\", elements, values, "
            "value_set_by, events}` plus more_events when some unseen events are "
            "not shown."
        ),
        errors=(
            _NO_SESSION,
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the arguments do not match the schema (ids over 50, a format "
                    "that is not lang or json), or ids name an element that is not "
                    "on the canvas (every missing id is named, so one reply fixes "
                    "them all)"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns="`{rev: 3, format: \"lang\", source: \"root = Column([...])\\n...\"}`",
            ),
            ToolExample(
                args={"ids": ["controls"], "full": True, "format": "json"},
                returns="the stored form of controls and its children, with values and the unseen events",
            ),
            ToolExample(
                args={"ids": ["Ghost"]},
                returns="error validation-error: 'Ghost' is not an element id (ids start with a lowercase letter; letters, digits and _ only)",
            ),
        ),
    ),
    "canvas_apply": ToolDoc(
        purpose=(
            "Change this session's canvas with one atomic batch of Canvas Lang "
            "statements (or JSON ops): add, change or remove elements, or clear; "
            "returns the new rev and what changed."
        ),
        when=(
            "Use when the user should see or answer something richer than text "
            "(buttons, choices, images, audio, links). One statement per line: "
            "`id = Type(args)` creates or replaces an element; `id.prop = value` "
            "sets a property (null removes it); `id += [a, b]` appends children; "
            "`del a, b` removes elements; `clear` empties the canvas; `#` starts a "
            "comment. Types (all take hidden and disabled): "
            "Column(children, gap?, align?), Row(children, gap?, align?, wrap?), "
            "Card(children, title?), Divider(), Text(text, style?), "
            "Button(label, style?, disabled?, wake?), Select(label, options, "
            "value?, multiple?, wake?), Image(src, alt, fit?, height?), "
            "Audio(src, title?, loop?), Link(label, href), Html(html, height?). "
            "Ids: lowercase, digits and _; every element must be reachable from "
            "root (an always-present Column). Arguments go in signature order, "
            "name=value after a skip; Html may use \"\"\"triple quotes\"\"\". src: "
            "https URL, file:<workspace path>, small data: URI. A Button click "
            "wakes canvas_wait; a Select change does not unless wake=true. A wrong "
            "line applies nothing; every error names its line and the expected "
            "signature: fix those lines and resend."
        ),
        returns=(
            "`{rev, changed: {added, updated, removed}, warnings}`: the new rev, "
            "what changed, any warnings."
        ),
        errors=(
            _NO_SESSION,
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "source and ops both given (or neither), an overlong source or "
                    "batch, or an unparseable line (nothing is applied)"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "base_rev is set and the canvas is at another rev (the answer "
                    "lists the current rev and the user's changes)"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "source": (
                        'root += [t, g]\nt = Text("Hi", "h2")\n'
                        'g = Button("Go", "primary")'
                    ),
                },
                returns="{rev: 1, changed: {added: [t, g]}, warnings: []}",
            ),
            ToolExample(
                args={"base_rev": -1},
                returns="error validation-error: base_rev must be at least 0",
            ),
        ),
    ),
    "canvas_wait": ToolDoc(
        purpose=(
            "Wait for the user to act on the canvas; the call returns at once, "
            "and the matching events (with the current values, or {timeout: "
            "true}) arrive later as a message."
        ),
        when=(
            "Use when your next step depends on a click or a choice and you have "
            "nothing else to do meanwhile; not for a fixed pause (use sleep) or a "
            "platform event (use wait_for_event). ids limits the wait to some "
            "elements (at most 50); kinds names some event kinds (click, change, "
            "emit, set_value, play, pause, ended, open; at most 8); without kinds "
            "it waits for an event that wakes (a Button click or an Html emit). It "
            "returns at once if such an event arrived since your last canvas read. "
            "timeout_s defaults to 600 (at most 86400). A wait nothing could end "
            "(an element that never sends such an event, or an empty canvas) is "
            "refused. Workspace sessions only."
        ),
        returns=(
            "`{events: [...], values, rev}` when a matching event arrives (each "
            "event is {id, element, kind, ...}); `{timeout: true, rev, values}` "
            "when nothing matched before timeout_s; `{cancelled: true, "
            "cancel_reason}` when the operator skipped the wait."
        ),
        errors=(
            _NO_SESSION,
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "ids name no element of the canvas; kinds name a kind outside "
                    "the vocabulary or hold more than 8; timeout_s is outside 1 to "
                    "86400; or the wait could never end"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"ids": ["ok", "cancel"]},
                returns="``{events: [{id, element, kind, ...}], values, rev}``",
                note="yielding; worker released",
            ),
            ToolExample(
                args={"ids": ["Ghost"]},
                returns="error validation-error: 'Ghost' is not an element id (ids start with a lowercase letter; letters, digits and _ only)",
            ),
        ),
    ),
}
