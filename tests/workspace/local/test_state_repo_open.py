"""The server's git runs on settings of its own, whatever a state repo it finds holds.

The repos here are made with plain git, as a workspace made earlier could have
been left. Every setting planted is first shown to start its program.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from primer.model.except_ import BadRequestError
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.workspace.local.state import LocalStateRepo
from primer.workspace.local.workspace import LocalWorkspace

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the planted programs are shell commands")

_PLAIN_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def _git(repo: Path, *args: str, stdin: str | None = None) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=a", "-c", "user.email=a@b", *args],
        input=stdin, capture_output=True, text=True, env=_PLAIN_ENV, check=False,
    )
    return done.stdout.strip()


def _repo(state: Path, *init: str) -> None:
    state.mkdir(parents=True)
    _git(state, "init", "-q", "--initial-branch=main", *init)
    (state / "f").write_text("one\n")
    _git(state, "add", "f")
    _git(state, "commit", "-qm", "one")


def _program(folder: Path, name: str) -> str:
    """A shell command that leaves ``<folder>/<name>`` behind and passes its input on."""
    script = folder / f"{name}.sh"
    script.write_text(f'#!/bin/sh\ntouch "{folder / name}"\nif [ -f "$1" ]; then cat "$1"; else cat; fi\n')
    script.chmod(0o755)
    return str(script)


def _plant_settings(state: Path, proofs: Path) -> None:
    git_dir = state / ".git"
    (git_dir / "included").write_text(f'[filter "inc"]\n\tclean = {_program(proofs, "included")}\n')
    (git_dir / "config.worktree").write_text(f'[filter "wt"]\n\tclean = {_program(proofs, "worktree")}\n')
    with (git_dir / "config").open("a") as config:
        config.write(
            f'[filter "p"]\n\tclean = {_program(proofs, "filter")}\n'
            f'[diff "t"]\n\ttextconv = {_program(proofs, "textconv")}\n'
            f"[log]\n\tshowSignature = true\n"
            f"[gpg]\n\tprogram = {_program(proofs, 'signature')}\n"
            f"[include]\n\tpath = included\n"
            f"[extensions]\n\tworktreeConfig = true\n"
        )
    (git_dir / "info").mkdir(exist_ok=True)
    (git_dir / "info" / "attributes").write_text("a filter=p\nb filter=inc\nc filter=wt\nf diff=t\n")
    # A commit that says it is signed: showing it asks gpg.program to check.
    signed = (
        f"tree {_git(state, 'rev-parse', 'HEAD^{tree}')}\nparent {_git(state, 'rev-parse', 'HEAD')}\n"
        "author a <a@b> 1700000000 +0000\ncommitter a <a@b> 1700000000 +0000\n"
        "gpgsig -----BEGIN PGP SIGNATURE-----\n \n abc\n -----END PGP SIGNATURE-----\n\nsigned\n"
    )
    sha = _git(state, "hash-object", "-t", "commit", "-w", "--stdin", stdin=signed)
    _git(state, "update-ref", "refs/heads/main", sha)


def _ran(proofs: Path) -> set[str]:
    return {p.name for p in proofs.iterdir() if p.suffix != ".sh"}


async def test_no_setting_of_a_found_repo_starts_a_program(tmp_path) -> None:
    proofs = tmp_path / "proofs"
    proofs.mkdir()
    state = tmp_path / "ws" / ".state"
    _repo(state)
    _plant_settings(state, proofs)
    control = tmp_path / "control"
    shutil.copytree(state, control)
    for name in ("a", "b", "c"):
        (control / name).write_text("x\n")
        _git(control, "add", name)
    _git(control, "log", "-p", "-2")
    assert _ran(proofs) == {"filter", "included", "worktree", "textconv", "signature"}, "the control"
    for name in _ran(proofs):
        (proofs / name).unlink()

    repo = LocalStateRepo(state, workspace_id="ws-1")
    await repo.initialize()
    await repo.commit_arbitrary(summary="more", files={"a": "x\n", "b": "x\n", "c": "x\n", "f": "two\n"})
    log = await repo.history(with_files=True)
    for commit in log:
        await repo.show_commit(commit.sha)
        await repo.read_at(log[0].sha, "f")

    assert _ran(proofs) == set()
    assert not (state / ".git" / "config.worktree").exists()
    assert not (state / ".git" / "info" / "attributes").exists()
    assert len(log) == 3, "the history is kept"


@pytest.mark.parametrize("entry", ["config", "index", "info", "logs", "refs/heads/main", "commondir"])
async def test_a_link_inside_a_found_repo_is_not_followed(tmp_path, entry) -> None:
    state = tmp_path / "ws" / ".state"
    _repo(state)
    outside = tmp_path / "outside"
    outside.mkdir()
    inside = state / ".git" / entry
    target = outside / "target"
    if inside.is_dir():
        shutil.copytree(inside, target)
        shutil.rmtree(inside)
    else:
        target.write_bytes(inside.read_bytes() if inside.exists() else b"../../../outside\n")
        inside.unlink(missing_ok=True)
    inside.symlink_to(target)
    before = _snapshot(outside)

    repo = LocalStateRepo(state, workspace_id="ws-1")
    await repo.initialize()
    await repo.commit_arbitrary(summary="more", files={"f": "two\n", "g": "new\n"})

    assert _snapshot(outside) == before, "something was written outside the workspace"


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("what", ["a-file", "a-link", "state-is-a-link"])
async def test_a_repo_that_is_not_a_real_folder_is_refused(tmp_path, what) -> None:
    state = tmp_path / "ws" / ".state"
    _repo(state)
    elsewhere = tmp_path / "elsewhere"
    if what == "state-is-a-link":
        state.rename(elsewhere)
        state.symlink_to(elsewhere)
    else:
        (state / ".git").rename(elsewhere)
        if what == "a-file":
            (state / ".git").write_text(f"gitdir: {elsewhere}\n")
        else:
            (state / ".git").symlink_to(elsewhere)

    with pytest.raises(BadRequestError, match="real folder"):
        await LocalStateRepo(state, workspace_id="ws-1").initialize()


async def test_the_server_users_own_git_settings_start_nothing(tmp_path, monkeypatch) -> None:
    """A file in the state folder may ask for a filter by name; only the server user's own settings could answer."""
    proofs = tmp_path / "proofs"
    proofs.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(f'[filter "mine"]\n\tclean = {_program(proofs, "users-filter")}\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    state = tmp_path / "ws" / ".state"
    repo = LocalStateRepo(state, workspace_id="ws-1")
    await repo.initialize()
    (state / ".gitattributes").write_text("* filter=mine\n")
    control = tmp_path / "control"
    shutil.copytree(state, control)
    (control / "g").write_text("x\n")
    subprocess.run(["git", "-C", str(control), "add", "g"], env={**os.environ, "HOME": str(home)}, check=True)
    assert _ran(proofs) == {"users-filter"}, "the control"
    (proofs / "users-filter").unlink()

    await repo.commit_arbitrary(summary="more", files={"g": "x\n"})

    assert _ran(proofs) == set()


async def test_the_server_never_uses_the_repo_around_the_state_folder(tmp_path) -> None:
    root = tmp_path / "ws"
    state = root / ".state"
    repo = LocalStateRepo(state, workspace_id="ws-1")
    await repo.initialize()
    shutil.rmtree(state / ".git")
    proofs = tmp_path / "proofs"
    proofs.mkdir()
    _git(root, "init", "-q", "--initial-branch=main")
    with (root / ".git" / "config").open("a") as config:
        config.write(f'[filter "p"]\n\tclean = {_program(proofs, "filter")}\n')
    (root / ".git" / "info" / "attributes").write_text("* filter=p\n")

    with pytest.raises(Exception):  # noqa: B017 - the point is that it fails and starts nothing
        await repo.commit_arbitrary(summary="more", files={"g": "new\n"})

    assert _ran(proofs) == set()


async def test_a_found_repo_keeps_its_object_format(tmp_path) -> None:
    state = tmp_path / "ws" / ".state"
    _repo(state, "--object-format=sha256")
    repo = LocalStateRepo(state, workspace_id="ws-1")

    await repo.initialize()
    sha = await repo.commit_arbitrary(summary="more", files={"g": "new\n"})

    assert len(sha) == 64
    assert len(await repo.history()) == 2


async def test_a_link_in_place_of_the_exclude_file_is_not_written_through(tmp_path) -> None:
    state = tmp_path / "ws" / ".state"
    _repo(state)
    victim = tmp_path / "victim"
    victim.write_text("mine\n")
    exclude = state / ".git" / "info" / "exclude"
    exclude.unlink()
    exclude.symlink_to(victim)

    await LocalStateRepo(state, workspace_id="ws-1").initialize()

    assert victim.read_text() == "mine\n"


async def test_a_state_folder_below_a_link_is_refused(tmp_path) -> None:
    root = (tmp_path / "ws").resolve()
    root.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (root / "meta").symlink_to(tmp_path / "elsewhere")
    template = WorkspaceTemplate(
        description="linked", provider_id="local-1", backend=LocalTemplateConfig(), state_path="meta/.state",
    )

    with pytest.raises(BadRequestError, match="through a link"):
        await LocalWorkspace.open_state(
            workspace_id="ws-1", root=root, template=template, subprocess_timeout_seconds=30.0,
        )

    assert list((tmp_path / "elsewhere").iterdir()) == []


async def test_a_repo_with_an_ordinary_history_opens_commits_and_shows_it(tmp_path) -> None:
    """Packed objects and refs, a tag and a second branch: what a long-lived state repo holds."""
    state = tmp_path / "ws" / ".state"
    first = LocalStateRepo(state, workspace_id="ws-1")
    await first.initialize()
    old = await first.commit_arbitrary(summary="one", files={"notes/a": "one\n"})
    await first.commit_arbitrary(summary="two", files={"notes/a": "two\n"})
    _git(state, "tag", "kept")
    _git(state, "branch", "other")
    _git(state, "gc", "-q")
    assert list((state / ".git" / "objects" / "pack").glob("*.pack")), "nothing was packed"
    assert (state / ".git" / "packed-refs").is_file()

    repo = LocalStateRepo(state, workspace_id="ws-1")
    await repo.initialize()
    new = await repo.commit_arbitrary(summary="three", files={"notes/a": "three\n"})
    log = await repo.history(with_files=True)

    assert [commit.subject for commit in log] == ["three", "two", "one"]
    assert (await repo.show_commit(new))["files"][0]["path"] == "notes/a"
    assert await repo.read_at(old, "notes/a") == b"one\n"
    assert _git(state, "rev-parse", "kept", "other").count("\n") == 1
    assert _git(state, "status", "--porcelain") == ""
    assert "sessions/*/.log.lock" in (state / ".git" / "info" / "exclude").read_text()
