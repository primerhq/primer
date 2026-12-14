"""The Dockerfile copies pyproject's custom hatch build hook before the step that needs it.

pyproject.toml's ``[tool.hatch.build.targets.wheel.hooks.custom]`` table has no ``path`` key, so
hatchling resolves the hook at its own default location, ``hatch_build.py`` at the project root
(``hatch_build.py``'s own docstring). Building the project itself (a ``uv sync`` without
``--no-install-project``) runs hatchling, which loads that file off disk; before this test, the
Dockerfile never copied it onto the image, and the release build died with ``OSError: Build
script does not exist: hatch_build.py``. This is a static check of the Dockerfile text: no image
is built here.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _hatch_hook_path() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    custom = data["tool"]["hatch"]["build"]["targets"]["wheel"]["hooks"]["custom"]
    return custom.get("path", "hatch_build.py")


def _logical_lines(path: Path) -> list[str]:
    """The Dockerfile's instructions, backslash continuations joined, comments and blank lines dropped."""
    lines: list[str] = []
    pending = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not pending and (not stripped or stripped.startswith("#")):
            continue
        if stripped.startswith("#"):
            continue                                   # a comment inside a continued instruction
        pending += (" " if pending else "") + stripped.rstrip("\\").strip()
        if not stripped.endswith("\\"):
            lines.append(pending)
            pending = ""
    return lines


def test_the_build_hook_is_copied_before_the_project_install() -> None:
    hook = _hatch_hook_path()
    lines = _logical_lines(ROOT / "Dockerfile")

    copy_index = next(
        (i for i, line in enumerate(lines) if line.startswith("COPY ") and hook in line.split()), None
    )
    assert copy_index is not None, f"Dockerfile has no COPY naming {hook}"

    install_index = next(
        (
            i for i, line in enumerate(lines)
            if line.startswith("RUN") and "uv sync" in line and "--no-install-project" not in line
        ),
        None,
    )
    assert install_index is not None, "Dockerfile has no uv sync that installs the project itself"
    assert copy_index < install_index, (
        f"{hook} is copied at line {copy_index} but the project install is at line {install_index}: "
        "the hook must land first"
    )


def test_the_helper_reads_the_real_dockerfile() -> None:
    """The check above would pass vacuously on an empty parse; this is the control that it sees the file."""
    lines = _logical_lines(ROOT / "Dockerfile")
    assert any(line.startswith("COPY primer ") for line in lines)
    assert any("uv sync" in line for line in lines)
