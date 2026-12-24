"""Concrete :class:`AgentSession` for the Workspace abstraction.

One execution of one agent on one workspace. Holds the per-session
state handle, mediates writes to the shared :class:`StateRepo` and the
shared :class:`TruncationStore`, validates lifecycle transitions, and
exposes the user-facing surface (``append_instruction`` /
``request_end``) plus the runtime-facing surface (``commit_state`` / ``cache_output`` /
``set_status`` / ``take_pending_messages``).

Use :meth:`AgentSession.start` to allocate a fresh slot; the workspace
calls this from its ``start_session()`` method. A session created on one
process can be re-attached on another by reconstructing it from its
persisted on-disk slot (session.json + agent.json) via the constructor;
``LocalWorkspace.get_session`` does this so a worker process can run a
session the API process allocated.

See ``docs/superpowers/specs/2026-05-02-workspace-design.md`` (the
"AgentSession" section + "Session lifecycle" section) for the full
design.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Iterable
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal, NamedTuple

from pydantic import TypeAdapter

from primer.model.chat import CompactionSummary, Message, Part, TextPart
from primer.model.except_ import ConflictError
from primer.model.workspace_session import (
    AgentBinding,
    Instruction,
    SessionInfo,
    SessionMessageKind,
    SessionStatus,
    WaitingState,
)


from primer.workspace.segments import LOG_NAME

if TYPE_CHECKING:
    from primer.int.state_repo import LogRewrite
    from primer.model.workspace import Op
    from primer.workspace.message_log import LogView
    from primer.workspace.local.cache import LocalTruncationStore
    from primer.workspace.local.state import LocalStateRepo
    from primer.workspace.tool import WorkspaceTool


logger = logging.getLogger(__name__)


# Used by both ``waiting_state()`` and ``set_status()`` for round-tripping
# the discriminated union to / from JSON.
_waiting_state_adapter: TypeAdapter[WaitingState] = TypeAdapter(WaitingState)


# ===========================================================================
# Helpers
# ===========================================================================


def workspace_system_prompt_fragment(session_id: str) -> str:
    """The markdown the executor appends to every agent's system prompt in a workspace session.

    A function of the session id alone, so a caller with no live session (the manual compaction route,
    which sizes the fixed part of the prompt) renders exactly what the executor does."""
    return _SYSTEM_PROMPT_TEMPLATE.format(session_id=session_id, log_name=LOG_NAME)


_SYSTEM_PROMPT_TEMPLATE = """\
You are running inside a primer Workspace as session `{session_id}`.

You have access to the following workspace tools (file + shell):
ls, read, write, edit, glob, grep, exec.

Your conversation state and persistent notes for THIS session live under
`.state/sessions/{session_id}/`. Every assistant turn is committed to a
git repo at `.state/`. The conversation log is `{log_name}` there; a long log
continues in `messages.0001.jsonl`, `messages.0002.jsonl`, ... (the whole log is
those files in order; list them with `ls .state/sessions/{session_id}/`).
You can inspect your own history with:
  exec("git log -- sessions/{session_id}/", workdir=".state")
  exec("git show <sha>", workdir=".state")

Other sessions may be running concurrently on the same workspace --
you share the filesystem and shell with them. Use `.state/shared/` to
coordinate if you need to. You can see other sessions in this workspace
with list_my_sessions and message one with message_session. Use files
for large outputs, messages for coordination. A user message that starts
with [from session <id> (agent <agent_id>)] was sent by the agent in that
session, not by the user.

Large tool outputs are automatically saved to `.tmp/{session_id}/tool_<id>.txt`
and the tool result will give you the path. Use read with offset/limit
or grep to inspect them; do NOT try to dump them with cat.

If you have a todo list, store it at
`.state/sessions/{session_id}/todos.json`. Keep it updated as you
work; history is preserved automatically. That file is for your own
steps. The list the user shares with every session here is `todos.md`
at the workspace root: when the user asks to add, show or finish a
todo, use that file. The wiki page `runbooks/maintain-todos` has the
steps.

The user can append further instructions to your session at any time.
These appear as new user-role messages between your turns -- treat
them as you would any user message in your conversation.
"""


def _generate_instruction_id() -> str:
    return f"ins-{uuid.uuid4().hex[:16]}"


def _normalise_path(path: str) -> str:
    """Stable canonical form for the read-tracker keys.

    POSIX-flavoured because workspaces present a unified filesystem
    surface to the agent regardless of host OS. Trailing separators
    are collapsed; ``./`` prefixes are dropped; relative segments
    are kept literal so ``a`` and ``./a`` collapse to the same key.
    """
    return PurePosixPath(path.replace("\\", "/")).as_posix()
#: The bare ids of the workspace tools that touch a file path: ``read`` and ``write``. A record's
#: ``name`` carries the toolset prefix (``workspace__read``) or wraps the real call in ``call_tool``;
#: both are resolved here so the read-before-write scan recognises them.
_READ_WRITE_TOOLS = frozenset({"read", "write"})
_CALL_TOOL_BARE = "call_tool"


def _resolve_tool(name, arguments):
    """The (bare tool id, arguments) a record names, looking through one ``call_tool`` wrap.

    ``name`` is the scoped id the model used (``workspace__read``) or ``system__call_tool`` wrapping the
    real call. A toolset id may itself hold the separator, so the bare id is the part after the LAST
    separator. When the call wraps ``call_tool``, the inner ``tool``/``arguments`` (or the legacy
    ``toolset_id``/``tool_name`` pair) name the real tool, mirroring
    ``primer.agent.tool_manager._wrapped_call``. Returns ``(None, None)`` when neither names a tool.
    """
    if not isinstance(name, str) or not name:
        return None, None
    bare = name.rpartition("__")[2] or name
    if bare != _CALL_TOOL_BARE:
        return bare, arguments
    if not isinstance(arguments, dict):
        return None, None
    inner_tool = arguments.get("tool")
    if isinstance(inner_tool, str) and inner_tool:
        inner_bare = inner_tool.rpartition("__")[2] or inner_tool
        inner_args = arguments.get("arguments")
        return inner_bare, inner_args if isinstance(inner_args, dict) else {}
    toolset_id, tool_name = arguments.get("toolset_id"), arguments.get("tool_name")
    if isinstance(toolset_id, str) and toolset_id and isinstance(tool_name, str) and tool_name:
        inner_args = arguments.get("arguments")
        return tool_name, inner_args if isinstance(inner_args, dict) else {}
    return None, None


def _targets_key(bare, arguments, key):
    """Whether a resolved read/write call's ``path`` argument is ``key`` (both normalised)."""
    if bare not in _READ_WRITE_TOOLS or not isinstance(arguments, dict):
        return False
    path = arguments.get("path")
    if not isinstance(path, str) or not path:
        return False
    return _normalise_path(path) == key



UNREADABLE_TAIL_NOTE = (
    "[note: the most recent messages kept after the summary above could not be read and were dropped; "
    "if the user's last request is not clear from the summary, ask them to repeat it]"
)


def _kept_tail(payload: dict) -> tuple[list[Message], int]:
    """The messages a compaction marker kept verbatim, and where the summary goes among them.

    The summary goes after ``summary_after`` of the kept messages (``0``, the default and what every
    older marker means, puts it in front); a turn whose early tool rounds were summarised puts it
    after the user run that opened the turn.

    All or nothing: a tail with one unreadable entry could hold a tool call
    without its result, which providers reject, so it is dropped whole and the
    summary stands alone (what every marker did before the tail was recorded).
    The model is told, in a synthetic note after the summary, that messages were
    dropped, rather than being left to assume the summary is all there was.
    """
    raw = payload.get("kept_tail_messages")
    if not isinstance(raw, list):
        return [], 0
    after = payload.get("summary_after")
    after = after if isinstance(after, int) and not isinstance(after, bool) and after > 0 else 0
    try:
        return [Message.model_validate(m) for m in raw], after
    except ValueError:  # pydantic.ValidationError is a ValueError
        logger.warning(
            "compaction marker carries an unreadable kept tail (%d entries); "
            "dropping it and keeping the summary",
            len(raw),
        )
        return [Message(role="assistant", parts=[TextPart(text=UNREADABLE_TAIL_NOTE)])], 0


class HistoryFold:
    """The state of :func:`reconstruct_compacted_history` between two lines, so a log read before can be continued with only its new lines
    (Task 14, stage 1). ``feed`` lines in file order; :meth:`messages` is what the one-shot function returns for everything fed so far, and
    :meth:`messages_anchored` the same history with each message's anchor: the position in the log's anchor stream, counted over every Message
    line and every ``history_edit`` replace record (markers and the other records take no number, and the marker's synthetic summary none
    either). A ``history_edit`` record after the last compaction marker is applied in log order (a delete hides its anchors, a replace hides
    its range and stands its summary in at the anchor its ``summary_anchor`` names); a marker supersedes every edit before it, and the tail
    it kept takes the ``kept_tail_anchors`` it records -- or, written before the field existed, the next anchors at the marker's position
    (deterministic, so a re-fold is stable)."""

    def __init__(self) -> None:
        self.summary_text: str | None = None
        self.summary_after = 0
        # Each message is carried with the last seq seen before it was written. Message lines are seqless, so that is the only way to
        # decide later whether a rewind naming a seq covers it. The message itself carries its anchor (``None`` for the marker's tail when
        # the fold had to give it a placeholder -- the anchor is the writer's to record).
        self.carried: list[tuple[int, "AnchoredMessage"]] = []
        # The ``history_edit`` records since the last marker, with the seq that names the record (a rewind before one drops it).
        self.edits: list[tuple[int, "HistoryEdit"]] = []
        self.summary_seq = -1
        self.seen_seq = 0
        self.next_anchor = 0

    def feed(self, raw_lines: Iterable[str]) -> None:
        from primer.agent.context_edits import HistoryEdit

        marker_kind = SessionMessageKind.COMPACTION_MARKER.value
        rewind_kind = SessionMessageKind.REWIND_MARKER.value
        edit_kind = SessionMessageKind.HISTORY_EDIT.value
        for line in raw_lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            seq = obj.get("seq")
            if isinstance(seq, int):
                self.seen_seq = seq
            if obj.get("kind") == marker_kind:
                # A marker replaces everything read so far EXCEPT the tail it was
                # written with: the compactor kept those messages verbatim (the last
                # few turns and the input the model had not answered), and they are
                # carried at the marker's own seq so a rewind treats them as written
                # with it.
                payload = obj.get("payload") or {}
                self.summary_text = payload.get("summary") or None
                self.summary_seq = self.seen_seq
                kept, self.summary_after = _kept_tail(payload)
                self.carried = [(self.seen_seq, a) for a in self._anchored_tail(kept, payload)]
                # A marker supersedes the edits before it, as it supersedes the messages.
                self.edits = []
                continue
            if obj.get("kind") == rewind_kind:
                to_seq = (obj.get("payload") or {}).get("to_seq")
                if isinstance(to_seq, int):
                    self.carried = [(s, am) for s, am in self.carried if s <= to_seq]
                    self.edits = [(s, e) for s, e in self.edits if s <= to_seq]
                    # A compaction inside the rewound span goes with it:
                    # its summary stood in for messages that are now cut,
                    # so replaying it would resurrect them as prose.
                    if self.summary_text is not None and self.summary_seq > to_seq:
                        self.summary_text = None
                        self.summary_seq = -1
                continue
            if obj.get("kind") == edit_kind:
                edit = self._parse_edit(obj)
                if edit is not None:
                    self.edits.append((self.seen_seq, edit))
                    # A replace stands its summary in at ``summary_anchor`` (the writer's number when the
                    # edit was made): the stream continues past it, whichever is further on; a delete
                    # hides and takes none.
                    if edit.op == "replace":
                        self.next_anchor = max(self.next_anchor, edit.summary_anchor + 1)
                # A malformed record is skipped whole, like an unreadable line: it names nothing the
                # fold can apply, and counting it would shift every anchor after it.
                continue
            if "role" in obj and "parts" in obj:
                self.carried.append((self.seen_seq, _anchored(self.next_anchor, Message.model_validate(obj))))
                self.next_anchor += 1
            # else: a non-marker event-log record -> not LLM history, skip.

    def _anchored_tail(self, kept: "list[Message]", payload: dict) -> "list[AnchoredMessage]":
        """The marker's kept tail with its anchors.

        The writer records ``kept_tail_anchors`` parallel to ``kept_tail_messages`` (the anchors the
        tail holds in the stream, which it counted from the log); a marker written before the field
        existed -- or one whose tail holds a synthetic summary the writer did not anchor -- gets the
        next anchors at the marker's position instead: deterministic on every re-fold, though not the
        tail's true stream positions (the writer's true-log count has moved on since).
        """
        from primer.agent.context_edits import AnchoredMessage

        anchors = payload.get("kept_tail_anchors")
        if (
            isinstance(anchors, list)
            and len(anchors) == len(kept)
            and all(isinstance(a, int) and not isinstance(a, bool) for a in anchors)
        ):
            # The tail's anchors outrun the fold's counter when the marker was written mid-turn (the
            # overflow's forced compaction keeps the turn's own round as its tail, numbered by the
            # guard's live counter, not by this fold yet): the stream continues past them, so the
            # lines after the marker keep the numbers the turn showed (review C1).
            self.next_anchor = max(self.next_anchor, max(anchors) + 1)
            return [AnchoredMessage(a, m) for a, m in zip(anchors, kept)]
        tail = [AnchoredMessage(self.next_anchor + i, m) for i, m in enumerate(kept)]
        self.next_anchor += len(kept)
        return tail

    @staticmethod
    def _parse_edit(obj: dict) -> "HistoryEdit | None":
        """The ``history_edit`` record's replay data, or ``None`` when the record is not a well-formed edit."""
        from primer.agent.context_edits import HistoryEdit

        payload = obj.get("payload") or {}
        anchors = payload.get("anchors")
        if not isinstance(anchors, list) or not all(
            isinstance(a, int) and not isinstance(a, bool) and a >= 0 for a in anchors
        ):
            return None
        if payload.get("op") == "delete":
            return HistoryEdit(op="delete", anchors=tuple(anchors))
        if payload.get("op") == "replace":
            text = payload.get("text")
            summary_anchor = payload.get("summary_anchor")
            if not isinstance(text, str) or not text or not isinstance(summary_anchor, int) or isinstance(summary_anchor, bool):
                return None
            return HistoryEdit(op="replace", anchors=tuple(anchors), text=text, summary_anchor=summary_anchor)
        return None

    def messages_anchored(self) -> "list[AnchoredMessage]":
        from primer.agent.context_edits import AnchoredMessage, apply_edits

        msgs = apply_edits([am for _s, am in self.carried], [e for _s, e in self.edits])
        if self.summary_text:
            summary = AnchoredMessage(
                None, CompactionSummary(role="assistant", parts=[TextPart(text=self.summary_text)])
            )
            k = min(self.summary_after, len(msgs))
            msgs = [*msgs[:k], summary, *msgs[k:]]
        return msgs

    def messages(self) -> list[Message]:
        # One fold, two views: the plain history is the anchored one projected.
        return [am.message for am in self.messages_anchored()]


def reconstruct_compacted_history_anchored(raw_lines: "list[str]") -> "list[AnchoredMessage]":
    """The LLM history of ``messages.jsonl`` lines with each message's anchor (see :meth:`HistoryFold.messages_anchored`).

    The anchored view is what the soft-compaction layer works on (the ``ctx__`` tools name anchors, and a
    persisted edit is replayed against them); the plain :func:`reconstruct_compacted_history` is its projection."""
    fold = HistoryFold()
    fold.feed(raw_lines)
    return fold.messages_anchored()


def _anchored(anchor: int, message: Message) -> "AnchoredMessage":
    from primer.agent.context_edits import AnchoredMessage

    return AnchoredMessage(anchor, message)


def reconstruct_compacted_history(raw_lines: "list[str]") -> list[Message]:
    """Rebuild the LLM history from ``messages.jsonl`` lines, honoring markers.

    ``messages.jsonl`` is APPEND-ONLY and interleaves two record types:
    role/parts :class:`Message` lines (LLM history) and seq/kind
    :class:`~primer.model.workspace_session.SessionMessageRecord` event-log
    lines (written by the dispatch writer). Only the Message lines are LLM
    history; other event-log records are skipped.

    When the session has been compacted, a ``compaction_marker`` event-log
    record is appended. Every Message line PHYSICALLY BEFORE the LAST marker is
    replaced by a single synthetic assistant summary carrying the marker's
    ``summary`` payload, followed by the marker's ``kept_tail_messages`` (the
    tail the compactor kept verbatim, when the marker records one) (mirrors the chat surface's positional
    ``rows[last_marker_idx + 1:]`` reassembly in primer/chat/executor.py).
    Message lines are seqless, so physical position in the append-only file IS
    the ``replaced_to_seq`` boundary. A later marker supersedes an earlier one
    (its summary already subsumes the earlier head + tail).

    Shared by both history readers -- ``WorkspaceAgentExecutor.
    _read_messages_jsonl`` and :meth:`AgentSession.take_pending_messages` -- so
    neither replays uncompacted history after a compaction.

    One fold, two views: the plain history is the anchored one (:func:`reconstruct_compacted_history_anchored`) projected.
    """
    return [am.message for am in reconstruct_compacted_history_anchored(raw_lines)]


class LastCompaction(NamedTuple):
    """What ``messages.jsonl`` says about the newest compaction: see :func:`last_compaction_state`."""

    tokens_after: int | None = None
    noted: tuple[str, str] | None = None
    """``(outcome, reason)`` of the newest ``compaction_note`` since the newest marker, ``None`` when there is none."""


class CompactionFold:
    """The state of :func:`last_compaction_state` between two lines (see :class:`HistoryFold`), plus the highest event-log ``seq``
    seen (what ``_max_event_log_seq`` answers), so ONE pass over the new lines of the log feeds every reader."""

    def __init__(self) -> None:
        self.last: tuple[int, int | None] | None = None  # (seq of the marker, its tokens_after)
        self.noted: tuple[int, tuple[str, str]] | None = None  # (seq of the note, (outcome, reason))
        self.max_seq = 0

    def feed(self, raw_lines: Iterable[str]) -> None:
        marker_kind = SessionMessageKind.COMPACTION_MARKER.value
        rewind_kind = SessionMessageKind.REWIND_MARKER.value
        note_kind = SessionMessageKind.COMPACTION_NOTE.value
        for line in raw_lines:
            if marker_kind not in line and rewind_kind not in line and note_kind not in line:
                # the file is mostly messages and event records: only these lines are parsed for the compaction state, but
                # every record line may carry the highest seq
                self._note_seq(line)
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if "kind" in obj and isinstance(obj.get("seq"), int) and obj["seq"] > self.max_seq:
                self.max_seq = obj["seq"]
            seq = obj.get("seq") if isinstance(obj.get("seq"), int) else 0
            payload = obj.get("payload") or {}
            kind = obj.get("kind")
            if kind == marker_kind:
                tokens = payload.get("tokens_after")
                known = isinstance(tokens, int) and not isinstance(tokens, bool) and tokens > 0
                self.last = (seq, tokens if known else None)
                self.noted = None
            elif kind == rewind_kind:
                to_seq = payload.get("to_seq")
                if isinstance(to_seq, int):
                    if self.last is not None and self.last[0] > to_seq:
                        self.last, self.noted = None, None
                    elif self.noted is not None and self.noted[0] > to_seq:
                        self.noted = None       # the note was cut away: its verdict is no longer on the record
            elif kind == note_kind and isinstance(payload.get("outcome"), str) and isinstance(payload.get("reason"), str):
                self.noted = (seq, (payload["outcome"], payload["reason"]))

    def _note_seq(self, line: str) -> None:
        """``_max_event_log_seq`` for a line the compaction state does not parse: only a record (a ``kind`` and an integer ``seq``) counts."""
        if '"seq"' not in line or '"kind"' not in line:
            return
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return
        if isinstance(obj, dict) and "kind" in obj and isinstance(obj.get("seq"), int) and obj["seq"] > self.max_seq:
            self.max_seq = obj["seq"]

    def state(self) -> LastCompaction:
        return LastCompaction(self.last[1] if self.last else None, self.noted[1] if self.noted else None)


def last_compaction_state(raw_lines: "list[str]") -> LastCompaction:
    """What the compaction strategy and the executor need to know about the newest compaction.

    ``tokens_after`` is the estimated prompt size the newest compaction marker left. It is ``None`` when
    the session has no marker, when the newest one was rewound away (its summary no longer stands, as in
    :func:`reconstruct_compacted_history`), or when it did not record a size (a marker written before the
    figure was kept says ``0``). The strategy reads it to avoid summarising its own summary again before
    the prompt has grown.

    ``noted`` is the ``(outcome, reason)`` of the newest ``compaction_note`` record since that marker (or
    since the start of the session, with none): a compaction that reaches the same verdict again is part
    of the same run and is not noted again, so a prompt that stays unreducible or skipped is noted once,
    not on every turn. The next marker, a different verdict, or a rewind that cuts the note away ends the run.
    """
    fold = CompactionFold()
    fold.feed(raw_lines)
    return fold.state()


# ---------------------------------------------------------------------------
# Status transition table
# ---------------------------------------------------------------------------
#
# ENDED is terminal; once entered, no other transitions are allowed.
# WAITING requires a `waiting_state` argument. Every other transition
# is a free move.

_LEGAL_TRANSITIONS: dict[SessionStatus, frozenset[SessionStatus]] = {
    SessionStatus.RUNNING: frozenset(
        {
            SessionStatus.RUNNING,  # idempotent
            SessionStatus.WAITING,
            SessionStatus.PAUSED,
            SessionStatus.ENDED,
        }
    ),
    SessionStatus.WAITING: frozenset(
        {
            SessionStatus.RUNNING,
            SessionStatus.WAITING,  # idempotent (e.g. re-arm with new waiting_state)
            SessionStatus.PAUSED,
            SessionStatus.ENDED,
        }
    ),
    SessionStatus.PAUSED: frozenset(
        {
            SessionStatus.RUNNING,
            SessionStatus.WAITING,
            SessionStatus.PAUSED,  # idempotent
            SessionStatus.ENDED,
        }
    ),
    SessionStatus.ENDED: frozenset({SessionStatus.ENDED}),  # terminal
}


# ===========================================================================
# AgentSession
# ===========================================================================


class AgentSession:
    """One execution of one agent on one workspace.

    Created by :meth:`AgentSession.start` (or directly via the
    constructor for tests / restoring an existing slot). The constructor
    is cheap; ``start`` writes the initial slot to the state repo.

    Concurrency: every state mutation is wrapped in this session's
    ``_lock``. The :class:`StateRepo`'s commit lock further serialises
    writes across sibling sessions sharing the same repo, so callers do
    not need to synchronise externally.
    """

    def __init__(
        self,
        *,
        session_info: SessionInfo,
        agent_binding: AgentBinding,
        state_repo: "LocalStateRepo",
        truncation_store: "LocalTruncationStore",
        workspace_tools: "list[WorkspaceTool] | tuple[WorkspaceTool, ...]" = (),
    ) -> None:
        # Identity is deliberately NOT asserted here. A session's binding
        # is mutable and the DB row is its sole truth, so a slot written
        # when the session started under one agent legitimately
        # disagrees with a row that has since switched to another.
        # Raising would make a switched session fail to rehydrate after
        # a restart, which is the durability half of the switch.
        self._info = session_info
        self._binding = agent_binding
        self._state = state_repo
        self._log_cache = None  # the session's MessageLogCache, made on first use (see ``log_view``)
        #: Task 14 stage 2: write this session's log by appending the new lines. ``None`` follows ``WorkerConfig.session_log_append_only``.
        self.session_log_append_only: bool | None = None
        self._cache = truncation_store
        self._tools: list["WorkspaceTool"] = list(workspace_tools)
        self._lock = asyncio.Lock()
        self._end_requested = False
        # Read-tracker for the write tool's read-before-write rule.
        # Populated by the read tool via :meth:`mark_read`; consulted by
        # the write tool via :meth:`was_read`. Volatile (in-memory only);
        # :meth:`was_read` falls back to the durable log when this set misses,
        # so the rule holds across workers (see Task 6).
        self._read_files: set[str] = set()

    # ---- Construction / lifecycle ----------------------------------------

    @classmethod
    async def start(
        cls,
        *,
        session_id: str,
        workspace_id: str,
        agent_binding: AgentBinding,
        state_repo: "LocalStateRepo",
        truncation_store: "LocalTruncationStore",
        workspace_tools: "list[WorkspaceTool] | tuple[WorkspaceTool, ...]" = (),
        instructions: str | None = None,
        parent_session_id: str | None = None,
        name: str | None = None,
    ) -> "AgentSession":
        """Allocate a fresh slot and return a live session handle.

        Writes ``session.json`` and ``agent.json`` via
        :meth:`StateRepo.create_session` (one ``attach`` commit), then
        appends the ``instructions`` (if any) as the first user-role
        message in ``messages.jsonl`` (one ``user_instruction`` commit
        from :meth:`append_instruction`).

        The new session starts in :attr:`SessionStatus.RUNNING`.
        """
        now = datetime.now(timezone.utc)
        info = SessionInfo(
            session_id=session_id,
            agent_id=agent_binding.agent_id,
            workspace_id=workspace_id,
            # Normalize blank/whitespace to None so the on-disk SessionInfo
            # matches the scheduler-row normalization in create_session and
            # set_name — otherwise "   " renders as a blank sidebar label
            # (the UI falls back to the id only on a falsy name).
            name=(name or "").strip() or None,
            status=SessionStatus.RUNNING,
            started_at=now,
            last_activity_at=now,
            initial_instructions=instructions,
            parent_session_id=parent_session_id,
        )
        await state_repo.create_session(info, agent_binding)
        session = cls(
            session_info=info,
            agent_binding=agent_binding,
            state_repo=state_repo,
            truncation_store=truncation_store,
            workspace_tools=workspace_tools,
        )
        if instructions:
            await session.append_instruction(instructions)
        return session

    # ---- Identity properties ---------------------------------------------

    @property
    def session_id(self) -> str:
        return self._info.session_id

    @property
    def agent_id(self) -> str:
        return self._binding.agent_id

    @property
    def workspace_id(self) -> str:
        return self._info.workspace_id

    @property
    def workspace_root(self) -> Path | None:
        """Absolute workspace root (the ``.state`` repo's parent), or None.

        Local repos expose ``.path`` (the ``.state/`` dir); its parent is the
        workspace working root where ``artifacts/`` lives. Sandbox repos have no
        local path -> None (callers rely on create-on-write).
        """
        state_path = getattr(self._state, "path", None)
        if state_path is None:
            return None
        return getattr(self._state, "root", None) or state_path.parent

    @property
    def workspace_tools(self) -> list["WorkspaceTool"]:
        """Snapshot of the workspace tool set for this session."""
        return list(self._tools)

    @property
    def system_prompt_fragment(self) -> str:
        """Markdown injected into the agent's system prompt at session start."""
        return workspace_system_prompt_fragment(self.session_id)

    @property
    def messages_lock(self) -> AbstractAsyncContextManager[None]:
        """Mutual exclusion for THIS session's messages.jsonl writers.

        Every writer that rewrites the WHOLE file from a snapshot it read
        (this class's :meth:`append_instruction`, the workspace executor's
        ``_persist_turn`` / ``_replace_compacted_head``) must hold this
        across its read->rewrite window, and the O_APPEND event-row writer
        (``Workspace.append_message_line``) must hold it across its append.
        Otherwise a write landing in a rewriter's read->rewrite gap is
        silently truncated by the rewrite.

        Returns a fresh context manager on each access; use it as
        ``async with session.messages_lock:``. The repo's lock table is
        keyed by session id, so writers to OTHER sessions never contend --
        the key is supplied here so callers cannot key it inconsistently.
        """
        return self._state.messages_lock(self.session_id)

    # ---- End flag accessor (set by request_end; read by runtime) --------
    #
    # A pause is not a slot flag: it is written on the session ROW (``primer.workspace.session_factory.pause_session``), which
    # the worker reads before a turn and at its end (ticket 01a16d8e removed the in-memory pause flag no caller set any more).

    @property
    def end_requested(self) -> bool:
        return self._end_requested

    # ---- Runtime-facing per-turn surface ---------------------------------

    def append_only(self) -> bool:
        """Whether the log is written by appending (the flag is on and the state repo can append)."""
        from primer.workspace.message_log import append_only_default

        on = append_only_default() if self.session_log_append_only is None else self.session_log_append_only
        return bool(on and getattr(self._state, "supports_append", False))

    async def commit_state(
        self,
        *,
        summary: str,
        op: "Op",
        tool: str | None = None,
        call_id: str | None = None,
        files: dict[str, str | bytes] | None = None,
        appends: dict[str, bytes] | None = None,
        log_rewrite: "LogRewrite | None" = None,
    ) -> str:
        """Commit one turn's writes to this session's slot. Returns SHA.

        ``appends`` (only when :meth:`append_only` is true) adds bytes to the end of a file instead of rewriting it. ``log_rewrite`` writes the
        log's active segment whole (see :class:`primer.int.state_repo.LogRewrite`).
        """
        if self._info.status == SessionStatus.ENDED:
            raise ConflictError(
                f"cannot commit state on ENDED session {self.session_id!r}"
            )
        sha = await self._state.commit(
            self.session_id,
            summary=summary,
            op=op,
            tool=tool,
            call_id=call_id,
            files=files,
            **({"appends": appends} if appends else {}),
            **({"log_rewrite": log_rewrite} if log_rewrite is not None else {}),
        )
        self._touch_last_activity()
        return sha

    async def cache_output(self, text: str) -> str:
        """Write ``text`` to this session's tmp cache; return absolute path."""
        path = await self._cache.write(text, session_id=self.session_id)
        return str(path)

    # ---- Read-tracker (in-memory; consumed by the write tool) ------------

    def mark_read(self, path: str) -> None:
        """Record that the agent read ``path`` during this session.

        Called by the ``read`` workspace tool. The ``write`` tool
        consults :meth:`was_read` to enforce the read-before-write rule
        unless the caller passes ``force=True``.
        """
        self._read_files.add(_normalise_path(path))

    async def was_read(self, path: str) -> bool:
        """Whether the agent has read ``path`` in this session.

        The in-memory set answers first. When it does not know the path, the
        session's durable log is searched for a finished read or write of it,
        newest segment first, so a file read on one worker may be written on
        another (the set is volatile and does not survive a worker switch).
        A hit is remembered in the set; a miss never is. A log that cannot be
        read answers "not read" with a warning, never ends the turn.
        """
        key = _normalise_path(path)
        if key in self._read_files:
            return True
        found = await self._log_has_read_or_write(key)
        if found:
            self._read_files.add(key)
        return found

    async def _log_has_read_or_write(self, key: str) -> bool:
        """Whether the durable log holds a finished, non-error read or write of ``key``.

        The records of kind ``tool_call`` (payload ``id``, ``name``,
        ``arguments``) and ``tool_result`` (payload ``call_id``, ``error``)
        are paired by id; a call counts only when its result exists and is
        not an error. The running turn's messages are NOT in ``log_view`` yet,
        so the raw records are read, not the rebuilt history. A call wrapped
        in ``call_tool`` is unwrapped to the tool it runs. Parsing runs off
        the event loop; a line that cannot be parsed is skipped.
        """
        from primer.workspace.segments import SessionLog, StateRepoSource

        try:
            log = SessionLog(StateRepoSource(self._state), f"sessions/{self.session_id}")
            segments = await log.segments()
        except Exception:
            logger.warning("read-before-write: could not list the session log for %r", self.session_id, exc_info=True)
            return False

        # A call and its result can live in two different segments, so the
        # scan walks every segment newest first and keeps the calls seen so
        # far; a result may pair with a call from an earlier segment.
        calls: dict[str, tuple[object, object]] = {}
        for info in reversed(segments):
            try:
                data = await log.read_segment(info)
            except Exception:
                logger.warning("read-before-write: could not read segment %r of %r", info.name, self.session_id, exc_info=True)
                continue
            for line in data.split(b"\n"):
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                kind = rec.get("kind")
                payload = rec.get("payload")
                if not isinstance(payload, dict):
                    continue
                if kind == "tool_call":
                    call_id = payload.get("id")
                    if isinstance(call_id, str) and call_id:
                        calls[call_id] = (payload.get("name"), payload.get("arguments"))
                elif kind == "tool_result":
                    call_id = payload.get("call_id")
                    if not isinstance(call_id, str) or payload.get("error"):
                        continue
                    entry = calls.get(call_id)
                    if entry is None:
                        continue
                    name, arguments = entry
                    bare, resolved = _resolve_tool(name, arguments)
                    if _targets_key(bare, resolved, key):
                        return True
        return False

    # ---- User-facing operations ------------------------------------------

    async def status(self) -> SessionStatus:
        """Current lifecycle state. Cheap; backed by in-memory cache."""
        return self._info.status

    async def waiting_state(self) -> WaitingState | None:
        """If status is WAITING, return what the session is waiting on.

        Returns ``None`` when status is anything else; consults
        ``waiting.json`` on disk when status is WAITING (so a runtime
        that updated waiting.json without going through this object
        is still seen).
        """
        if self._info.status != SessionStatus.WAITING:
            return None
        return await self._state.load_waiting_state(self.session_id)

    async def info(self) -> SessionInfo:
        """Full :class:`SessionInfo` (timestamps, ended_reason, etc.)."""
        return self._info

    async def refresh_from_disk(self) -> None:
        """Re-sync the in-memory :class:`SessionInfo` from ``session.json``.

        The cached ``_info`` is a snapshot taken when this handle was built;
        when the session's turn ran through a DIFFERENT handle (a worker
        process, or a worker-mode workspace cache distinct from this one),
        the authoritative terminal status is committed to ``session.json``
        on shared disk but this handle's ``_info`` is never updated. Callers
        that read status across the process / cache boundary
        (``LocalWorkspace.get_session`` / ``list_sessions``) invoke this so
        the read reflects disk.

        No-op once this handle is already ENDED (terminal is immutable) and
        when disk has no slot. Only ADVANCES the cached status toward the
        on-disk one; it never rewinds a locally-set terminal state.
        """
        if self._info.status == SessionStatus.ENDED:
            return
        disk = await self._state.load_session_info(self.session_id)
        if disk is None:
            return
        # Adopt disk only when it is at/ahead of the cached view. The only
        # cross-boundary staleness we need to heal is "disk ENDED, cache
        # still RUNNING/WAITING"; adopting a terminal disk view is always
        # safe and is the case the workspace tools depend on.
        if disk.status == SessionStatus.ENDED:
            async with self._lock:
                if self._info.status != SessionStatus.ENDED:
                    self._info = disk

    async def adopt_reopen_from_disk(self) -> None:
        """Adopt a REOPEN made through another handle: a handle that reads ENDED while ``session.json`` says it is alive was reopened elsewhere.

        ``refresh_from_disk`` only advances toward ENDED (a cached terminal view is immutable and a hot path), but ``reopen`` is the one sanctioned way
        out of it, and a process that did not make the reopen (an API wake, a sibling worker) keeps the ENDED mirror it had. Called where a turn
        is about to run on a session whose row is alive. A no-op for a handle that is not ENDED or when disk has no slot or also says ENDED.
        """
        if self._info.status != SessionStatus.ENDED:
            return
        disk = await self._state.load_session_info(self.session_id)
        if disk is None or disk.status == SessionStatus.ENDED:
            return
        async with self._lock:
            if self._info.status == SessionStatus.ENDED:
                self._info = disk

    async def append_instruction(
        self, content: str, *, extra_parts: list[Part] | None = None,
    ) -> Instruction:
        """Queue a user instruction for delivery to the next turn.

        Allowed in any non-ENDED status. In WAITING, the runtime
        typically observes the new message and transitions back to
        RUNNING (clearing ``waiting.json``); the transition itself is
        the runtime's responsibility, not this method's.

        ``extra_parts`` (vision/document attachments) are appended after
        the instruction's own :class:`TextPart` in the stored
        :class:`Message`. ``None`` (every existing caller) is unchanged
        behaviour: a single-TextPart message exactly as before.

        Returns the :class:`Instruction` record (id + timestamps) for
        caller bookkeeping.
        """
        if not content:
            raise ValueError("instruction content must be non-empty")
        if self._info.status == SessionStatus.ENDED:
            raise ConflictError(
                f"cannot append instruction to ENDED session {self.session_id!r}"
            )

        async with self._lock:
            now = datetime.now(timezone.utc)
            instruction = Instruction(
                instruction_id=_generate_instruction_id(),
                session_id=self.session_id,
                content=content,
                queued_at=now,
            )
            parts: list[Part] = [TextPart(text=content)]
            if extra_parts:
                parts.extend(extra_parts)
            message = Message(role="user", parts=parts)

            # Updated session metadata: last_activity_at moves forward.
            updated_info = self._info.model_copy(
                update={"last_activity_at": now},
            )
            sid_short = self.session_id[-12:]
            excerpt = " ".join(content.split())
            if len(excerpt) > 60:
                excerpt = excerpt[:59].rstrip() + "…"
            # Hold the session's messages lock across BOTH the read
            # (read_active_segment) and the full-file rewrite (commit),
            # so a concurrent event-row append (Workspace.append_message_line)
            # or a concurrent full-file rewriter (the executor's _persist_turn)
            # cannot slip into the read->rewrite gap and be truncated. The
            # rewrite still takes the repo's _commit_lock internally;
            # messages_lock is a distinct lock so there is no re-entrancy, and
            # the acquisition order (messages_lock -> _commit_lock) is never
            # inverted by any other acquirer.
            async with self.messages_lock:
                # Steer-during-compaction deferral (PR-C, Decision 5). The
                # compacting flag + pending list live on the repo keyed by
                # session id (same sharing model as messages_lock) and are only
                # ever touched under THIS lock -- so the flag-check here is
                # atomic vs the executor's window open/close. A steer that
                # arrives while compacting must NOT be committed now: the
                # compaction marker will be appended after the pre-compaction
                # snapshot, and folding this steer into that drop-zone (without
                # it being in the summary) would silently lose it. Record it
                # PENDING; the executor drains it to messages.jsonl AFTER the
                # marker once compaction completes, preserving submission order.
                if self._state.is_compacting(self.session_id):
                    self._state.add_pending_steer(self.session_id, message)
                    logger.info(
                        "session %s: steer recorded PENDING during compaction",
                        self.session_id,
                    )
                    self._info = updated_info
                    return instruction
                summary = f"user[{sid_short}]: {excerpt}" if excerpt else f"user[{sid_short}]: user_instruction"
                if self.append_only():
                    await self._state.commit(
                        self.session_id, summary=summary, op="user_instruction",
                        files={"session.json": updated_info.model_dump_json(indent=2)},
                        appends={"messages.jsonl": (message.model_dump_json() + "\n").encode()},
                    )
                else:
                    from primer.int.state_repo import LogRewrite
                    from primer.workspace.segments import read_active_segment

                    name, existing = await read_active_segment(self._state, self.session_id)
                    if existing and not existing.endswith(b"\n"):
                        existing += b"\n"
                    await self._state.commit(
                        self.session_id, summary=summary, op="user_instruction",
                        files={"session.json": updated_info.model_dump_json(indent=2)},
                        log_rewrite=LogRewrite(name, existing, (message.model_dump_json() + "\n").encode()),
                    )
            self._info = updated_info
            return instruction

    async def set_name(self, name: str | None) -> SessionInfo:
        """Set (or clear) the session's friendly display name.

        Rewrites ``session.json`` with the new ``name`` in a single
        ``rename`` commit. An empty / whitespace-only value clears the
        name (the console then falls back to the id). Allowed in any
        status -- the name is pure display metadata and does not affect
        the lifecycle. Returns the updated :class:`SessionInfo`.
        """
        normalised = (name or "").strip() or None
        async with self._lock:
            now = datetime.now(timezone.utc)
            updated_info = self._info.model_copy(
                update={"name": normalised, "last_activity_at": now},
            )
            sid_short = self.session_id[-12:]
            await self._state.commit(
                self.session_id,
                summary=f"rename[{sid_short}]: {normalised or '(cleared)'}",
                op="rename",
                files={"session.json": updated_info.model_dump_json(indent=2)},
            )
            self._info = updated_info
            return updated_info

    async def request_end(
        self,
        *,
        reason: Literal["cancelled"] = "cancelled",
    ) -> None:
        """Set the terminal flag. Idempotent.

        The runtime aborts the in-flight turn (if any) and calls
        :meth:`set_status` with ``ENDED`` and the supplied
        ``ended_reason``. If a runtime isn't driving this session
        (e.g. a teardown path), call :meth:`aclose` for the same
        effect plus tmp cleanup.
        """
        del reason  # the runtime reads it from the request when transitioning
        self._end_requested = True

    # ---- Runtime-only mutators -------------------------------------------

    async def set_status(
        self,
        status: SessionStatus,
        *,
        ended_reason: Literal["completed", "failed", "cancelled", "tool_turn_cap", "turn_wall_clock", "continuation_exhausted"] | None = None,
        waiting_state: WaitingState | None = None,
    ) -> None:
        """Persist a status transition. Called by the agent runtime.

        Validates the transition. When entering WAITING, ``waiting_state``
        MUST be supplied -- it's serialised to ``waiting.json`` in the
        same commit. When leaving WAITING, ``waiting.json`` is deleted
        in the same commit. When entering ENDED, ``ended_reason`` MUST
        be supplied; the per-session tmp subdirectory is reaped.
        """
        async with self._lock:
            current = self._info.status
            allowed = _LEGAL_TRANSITIONS.get(current, frozenset())
            if status not in allowed:
                raise ConflictError(
                    f"illegal transition {current.value!r} -> {status.value!r}"
                )
            if status == SessionStatus.WAITING and waiting_state is None:
                raise ConflictError(
                    "transition to WAITING requires a waiting_state"
                )
            if status == SessionStatus.ENDED and ended_reason is None:
                raise ConflictError(
                    "transition to ENDED requires an ended_reason"
                )

            now = datetime.now(timezone.utc)
            updates: dict[str, object] = {
                "status": status,
                "last_activity_at": now,
            }
            if status == SessionStatus.ENDED:
                updates["ended_reason"] = ended_reason
                updates["ended_at"] = now
            updated_info = self._info.model_copy(update=updates)

            files: dict[str, str | bytes] = {
                "session.json": updated_info.model_dump_json(indent=2),
            }
            delete_files: list[str] = []
            if status == SessionStatus.WAITING:
                files["waiting.json"] = _waiting_state_adapter.dump_json(
                    waiting_state, indent=2
                ).decode("utf-8")
            if (
                current == SessionStatus.WAITING
                and status != SessionStatus.WAITING
            ):
                delete_files.append("waiting.json")

            sid_short = self.session_id[-12:]
            await self._state.commit(
                self.session_id,
                summary=f"status[{sid_short}]: -> {status.value}",
                op="status_change",
                files=files,
                delete_files=delete_files or None,
            )
            self._info = updated_info

            if status == SessionStatus.ENDED:
                # Reap the per-session tmp subdir so disk is released
                # immediately rather than waiting for the retention sweep.
                try:
                    await self._cache.cleanup_session(self.session_id)
                except Exception as exc:  # noqa: BLE001 -- cleanup is advisory
                    logger.warning(
                        "AgentSession: tmp cleanup failed on ENDED transition",
                        extra={"session_id": self.session_id, "error": str(exc)},
                    )

    async def reopen(self) -> None:
        """Force an ENDED slot back to RUNNING for reset-same-session.

        The ONLY sanctioned way out of the terminal ENDED state
        (studio-agents-interact §5.2). Bypasses ``_LEGAL_TRANSITIONS`` (which
        makes ENDED terminal), clears ``ended_reason``/``ended_at``, and
        commits ``session.json``. Idempotent no-op when not currently ENDED.
        The append-only ``messages.jsonl`` history is preserved.
        """
        async with self._lock:
            if self._info.status != SessionStatus.ENDED:
                return
            now = datetime.now(timezone.utc)
            updated_info = self._info.model_copy(update={
                "status": SessionStatus.RUNNING,
                "ended_reason": None,
                "ended_at": None,
                "last_activity_at": now,
            })
            sid_short = self.session_id[-12:]
            await self._state.commit(
                self.session_id,
                summary=f"reopen[{sid_short}]: ended -> running",
                op="status_change",
                files={"session.json": updated_info.model_dump_json(indent=2)},
            )
            self._info = updated_info

    async def log_view(self) -> "LogView":
        """The session's ``messages.jsonl`` as the cache last read it, continued with whatever was appended since (Task 14, stage 1).

        One cache per session object, so the readers of a turn (history, compaction state, the highest event-log seq, the messages since the last
        answer) share one read and parse each new line once.
        """
        from primer.workspace.message_log import MessageLogCache
        from primer.workspace.segments import SessionLog, StateRepoSource

        if self._log_cache is None:
            self._log_cache = MessageLogCache()
        return await self._log_cache.view_log(SessionLog(StateRepoSource(self._state), f"sessions/{self.session_id}"))

    async def take_pending_messages(self) -> list[Message]:
        """Return the messages added since the last assistant turn.

        Reads ``messages.jsonl``, rebuilds the LLM history via
        :func:`reconstruct_compacted_history` (so a compaction marker folds the
        pre-compaction head into one synthetic assistant summary -- WITHOUT
        this, a resumed turn would replay uncompacted history), then returns
        every message after the most recent ``role == "assistant"`` entry
        (the synthetic summary counts as an assistant message). If no assistant
        message exists yet (fresh session), returns every message in the
        rebuilt log -- typically just the initial user instruction.

        Uses the :class:`StateRepo` protocol's ``read_state_file`` so this
        works for both local and sandbox (container/k8s) backends, and shares
        the marker reassembly with ``WorkspaceAgentExecutor._read_messages_jsonl``.
        """
        all_messages = (await self.log_view()).history
        last_assistant_idx = -1
        for i, msg in enumerate(all_messages):
            if msg.role == "assistant":
                last_assistant_idx = i
        return all_messages[last_assistant_idx + 1 :]

    async def aclose(self) -> None:
        """End the session as ``completed``, unless it is already ended. Idempotent.

        This ENDS the session (``set_status(ENDED, ended_reason="completed")``); it is not a handle release. A workspace closing its
        handle does not call it (``Workspace.aclose`` only releases); ``end_all_sessions`` does, for a workspace being destroyed.
        """
        if self._info.status == SessionStatus.ENDED:
            return
        await self.set_status(SessionStatus.ENDED, ended_reason="completed")

    # ---- Internals -------------------------------------------------------

    def _touch_last_activity(self) -> None:
        """Update last_activity_at on the in-memory SessionInfo only.

        On-disk session.json is not rewritten by this -- callers that
        commit external files have already taken the commit lock and
        included whatever updates they need. This method just keeps the
        in-memory mirror fresh for cheap status() / info() reads.
        """
        self._info = self._info.model_copy(
            update={"last_activity_at": datetime.now(timezone.utc)}
        )


__all__ = [
    "AgentSession",
    "reconstruct_compacted_history",
]
