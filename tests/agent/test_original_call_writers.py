"""Every writer of an approval park's ``original_call`` is settled.

The Inbox card's allowlist is stamped into the same metadata as ``original_call`` (``resume_metadata["preview"]``). A
site that writes ``original_call`` and forgets the stamp leaves its card on the default rule (which hides all text), so
every writer must be on this list with its reason:

* ``approval_resume_metadata`` is THE builder: it takes the stamp as a parameter and every gate calls it.
* the graph checkpoint's two blocks rebuild the metadata of a suspended TOOL_CALL node.
* the external-tool park is exempt: it is invocation-scoped, never gated, its park is ``external_call``, and has no
  card.
* the two "show all" routes re-emit a parked call whole in their RESPONSE; they write no park.
* an artifact page's call is decided before anything runs: it is never parked, and only its record is written.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# (file, function) -> why it is settled
SETTLED = {
    ("primer/agent/approval.py", "approval_resume_metadata"): "builder",
    ("primer/graph/_checkpoint.py", "_project_gated_call"): "passes the stamp on (the one projection both the Inbox row and the channel dispatch entry are built with)",
    ("primer/agent/external_tools.py", "call"): "exempt: never an _approval park",
    ("primer/api/routers/workspaces.py", "_pending_item"): "response: the whole call, by design",
    ("primer/api/routers/page_calls.py", "answer_approval"): "exempt: a record of a decided call, never a park",
}


def _writers() -> dict[tuple[str, str], str]:
    found: dict[tuple[str, str], str] = {}
    for path in sorted((ROOT / "primer").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "original_call" not in source:
            continue
        tree = ast.parse(source)
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}

        def function_of(node: ast.AST) -> ast.AST | None:
            while node in parents:
                node = parents[node]
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    return node
            return None

        for node in ast.walk(tree):
            writes = (
                (isinstance(node, ast.Dict) and any(isinstance(k, ast.Constant) and k.value == "original_call" for k in node.keys))
                or (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and isinstance(node.slice, ast.Constant) and node.slice.value == "original_call")
            )
            if not writes:
                continue
            function = function_of(node)
            name = function.name if function is not None else "<module>"
            found[(str(path.relative_to(ROOT)), name)] = ast.get_source_segment(source, function) if function is not None else ""
    return found


def test_every_writer_of_original_call_is_settled() -> None:
    writers = _writers()

    unsettled = sorted(set(writers) - set(SETTLED))
    gone = sorted(set(SETTLED) - set(writers))
    assert not unsettled, f"a new writer of original_call that nobody settled (stamp it or add it to SETTLED with a reason): {unsettled}"
    assert not gone, f"a settled writer is gone; remove it from SETTLED: {gone}"


def test_the_writers_that_must_carry_the_stamp_mention_it() -> None:
    writers = _writers()

    for key, reason in SETTLED.items():
        if reason.startswith(("exempt", "response")):
            continue
        body = writers[key]
        assert '"preview"' in body or "preview=" in body or "preview:" in body, f"{key} writes original_call but never mentions the preview stamp"
