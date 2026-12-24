"""A name as long as the file system takes works wherever the server writes a file: the temp file beside it is no longer."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import primer.workspace  # noqa: F401  (ToolCallContext model_rebuild)
from primer.model.workspace import FileMount, LocalTemplateConfig, WorkspaceTemplate
from primer.workspace.local.backend import LocalWorkspaceBackend
from primer.workspace.local.tools import Edit, EditArgs, Write, WriteArgs

async def _was_read_true(path: str) -> bool:
    return True
_NAMES = {"255_bytes": "n" * 255, "80_cjk_characters": "\u6587" * 80}  # 240 bytes, fewer characters than any limit


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(session=SimpleNamespace(was_read=_was_read_true, mark_read=lambda p: None))


@pytest.mark.parametrize("through", ["template_file", "write_file", "write_tool", "edit_tool"])
@pytest.mark.parametrize("name", list(_NAMES.values()), ids=list(_NAMES))
async def test_a_very_long_name_is_written(tmp_path: Path, through: str, name: str) -> None:
    files = [FileMount(path=name, source={"kind": "inline", "content": "new"})] if through == "template_file" else []
    template = WorkspaceTemplate(
        description="long names", provider_id="local-1", backend=LocalTemplateConfig(privileged=True), files=files,
    )
    backend = LocalWorkspaceBackend(root=tmp_path / "workspaces")
    try:
        ws = await backend.create(template, workspace_id="ws-long")
        if through == "write_file":
            await ws.write_file(name, b"new")
        elif through == "write_tool":
            await Write(ws.root).execute(WriteArgs(path=name, content="new"), _ctx())
        elif through == "edit_tool":
            (ws.root / name).write_text("old")
            await Edit(ws.root).execute(EditArgs(path=name, old_string="old", new_string="new"), _ctx())

        assert (ws.root / name).read_text() == "new"
    finally:
        await backend.aclose()
