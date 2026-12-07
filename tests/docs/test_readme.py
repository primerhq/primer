"""The README is the repo's public face and the PyPI long description.

It pins spec 4.3 and the global constraints for public copy: the
category line and the pitch verbatim, the CI and release badges only,
the site link, every image on an absolute raw URL (PyPI renders them)
and the 150 line budget, because the depth lives in the docs. The six
image files (the two story GIFs and the four pillar screenshots) live
under docs/assets, and the image-exists test keeps them there.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.docs.test_retired_vocabulary import RETIRED as RETIRED_PATTERNS

ROOT = Path(__file__).resolve().parents[2]
README = (ROOT / "README.md").read_text(encoding="utf-8")
RAW = "https://raw.githubusercontent.com/primerhq/primer/main/"

CATEGORY_LINE = "The self-hosted operating system for AI agents."
PITCH = (
    "For long-horizon, always-on work. Agents run as sessions in real "
    "workspaces, wait on people and events, and pick up where they left "
    "off, for hours, days or indefinitely. On the models you choose, on "
    "your own machines."
)

# The retired terms the Global Constraints name for new copy, beyond the
# RETIRED_PATTERNS regexes the doc suite already carries.
RETIRED = (
    "chats",
    "chat page",
    "control plane",
    "v2.0.0",
    "classic console",
    "mid-revamp",
    "fleets of small",
)


def test_every_readme_image_exists_in_the_tree():
    for path in re.findall(re.escape(RAW) + r"([^\s\"')]+)", README):
        assert (ROOT / path).is_file(), path


def test_readme_opens_with_the_category_line_and_pitch():
    assert CATEGORY_LINE in README
    assert PITCH in README


def test_readme_has_no_retired_terms_or_dashes():
    low = README.lower()
    assert not [t for t in RETIRED if t in low]
    for pattern in RETIRED_PATTERNS:
        assert not re.search(pattern, README), pattern
    assert "\u2014" not in README and "\u2013" not in README


def test_readme_badges_are_ci_and_release_only():
    assert len(re.findall(r"img\.shields\.io", README)) == 2


def test_readme_stays_short_and_links_the_site():
    assert len(README.splitlines()) <= 150 and "https://primerhq.github.io" in README


def test_readme_images_are_absolute_for_pypi():
    assert not re.findall(r"!\[[^\]]*\]\((?!https://)", README)
