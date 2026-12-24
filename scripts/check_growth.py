"""Three counts over the backend that may only go down (the lint job runs this).

Over a limit: remove something. Under a limit: lower the number in ``LIMITS`` in the same pull request.
"""

import ast
import io
import re
import sys
import tokenize
from pathlib import Path

ROOTS = ("primer", "runtime/primer_runtime")
LONG_FUNCTION = 200
LONG_FILE = 800
LIMITS = {
    "comment lines that name a ticket, review, plan step or pull request": 1983,
    f"functions over {LONG_FUNCTION} lines": 59,
    f"files over {LONG_FILE} lines": 84,
}

HISTORY = re.compile(
    r"\b01a[0-9a-f]{5}"
    r"|\breview (?:fix|finding|round|20\d\d)"
    r"|\b(?:task|wave|slice) [A-Z]?\d"
    r"|\b(?:phase|stage) [A-Z]?\d(?![\d.]*:)"  # "Phase 2:" labels a step of the code below it
    r"|\bspec (?:section|\d)|§"
    r"|\b(?:PR|pull request) #?\d{3,}|\(#\d{3,}\)",
    re.IGNORECASE,
)


def text_lines(source: str, tree: ast.AST) -> list[str]:
    """Every comment line and every docstring line."""
    lines = [t.string for t in tokenize.generate_tokens(io.StringIO(source).readline) if t.type == tokenize.COMMENT]
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            lines += (ast.get_docstring(node, clean=False) or "").splitlines()
    return lines


def count(root: Path) -> dict[str, int]:
    history = functions = files = 0
    for base in ROOTS:
        for path in sorted((root / base).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
            history += sum("RFC" not in line and bool(HISTORY.search(line)) for line in text_lines(source, tree))
            functions += sum(
                isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.end_lineno - n.lineno + 1 > LONG_FUNCTION
                for n in ast.walk(tree)
            )
            files += source.count("\n") > LONG_FILE
    return dict(zip(LIMITS, (history, functions, files), strict=True))


def main(root: Path = Path(__file__).resolve().parent.parent) -> int:
    failed = 0
    for what, now in count(root).items():
        limit = LIMITS[what]
        note = "" if now == limit else f"  <- lower the limit to {now}" if now < limit else "  <- TOO MANY"
        failed += now > limit
        print(f"{now:6} of {limit:6}  {what}{note}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
