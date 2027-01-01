"""The default workspace image is the runtime image of this release, and the release tool moves its tag.

``[tool.semantic_release] version_variables`` in pyproject.toml names what the release commit rewrites. An entry that matches
nothing leaves the default on an old release; one that matches the wrong line rewrites something else. ``_pattern`` is the one
python-semantic-release 10.7.0 builds for a ``path:variable`` entry (``version/declarations/pattern.py``); the release
workflow runs that version.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from primer.model.workspace import BROWSER_RUNTIME_IMAGE, DOCKER_RUNTIME_IMAGE

ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
VERSION = PYPROJECT["project"]["version"]
REPOSITORY = "ghcr.io/primerhq/primer-runtime"

# What each entry rewrites, as the line reads with the version this tree has.
EXPECTED = {
    f"primer/model/workspace.py:{REPOSITORY}": [f'DOCKER_RUNTIME_IMAGE = "{REPOSITORY}:{VERSION}"'],
    f"primer/model/workspace.py:{REPOSITORY}-browser": [f'BROWSER_RUNTIME_IMAGE = "{REPOSITORY}-browser:{VERSION}"'],
    f"web/src/api/schema.d.ts:{REPOSITORY}": [f"* @default {REPOSITORY}:{VERSION}"],
}

_PRE_ID = r"(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
_SEMVER = (
    r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    rf"(?:-{_PRE_ID}(?:\.{_PRE_ID})*)?"
    r"(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?"
)


def _pattern(variable: str) -> re.Pattern[str]:
    return re.compile(
        rf"""(?x)(?P<quote1>['"])?(?<![\w.-]){re.escape(variable)}(?P=quote1)?"""
        r"(?:\s{0,8}:\s{0,8}[^\s=:][^=:=]{0,100})?"
        r"\s{0,8}(:=|==|[:=@ ])\s{0,8}"
        rf"""(?P<quote2>['"])?(?P<version>{_SEMVER})(?P=quote2)?""",
        re.MULTILINE,
    )


def _stamp(match: re.Match[str], version: str) -> str:
    text = match.string
    return text[match.start() : match.start("version")] + version + text[match.end("version") : match.end()]


def test_the_default_image_is_the_runtime_image_of_this_version() -> None:
    assert DOCKER_RUNTIME_IMAGE == f"{REPOSITORY}:{VERSION}"
    assert BROWSER_RUNTIME_IMAGE == f"{REPOSITORY}-browser:{VERSION}"


def test_the_release_workflow_runs_the_version_the_pattern_was_read_from() -> None:
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    assert "python-semantic-release/python-semantic-release@v10.7.0" in workflow


def test_every_entry_is_checked_here() -> None:
    release = PYPROJECT["tool"]["semantic_release"]
    assert sorted(release["version_variables"]) == sorted(EXPECTED)
    assert release["version_toml"] == ["pyproject.toml:project.version", "runtime/pyproject.toml:project.version"]


@pytest.mark.parametrize("entry", sorted(EXPECTED))
def test_the_release_rewrites_exactly_the_lines_that_name_the_default(entry: str) -> None:
    path, variable = entry.split(":", 1)
    before = (ROOT / path).read_text()

    after = _pattern(variable).sub(lambda match: _stamp(match, "99.0.0"), before)

    changed = [new.strip() for old, new in zip(before.splitlines(), after.splitlines(), strict=True) if old != new]
    assert changed == [line.replace(VERSION, "99.0.0") for line in EXPECTED[entry]]
    assert f"{variable}:{VERSION}" not in after, "no other line names this version's image"
