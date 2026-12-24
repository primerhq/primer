"""The server's own file operations refuse the state and tmp trees by any name that reaches them."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from primer.model.except_ import BadRequestError
from primer.model.workspace import LocalTemplateConfig, WorkspaceTemplate
from primer.workspace.local.backend import LocalWorkspaceBackend
from primer.workspace.local.tools.edit import Edit
from primer.workspace.local.tools.write import Write
from primer.workspace.local.workspace import LocalWorkspace


def _template(state_path: str = ".state") -> WorkspaceTemplate:
    return WorkspaceTemplate(
        description="reserved probe", provider_id="local-1", backend=LocalTemplateConfig(), state_path=state_path,
    )


async def _workspace(tmp_path: Path, **template) -> LocalWorkspace:
    backend = LocalWorkspaceBackend(tmp_path / "workspaces")
    return await backend.create(_template(**template), workspace_id="ws-1")


def _skip_unless_case_insensitive(folder: Path) -> None:
    (folder / "case-probe").touch()
    if not (folder / "CASE-PROBE").exists():
        pytest.skip("another case names another folder on this disk")


def _state_of(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for tree in (".state", ".tmp", "meta") for p in sorted((root / tree).rglob("*")) if p.is_file()
    }


@pytest.mark.parametrize("path", [".STATE/.git/config", ".State/note", ".TMP/note"])
async def test_the_file_api_refuses_another_case(tmp_path, path) -> None:
    _skip_unless_case_insensitive(tmp_path)
    ws = await _workspace(tmp_path)
    (ws.root / "mine").write_text("mine\n")
    before = _state_of(ws.root)
    top = path.split("/")[0]

    for attempt in (
        lambda: ws.write_file(path, b"theirs\n"),
        lambda: ws.make_dir(f"{top}/new"),
        lambda: ws.delete_file(top, recursive=True),
        lambda: ws.move_file(top, "aside"),
        lambda: ws.move_file("mine", f"{top}/new"),
    ):
        with pytest.raises(BadRequestError, match="reserved tree"):
            await attempt()
    assert ws.reserved_tree_of(path) is not None, "a read of it is admin only"
    assert _state_of(ws.root) == before


@pytest.mark.parametrize("call", ["delete", "move"])
async def test_the_folder_holding_the_state_tree_stays(tmp_path, call) -> None:
    ws = await _workspace(tmp_path, state_path="meta/.state")
    before = _state_of(ws.root)

    with pytest.raises(BadRequestError, match="reserved tree"):
        await (ws.delete_file("meta", recursive=True) if call == "delete" else ws.move_file("meta", "aside"))

    assert _state_of(ws.root) == before


class _Session:
    async def was_read(self, path: str) -> bool:
        return True

    def mark_read(self, path: str) -> None:
        return None


def _ctx():
    from primer.workspace.tool import ToolCallContext

    return ToolCallContext.model_construct(
        workspace_id="ws-1", session_id="s-1", agent_id="a-1", call_id="c-1", abort=asyncio.Event(), session=_Session(),
    )


@pytest.mark.parametrize("tool", [Write, Edit])
@pytest.mark.parametrize("path", [".state/.git/config", ".STATE/.Git/config", "seen/.git/config", "cfg"])
async def test_the_file_tools_refuse_the_state_repo_by_any_name(tmp_path, tool, path) -> None:
    if path.isupper() or ".STATE" in path:
        _skip_unless_case_insensitive(tmp_path)
    ws = await _workspace(tmp_path)
    (ws.root / "seen").symlink_to(".state")
    (ws.root / "cfg").symlink_to(".state/.git/config")
    made = next(t for t in ws.get_tools() if isinstance(t, tool))
    args = (
        made.parameters()(path=path, content="theirs\n", force=True) if tool is Write
        else made.parameters()(path=path, old_string="bare", new_string="theirs")
    )
    before = _state_of(ws.root)

    with pytest.raises(BadRequestError, match="git directory"):
        await made.execute(args, _ctx())

    assert _state_of(ws.root) == before
