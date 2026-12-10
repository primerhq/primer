"""Every wiki path the Primer prompt names resolves to a page in the fetched wiki.

The prompt (rewrite spec 4.2) points the agent at the runbook and reference
links of its last part, at the collaboration patterns, and - through the
identity block and the knowledge part - at start-here/user,
start-here/admin and runbooks/diagnose-and-repair. A path with no page
fails, naming it: the prompt must never send the agent to a dead link, and
the paired wiki PR (same branch name) keeps the pages this test resolves.
"""
from __future__ import annotations

import re

from primer.bootstrap.primer_defaults import PRIMER_PROMPT
from tests.docs._wiki import repo_wiki


def _named_paths() -> list[str]:
    """Every wiki path the joined prompt names: the runbooks, start-here and
    toolsets paths, plus the collaboration patterns section."""
    joined = "\n".join(PRIMER_PROMPT)
    paths = re.findall(r"(?:runbooks|start-here|toolsets)/[a-z0-9-]+", joined)
    if re.search(r"\bcollaboration\b", joined):
        paths.append("collaboration")
    return paths


def test_every_wiki_path_in_the_prompt_exists() -> None:
    named = _named_paths()
    # the extraction found something: a prompt that names no path at all is a
    # change to pin, not a pass
    assert named, "the prompt names no wiki path: the extraction or the prompt changed"
    pages = repo_wiki().pages
    missing = sorted({p for p in named if p not in pages})
    assert not missing, f"the prompt names wiki paths with no page in the fetched wiki: {missing}"