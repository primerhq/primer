"""The runbook pages of the fetched wiki: every page under runbooks/ carries
a runbook block, and the built index's Runbooks block lists them all.

The block's shape is enforced at build time: a malformed block is a
WikiSourceError (primer/knowledge/wiki/pages.py), and an invokes target that
names a missing page, or a page without a block, is one of the build's
(primer/knowledge/wiki/build.py). This test adds what the build does not
check: that every runbook page carries a block at all (index, conventions and
new-functionality apart), that every invoked runbook exists, and that the
generated Runbooks block lists each of them.
"""

from tests.docs._wiki import repo_wiki

PAGES = repo_wiki().pages
"""The built pages of the fetched docs/wiki."""

_RUNBOOKS_DIR = "runbooks/"
_NOT_RUNBOOKS = {"runbooks/index", "runbooks/conventions", "runbooks/new-functionality"}


def _runbook_paths() -> list[str]:
    return sorted(p for p in PAGES if p.startswith(_RUNBOOKS_DIR) and p not in _NOT_RUNBOOKS)


def _runbooks_block() -> str | None:
    """The built index's ## Runbooks section, or None when the index has no block."""
    lines = PAGES["index"].body.splitlines()
    try:
        start = lines.index("## Runbooks")
    except ValueError:
        return None
    stop = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return "\n".join(lines[start:stop])


def test_every_runbook_page_carries_a_runbook_block():
    paths = _runbook_paths()
    assert paths, "no pages under runbooks/"
    missing = [path for path in paths if not PAGES[path].meta.get("runbook")]
    assert not missing, f"no runbook block: {', '.join(missing)}"


def test_every_invoked_runbook_exists():
    missing = [
        f"{path} invokes {target}"
        for path in _runbook_paths()
        for target in (PAGES[path].meta.get("runbook") or {}).get("invokes", [])
        if target not in PAGES
    ]
    assert not missing, ", ".join(missing)


def test_the_runbooks_block_lists_every_runbook():
    block = _runbooks_block()
    assert block is not None, "the built index carries no ## Runbooks block"
    missing = [path for path in _runbook_paths() if f"]({path})" not in block]
    assert not missing, f"not listed in the Runbooks block: {', '.join(missing)}"
