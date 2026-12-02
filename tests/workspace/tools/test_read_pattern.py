"""``read``'s ``pattern``: only the window's matching lines, still numbered.

The pattern is the user's: checked and compiled through
:mod:`primer.common.user_regex` before any file reading, and matched on the window's lines under
one time budget per call, the way ``grep`` does. With no pattern the tool is exactly what it was
(numbered window lines, the same ``truncated`` meaning); with a pattern the output holds only the
window's matching lines (the window still costs its file lines), the same ``%6d->line`` numbering,
and ``truncated`` when the pattern left any file line out.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from primer.model.except_ import BadRequestError

import primer.workspace  # noqa: F401  (ToolCallContext model_rebuild)
from primer.workspace.local.tools import Read, ReadArgs
from primer.workspace.sandbox.fake import FakeSandbox
from primer.workspace.sandbox.tools.read import SandboxRead


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(session=SimpleNamespace(mark_read=lambda p: None))


BODY = "alpha\nbeta\ngamma\nalpha\nepsilon\nbeta"


async def test_no_pattern_is_unchanged(tmp_path: Path) -> None:
    tmp_path.joinpath("f.txt").write_text(BODY)
    result = await Read(tmp_path).execute(ReadArgs(path="f.txt"), _ctx())
    assert result.output == "\n".join(
        f"{i:>6}\u2192{line}" for i, line in enumerate(BODY.split("\n"), start=1)
    )
    assert result.truncated is False


async def test_pattern_keeps_only_the_window_matching_lines_still_numbered(tmp_path: Path) -> None:
    tmp_path.joinpath("f.txt").write_text(BODY)
    result = await Read(tmp_path).execute(ReadArgs(path="f.txt", pattern="alpha"), _ctx())
    assert result.output == f"{1:>6}\u2192alpha\n{4:>6}\u2192alpha"
    assert result.truncated is True  # the pattern left the other lines out


async def test_pattern_only_reaches_the_window(tmp_path: Path) -> None:
    """The window is [offset, offset+limit) file lines: a match outside it is not returned."""
    tmp_path.joinpath("f.txt").write_text(BODY)
    # Window lines 3-4 (gamma, alpha): line 1's alpha is outside it.
    result = await Read(tmp_path).execute(
        ReadArgs(path="f.txt", offset=2, limit=2, pattern="alpha"), _ctx()
    )
    assert result.output == f"{4:>6}\u2192alpha"
    assert result.truncated is True


async def test_pattern_match_none_in_the_window_returns_empty_and_truncated(tmp_path: Path) -> None:
    tmp_path.joinpath("f.txt").write_text(BODY)
    # Window is line 1 (alpha); gamma only matches line 3, outside the window.
    result = await Read(tmp_path).execute(
        ReadArgs(path="f.txt", offset=0, limit=1, pattern="gamma"), _ctx()
    )
    assert result.output == ""
    assert result.truncated is True


async def test_every_line_matches_and_the_window_covers_the_file_is_not_truncated(tmp_path: Path) -> None:
    tmp_path.joinpath("f.txt").write_text("x1\nx2")
    result = await Read(tmp_path).execute(ReadArgs(path="f.txt", pattern="x"), _ctx())
    assert result.output == f"{1:>6}\u2192x1\n{2:>6}\u2192x2"
    assert result.truncated is False


async def test_an_invalid_pattern_is_a_bad_request_naming_it(tmp_path: Path) -> None:
    tmp_path.joinpath("f.txt").write_text(BODY)
    with pytest.raises(BadRequestError, match="invalid regex"):
        await Read(tmp_path).execute(ReadArgs(path="f.txt", pattern="a[b"), _ctx())


async def test_a_pattern_the_guard_refuses_is_a_bad_request(tmp_path: Path) -> None:
    tmp_path.joinpath("f.txt").write_text(BODY)
    with pytest.raises(BadRequestError):
        await Read(tmp_path).execute(ReadArgs(path="f.txt", pattern="(?:a{65535}){65535}"), _ctx())


async def test_a_pattern_does_not_reach_a_binary_file(tmp_path: Path) -> None:
    """The binary sniff fires first: the summary, not a pattern error."""
    tmp_path.joinpath("f.bin").write_bytes(b"\x00" * 16)
    result = await Read(tmp_path).execute(ReadArgs(path="f.bin", pattern="alpha"), _ctx())
    assert result.output.startswith("<binary file:")
    assert result.truncated is True


async def _sandbox(tmp_path: Path, name: str, body: str) -> SandboxRead:
    (tmp_path / name).write_text(body)
    sb = FakeSandbox(root=tmp_path)
    await sb.write_file(f"/workspace/{name}", body.encode())
    return SandboxRead(sb, workspace_root="/workspace")


async def test_sandbox_pattern_matches_the_local_read(tmp_path: Path) -> None:
    """The sandbox backend serves the pattern exactly as the local one: same
    filtered output, numbering and truncated flag (the drift guard covers the
    description; this covers the behaviour)."""
    for args in (
        dict(pattern="alpha"),
        dict(offset=2, limit=2, pattern="alpha"),
        dict(offset=0, limit=1, pattern="gamma"),
        dict(pattern="beta", offset=1),
    ):
        tmp_path.joinpath("f.txt").write_text(BODY)
        local = await Read(tmp_path).execute(ReadArgs(path="f.txt", **args), _ctx())
        sb = await _sandbox(tmp_path, "f.txt", BODY)
        result = await sb.execute(ReadArgs(path="f.txt", **args), _ctx())
        assert result.output == local.output, args
        assert result.truncated is local.truncated, args


async def test_sandbox_pattern_match_none_returns_empty_and_truncated(tmp_path: Path) -> None:
    """Window is line 1 (gamma); the pattern matches only line 2, outside it."""
    sb = await _sandbox(tmp_path, "g.txt", "gamma\ndelta")
    result = await sb.execute(
        ReadArgs(path="g.txt", offset=0, limit=1, pattern="delta"), _ctx()
    )
    assert result.output == ""
    assert result.truncated is True


async def test_sandbox_invalid_and_refused_patterns_are_bad_requests(tmp_path: Path) -> None:
    sb = await _sandbox(tmp_path, "f.txt", BODY)
    with pytest.raises(BadRequestError, match="invalid regex"):
        await sb.execute(ReadArgs(path="f.txt", pattern="a[b"), _ctx())
    with pytest.raises(BadRequestError):
        await sb.execute(ReadArgs(path="f.txt", pattern="(?:a{65535}){65535}"), _ctx())


async def test_sandbox_pattern_does_not_reach_a_binary_file(tmp_path: Path) -> None:
    (tmp_path / "f.bin").write_bytes(b"\x00" * 16)
    sb = FakeSandbox(root=tmp_path)
    await sb.write_file("/workspace/f.bin", b"\x00" * 16)
    result = await SandboxRead(sb, workspace_root="/workspace").execute(
        ReadArgs(path="f.bin", pattern="alpha"), _ctx()
    )
    assert result.output.startswith("<binary file:")
    assert result.truncated is True
