"""What ``confine`` refuses to build for a service or hidden folders (no sandbox runs here)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

import primer_runtime
from primer.workspace.local import confine as c


@pytest.fixture
def base(tmp_path: Path) -> Path:
    base = tmp_path.resolve()
    for name in ("home/me/code", "runner/workspaces/a", "elsewhere"):
        (base / name).mkdir(parents=True)
    return base


def _policy(base: Path, **extra: object) -> c.ConfinePolicy:
    return c.ConfinePolicy(
        user_home=base / "home" / "me",
        primer_home=base / "home" / "me" / ".primer",
        config_path=None,
        db_file=None,
        loopback_ports=(),
        toolchain_dirs=(),
        toolchain_roots=(),
        level=c.ExecIsolation.SANDBOX_EXEC if sys.platform == "darwin" else c.ExecIsolation.BWRAP,
        **extra,
    )


def _confine(base: Path, policy: c.ConfinePolicy, service: c.ServiceAccess | None = None) -> list[str]:
    root = base / "runner" / "workspaces" / "a"
    return c.confine("true", workspace_root=root, policy=policy, shell=True, service=service)


@pytest.mark.parametrize("opened", ["home/me", "home", "runner", "."])
def test_a_read_root_that_holds_a_closed_folder_is_refused(base: Path, opened: str) -> None:
    policy = _policy(base, hidden_dirs=(base / "runner",))

    with pytest.raises(c.ExecUnavailable, match="would open a folder that must stay closed"):
        _confine(base, policy, c.ServiceAccess(port=4000, read_roots=(base / opened,)))


def test_a_read_root_that_links_to_the_home_is_refused(base: Path) -> None:
    (base / "elsewhere" / "h").symlink_to(base / "home" / "me")

    with pytest.raises(c.ExecUnavailable, match="would open a folder that must stay closed"):
        _confine(base, _policy(base), c.ServiceAccess(port=4000, read_roots=(base / "elsewhere" / "h",)))


def test_a_read_root_that_holds_another_closed_home_is_refused(base: Path) -> None:
    policy = _policy(base, other_homes=(base / "elsewhere",))

    with pytest.raises(c.ExecUnavailable, match="would open a folder that must stay closed"):
        _confine(base, policy, c.ServiceAccess(port=4000, read_roots=(base / "elsewhere",)))


def _in_capitals(folder: Path) -> Path:
    other = folder.with_name(folder.name.upper())
    if not other.exists():
        pytest.skip("names are case sensitive here")
    return other


def test_a_read_root_that_holds_a_closed_folder_in_other_letters_is_refused(base: Path) -> None:
    policy = _policy(base, hidden_dirs=(base / "runner",))
    (base / "code").mkdir()
    _confine(base, policy, c.ServiceAccess(port=4000, read_roots=(_in_capitals(base / "code"),)))  # control

    with pytest.raises(c.ExecUnavailable, match="would open a folder that must stay closed"):
        _confine(base, policy, c.ServiceAccess(port=4000, read_roots=(_in_capitals(base / "runner"),)))


def test_a_hidden_folder_inside_a_workspace_named_in_other_letters_is_refused(base: Path) -> None:
    inner = base / "runner" / "workspaces" / "a" / "inner"
    inner.mkdir()
    policy = _policy(base, hidden_dirs=(_in_capitals(inner.parent) / "inner",))

    with pytest.raises(c.ExecUnavailable, match="lies inside"):
        _confine(base, policy)


@pytest.mark.parametrize("hidden", ["runner/workspaces/a", "runner/workspaces/a/inner"])
def test_a_hidden_folder_inside_the_workspace_is_refused(base: Path, hidden: str) -> None:
    (base / "runner" / "workspaces" / "a" / "inner").mkdir()

    with pytest.raises(c.ExecUnavailable, match="lies inside"):
        _confine(base, _policy(base, hidden_dirs=(base / hidden,)))


def test_a_hidden_folder_that_is_not_there_is_refused(base: Path) -> None:
    with pytest.raises(c.ExecUnavailable, match="is not a folder"):
        _confine(base, _policy(base, hidden_dirs=(base / "gone",)))


@pytest.mark.skipif(sys.platform != "darwin", reason="only the macOS profile writes paths as text")
@pytest.mark.parametrize("name", ['with"quote', "with\\backslash"])
@pytest.mark.parametrize("use", ["hidden", "read_root"])
def test_a_path_a_rule_cannot_hold_is_refused(base: Path, name: str, use: str) -> None:
    (base / name).mkdir()
    policy = _policy(base, hidden_dirs=(base / name,) if use == "hidden" else ())
    service = c.ServiceAccess(port=4000, read_roots=(base / name,)) if use == "read_root" else None

    with pytest.raises(c.ExecUnavailable, match="quote or a backslash"):
        _confine(base, policy, service)


def test_this_pythons_folders_are_what_it_reads() -> None:
    roots = c.own_python_roots()

    assert Path(sys.executable) in roots
    assert Path(sys.prefix) in roots
    assert Path(sys.base_prefix) in roots
    assert Path(primer_runtime.__file__).parents[1] in roots
