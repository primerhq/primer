"""A standard build of primer ships the console and the wiki, or it does not build.

``hatch_build.py`` is run here with a stand-in for hatchling's hook base class (hatchling is a build requirement, not
installed beside the tests), so what is checked is the hook's own decision for a given project tree.
"""

from __future__ import annotations

import importlib.util
import sys
import tomllib
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


class _Interface:
    def __init__(self, root: Path) -> None:
        self.root = str(root)
        forced = {str(root / "docs" / "wiki"): "primer/_docs/wiki", str(root / "web" / "dist"): "primer/_ui_dist"}
        self.build_config = types.SimpleNamespace(
            get_force_include=lambda: forced, target_config={"force-include": dict(forced)}
        )


def _hook(monkeypatch: pytest.MonkeyPatch, root: Path):
    interface = types.ModuleType("hatchling.builders.hooks.plugin.interface")
    interface.BuildHookInterface = _Interface
    monkeypatch.setitem(sys.modules, "hatchling.builders.hooks.plugin.interface", interface)
    spec = importlib.util.spec_from_file_location("primer_hatch_build", ROOT / "hatch_build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.get_build_hook()(root)


def _tree(root: Path, *files: str) -> Path:
    for name in ("docs/wiki/index.md", *files):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x")
    return root


#: What the build of a console holds, as far as the hook looks.
WHOLE = (
    "web/dist/index.html",
    "web/dist/artifact.html",
    "web/dist/live/frame.js",
    "web/dist/live/frame.css",
    "web/dist/assets/index-a1.js",
)


def test_a_standard_build_with_a_built_console_goes_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _tree(tmp_path, *WHOLE)
    _hook(monkeypatch, tmp_path).initialize("standard", {})


@pytest.mark.parametrize(
    "built",
    [(), *(tuple(name for name in WHOLE if name != missing) for missing in WHOLE)],
    ids=["no web/dist", *(f"no {name.removeprefix('web/dist/')}" for name in WHOLE)],
)
def test_a_standard_build_without_a_whole_console_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, built: tuple[str, ...]
) -> None:
    _tree(tmp_path, *built)
    with pytest.raises(RuntimeError, match=r"web/dist.*pnpm build"):
        _hook(monkeypatch, tmp_path).initialize("standard", {})


def test_an_editable_build_needs_neither_node_nor_the_wiki(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build_data: dict = {}
    _hook(monkeypatch, tmp_path).initialize("editable", build_data)
    assert build_data["force_include_editable"] == {}


def test_the_wheel_takes_the_console_and_the_sdist_keeps_what_a_wheel_needs() -> None:
    """Both trees are git-ignored, so the sdist leaves them out unless told otherwise, and no wheel builds from it."""
    targets = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]["build"]["targets"]
    assert targets["wheel"]["force-include"]["web/dist"] == "primer/_ui_dist"
    assert targets["wheel"]["force-include"]["ui/artifacts"] == "primer/_ui/artifacts"
    assert {"/web/dist", "/docs/wiki"} <= set(targets["sdist"]["artifacts"])


def test_the_sdist_leaves_out_what_the_console_build_installs() -> None:
    """Hatchling reads the root .gitignore only, so web/.gitignore does not keep web/node_modules out."""
    targets = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]["build"]["targets"]
    assert "node_modules" in targets["sdist"]["exclude"]
