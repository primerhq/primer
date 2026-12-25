"""The reserved ``workspace_ext`` toolset: yielding, context-heavy tools that exist only inside a workspace session.

An agent may bind it like any toolset, but :meth:`primer.agent.tool_manager.ToolExecutionManager.list_tools` filters its
tools out on a chat. Only the scoped id differs from where each tool came from: event keys, resume hooks and the chat
soft-yield set key on the bare name.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from primer.model.chat import Tool
from primer.toolset._describe import make_tool
from primer.toolset.internal import InternalToolsetProvider, ToolHandler

# Handlers and argument models are the original modules'; only the descriptors live under this toolset id.
from primer.toolset.misc import _SleepArgs, _sleep_handler
from primer.toolset.workspaces import (
    _InvokeGraphArgs,
    _WatchFilesArgs,
    _invoke_graph_handler,
    _watch_files_handler,
)
from primer.toolset.trigger import (
    TOOL_SUBSCRIBE,
    TOOL_SUBSCRIBE_CHANNEL,
    _make_subscribe_channel_handler,
    _make_subscribe_handler,
)


if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider


logger = logging.getLogger(__name__)


WORKSPACE_EXT_TOOLSET_ID = "workspace_ext"


def build_workspace_ext_toolset(
    *,
    storage_provider: "StorageProvider",
    toolset_id: str = WORKSPACE_EXT_TOOLSET_ID,
) -> InternalToolsetProvider:
    """Build the ``workspace_ext`` toolset. Only ``subscribe_to_trigger`` needs ``storage_provider`` (it writes
    the Subscription row).
    """
    registry: dict[str, tuple[Tool, ToolHandler]] = {
        "sleep": (
            make_tool(
                id="sleep",
                toolset_id=toolset_id,
                args_schema=_SleepArgs.model_json_schema(),
                yields=True,
                required_role="user",
            ),
            _sleep_handler,
        ),
        "watch_files": (
            make_tool(
                id="watch_files",
                toolset_id=toolset_id,
                args_schema=_WatchFilesArgs.model_json_schema(),
                yields=True,
                required_role="user",
            ),
            _watch_files_handler,
        ),
        "invoke_graph": (
            make_tool(
                id="invoke_graph",
                toolset_id=toolset_id,
                args_schema=_InvokeGraphArgs.model_json_schema(),
                yields=True,
                required_role="user",
            ),
            _invoke_graph_handler,
        ),
        "subscribe_to_trigger": (
            # Re-home the existing descriptor under the new toolset id; the
            # bare id, args schema, and yield flag are preserved.
            TOOL_SUBSCRIBE.model_copy(update={"toolset_id": toolset_id}),
            _make_subscribe_handler(storage_provider),
        ),
        "subscribe_to_channel_event": (
            # Channel-event variant: parks a workspace session until a
            # matching channel event fires; keep it out of chat context too.
            TOOL_SUBSCRIBE_CHANNEL.model_copy(update={"toolset_id": toolset_id}),
            _make_subscribe_channel_handler(storage_provider),
        ),
    }

    logger.info(
        "workspace_ext toolset assembled with %d tools (id=%s)",
        len(registry),
        toolset_id,
    )
    return InternalToolsetProvider(toolset_id=toolset_id, registry=registry)


__all__ = ["WORKSPACE_EXT_TOOLSET_ID", "build_workspace_ext_toolset"]
