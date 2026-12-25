"""Fixtures shared by the toolset tests."""

from __future__ import annotations

import pytest

from primer.model.yield_ import ToolContext


@pytest.fixture
def ctx() -> ToolContext:
    return ToolContext(tool_call_id="call-1", session_id="s1", workspace_id="ws-1")


@pytest.fixture
def sp(fake_storage_provider):
    return fake_storage_provider
