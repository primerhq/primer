"""Agent runtime - executors, compaction, tool dispatch, streaming taps. Public surface: :class:`ToolExecutionManager`
(central tool dispatcher), :func:`tail_split` (compaction helper), :data:`DEFAULT_COMPACTION_PROMPT` (used when an agent
has no :attr:`Agent.compaction_prompt`), :class:`AgentEventSubscriber` / :class:`Subscription` (streaming-tap
scaffolding), plus :class:`CompactionStrategy` and :class:`WorkspaceAgentExecutor`.
"""

from primer.agent.base import _BaseAgentExecutor
from primer.agent.compaction import (
    DEFAULT_CONTEXT_LIMIT,
    MODEL_CONTEXT_FALLBACK,
    CompactedTurn,
    CompactionStrategy,
    lookup_context_length,
)
from primer.agent.events import (
    AgentEventSubscriber,
    Subscription,
)
from primer.agent.prompts import DEFAULT_COMPACTION_PROMPT
from primer.agent.workspace_executor import WorkspaceAgentExecutor
from primer.agent.tail import tail_split
from primer.agent.tool_manager import (
    WORKSPACE_TOOLSET_ID,
    ToolExecutionManager,
)


__all__ = [
    "AgentEventSubscriber",
    "CompactedTurn",
    "CompactionStrategy",
    "DEFAULT_COMPACTION_PROMPT",
    "DEFAULT_CONTEXT_LIMIT",
    "MODEL_CONTEXT_FALLBACK",
    "Subscription",
    "ToolExecutionManager",
    "WORKSPACE_TOOLSET_ID",
    "WorkspaceAgentExecutor",
    "_BaseAgentExecutor",
    "lookup_context_length",
    "tail_split",
]
