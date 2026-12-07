"""Handlers for the built-in ``diagnostics`` toolset (spec 5.1 to 5.5).

The tools read the process's own recent logs, metrics and spans from the
in-memory buffers (``primer.observability``), the installation facts and
the verified-patch store (``primer.diagnostics``), and drive the GitHub
remote actions (``primer.diagnostics.github``). Collaborators (config,
storage, workspace registry, patch store) are captured at build time;
the process-wide buffers and the github module are read through module
globals, so tests intercept them.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

import primer
from primer.api.config import AppConfig
from primer.diagnostics.github import (
    github_status as _github_status,
    issue_link as _issue_link,
    open_issue as _open_issue,
    open_pull_request as _open_pull_request,
)
from primer.diagnostics.installation import data_dir, installation_facts
from primer.diagnostics.patches import PatchRefused, PatchStore, Verification
from primer.diagnostics.restart import request_restart
from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import PrimerError
from primer.model.self_repair import SELF_REPAIR_PREFERENCE_ID, SelfRepairPreference
from primer.model.yield_ import ToolContext
from primer.observability import metrics
from primer.observability.log_buffer import get_log_buffer
from primer.observability.span_buffer import get_span_buffer
from primer.observability.span_redaction import redact_text
from primer.toolset._describe import make_tool
from primer.toolset._helpers import err as _raw_err, ok_json
from primer.toolset.internal import InternalToolsetProvider, ToolHandler

logger = logging.getLogger(__name__)

TOOLSET_ID = "diagnostics"

#: Every ``limit`` argument is capped here: the buffers are small by
#: design, and a tool answer is for the model, not a log dump.
_LIMIT_CAP = 1000
_DEFAULT_LIMIT = 200

#: The most of the log file the include_file scan reads at once (review A,
#: Minor 2): a seek from the end capped at this many bytes, so a large
#: unrotated log costs a fixed 8 MiB, not its whole size.
_MAX_FILE_SCAN_BYTES = 8 * 1024 * 1024

_NO_ARGS_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}


class _LogsArgs(BaseModel):
    min_level: str | None = Field(
        default=None,
        description="Minimum level name (DEBUG, INFO, WARNING, ERROR, CRITICAL).",
    )
    logger_prefix: str | None = Field(
        default=None, description="Only loggers whose name starts with this."
    )
    contains: str | None = Field(
        default=None, description="Only messages containing this text."
    )
    session_id: str | None = Field(default=None, description="Only one session's records.")
    trace_id: str | None = Field(default=None, description="Only one trace's records.")
    since: str | None = Field(
        default=None, description="ISO 8601; only records at or after this time."
    )
    limit: int = Field(
        default=_DEFAULT_LIMIT, ge=1, description="Newest records to return (capped at 1000)."
    )
    include_file: bool = Field(
        default=False,
        description=(
            "Also read older lines from the log file with the same filters, "
            "when this deployment logs to a file."
        ),
    )


class _MetricsArgs(BaseModel):
    name_prefix: str | None = Field(
        default=None, description="Only metric names starting with this."
    )
    labels: dict[str, str] | None = Field(
        default=None, description="Only samples carrying every one of these labels."
    )
    limit: int = Field(
        default=_DEFAULT_LIMIT, ge=1, description="Samples to return (capped at 1000)."
    )


class _TracesArgs(BaseModel):
    trace_id: str | None = Field(default=None, description="Only one trace's spans.")
    name_prefix: str | None = Field(
        default=None, description="Only spans whose name starts with this."
    )
    errors_only: bool = Field(default=False, description="Only spans with an ERROR status.")
    since: str | None = Field(
        default=None, description="ISO 8601; only spans started at or after this time."
    )
    limit: int = Field(
        default=_DEFAULT_LIMIT, ge=1, description="Newest spans to return (capped at 1000)."
    )


class _VerificationArgs(BaseModel):
    workspace_id: str = Field(description="The workspace the fix was verified in.")
    command: str = Field(description="The test command that proved the fix.")
    result: str = Field(description="That run's result line.")


class _ApplyPatchArgs(BaseModel):
    diff: str = Field(
        description="The fix as a unified diff, paths relative to the package root."
    )
    verification: _VerificationArgs = Field(
        description="The run that proved the fix (required; an empty one is refused)."
    )


class _RevertPatchArgs(BaseModel):
    patch_id: str = Field(description="The patch to revert.")


class _RestartArgs(BaseModel):
    reason: str = Field(
        min_length=1, description="Why the process is restarting."
    )


class _SetRemotePreferenceArgs(BaseModel):
    remote_action: Literal["ask", "fork_pull_request", "issue", "none"] = Field(
        description="What a self-repair may do on the upstream repository."
    )


class _OpenPullRequestArgs(BaseModel):
    diff: str = Field(description="The fix as a unified diff.")
    branch: str = Field(description="The branch to push in the fork.")
    title: str = Field(description="The pull request title.")
    body: str = Field(description="The pull request body.")


class _OpenIssueArgs(BaseModel):
    title: str = Field(description="The issue title.")
    body: str = Field(description="The issue body (root cause, evidence, diff).")


class _IssueLinkArgs(BaseModel):
    title: str = Field(description="The prefilled issue title.")
    body: str = Field(description="The prefilled issue body.")


class _CopyInstallationArgs(BaseModel):
    workspace_id: str = Field(description="The workspace holding the clone.")
    path: str = Field(
        default=".",
        description="The clone's root, relative to the workspace root.",
    )


def _redact(value: Any) -> Any:
    """Every string in ``value`` through the span mask (review T2).

    The buffers already store redacted text, and the github module redacts
    its own bodies, but the tool surface masks once more on the way out:
    a secret the process logged after the buffer's mask (or a config value
    like the tracing endpoint) still cannot leave the server here.
    """
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items()}
    return value


def _ok(payload: Any) -> ToolCallResult:
    return ok_json(_redact(payload))


def err(message: str, *, error_type: str = "tool-error") -> ToolCallResult:
    """The toolset's error result: the message through the mask on the way out.

    The failure branches embed exception text (``str(exc)``); a storage
    error that prints a DSN or a git remote URL with embedded credentials
    would leak through it, so the whole surface redacts in this one place
    instead of per branch (review T7, Minor 2).
    """
    return _raw_err(redact_text(message), error_type=error_type)


def _cap_limit(limit: Any) -> int:
    try:
        number = int(limit)
    except (TypeError, ValueError):
        return _DEFAULT_LIMIT
    return min(max(number, 1), _LIMIT_CAP)


def _limit_or_error(args: dict[str, Any]) -> int | None:
    """The caller's limit, or None when it is not a positive integer."""
    limit = args.get("limit", _DEFAULT_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return None
    return min(limit, _LIMIT_CAP)


def _parse_since(since: Any) -> datetime | None:
    if not since:
        return None
    text = str(since).replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)  # ValueError: the caller answers a tool error
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _level_number(level: Any) -> int:
    number = logging.getLevelName(str(level or ""))
    return number if isinstance(number, int) else 0


def _matches(
    stored: dict[str, Any],
    *,
    min_level: str | None,
    logger_prefix: str | None,
    contains: str | None,
    session_id: str | None,
    trace_id: str | None,
    since: datetime | None,
) -> bool:
    """The shared record filter (the in-memory buffer and the log file answer the same)."""
    message = str(stored.get("message") or "")
    return (
        _level_number(stored.get("level")) >= _level_number(min_level)
        and (logger_prefix is None or str(stored.get("logger") or "").startswith(logger_prefix))
        and (contains is None or contains in message)
        and (session_id is None or stored.get("session_id") == session_id)
        and (trace_id is None or stored.get("trace_id") == trace_id)
        and (since is None or float(stored.get("timestamp") or 0) >= since.timestamp())
    )


def _iso_to_epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp()


def _file_records(
    path: Path,
    *,
    stop_after: float | None,
    min_level: str | None,
    logger_prefix: str | None,
    contains: str | None,
    session_id: str | None,
    trace_id: str | None,
    since: datetime | None,
    cap: int,
) -> list[dict[str, Any]]:
    """The log file's older lines, shaped like the buffer's records.

    ``stop_after`` is the buffer's oldest record time: file lines at or
    after it are already buffered, so the scan skips them (no duplicates).
    The file is one JSON line per record (the ``_JsonFormatter`` layout);
    torn or rotated lines are skipped. Newest first. Only the file's last
    ``_MAX_FILE_SCAN_BYTES`` bytes are read (review A, Minor 2), so a line
    older than that tail is out of reach; a torn first line of the tail is
    skipped the way any torn line is.
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            # A seek from the end past the start of the file is EINVAL, so
            # the smaller file reads from 0 instead.
            handle.seek(max(0, size - _MAX_FILE_SCAN_BYTES))
            data = handle.read()
    except OSError:
        return []
    kept: list[dict[str, Any]] = []
    for line in reversed(data.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        timestamp = _iso_to_epoch(row.get("timestamp"))
        if timestamp is None or (stop_after is not None and timestamp >= stop_after):
            continue
        stored = {
            "timestamp": timestamp,
            "level": row.get("level"),
            "logger": row.get("logger"),
            "message": row.get("message"),
            "session_id": row.get("session_id"),
            "trace_id": row.get("otelTraceID"),
        }
        if row.get("traceback"):
            stored["exception"] = row["traceback"]
        if _matches(
            stored,
            min_level=min_level,
            logger_prefix=logger_prefix,
            contains=contains,
            session_id=session_id,
            trace_id=trace_id,
            since=since,
        ):
            kept.append(stored)
        if len(kept) >= cap:
            break
    return kept


def _installed_package_root() -> Path:
    """The installed primer package directory (where the copy targets)."""
    return Path(primer.__file__).parent


def _package_files(root: Path) -> list[Path]:
    """The package's files, host-relative paths (the copy's source list).

    The same skip rules as the host-side copy: symlinked sources,
    ``__pycache__`` directories and ``*.pyc`` files.
    """
    return [
        source
        for source in sorted(root.rglob("*"))
        if source.is_file()
        and not source.is_symlink()
        and "__pycache__" not in source.relative_to(root).parts
        and source.suffix != ".pyc"
    ]


def _installation(config: AppConfig, patch_store: PatchStore) -> ToolHandler:
    async def handler(_args: dict[str, Any]) -> ToolCallResult:
        try:
            facts = await asyncio.to_thread(installation_facts, config)
            records = await asyncio.to_thread(patch_store.list)
        except Exception as exc:  # noqa: BLE001 - the facts must not crash the turn
            return err(f"the installation could not be described: {exc}", error_type="tool-error")
        return _ok(
            {
                "installation": facts.model_dump(mode="json"),
                "patches": [record.model_dump(mode="json") for record in records],
            }
        )

    return handler


def _logs(config: AppConfig) -> ToolHandler:
    async def handler(args: dict[str, Any]) -> ToolCallResult:
        try:
            min_level = args.get("min_level")
            if min_level and not isinstance(_level_number(min_level), int):
                return err(f"unknown log level: {min_level!r}", error_type="validation-error")
            since = _parse_since(args.get("since"))
        except ValueError as exc:
            return err(str(exc), error_type="validation-error")
        limit = _limit_or_error(args)
        if limit is None:
            return err("limit must be an integer of at least 1", error_type="validation-error")
        filters = dict(
            min_level=min_level,
            logger_prefix=args.get("logger_prefix"),
            contains=args.get("contains"),
            session_id=args.get("session_id"),
            trace_id=args.get("trace_id"),
            since=since,
        )
        buffered = get_log_buffer().records(limit=None)
        kept = [record for record in buffered if _matches(record, **filters)]
        records = list(reversed(kept))  # newest first
        if args.get("include_file") and config.log_file is not None:
            # The buffer's oldest record bounds the scan: everything newer
            # is already in ``records``.
            stop_after = buffered[0]["timestamp"] if buffered else None
            file_rows = await asyncio.to_thread(
                _file_records,
                Path(config.log_file),
                stop_after=stop_after,
                **filters,
                cap=limit,
            )
            records = records + file_rows
        return _ok({"records": records[:limit]})

    return handler


def _metrics() -> ToolHandler:
    async def handler(args: dict[str, Any]) -> ToolCallResult:
        try:
            prefix = args.get("name_prefix")
            wanted: dict[str, str] = args.get("labels") or {}
            limit = _limit_or_error(args)
            if limit is None:
                return err("limit must be an integer of at least 1", error_type="validation-error")
            samples: list[dict[str, Any]] = []
            # The live registry at call time: reset_for_test rebinds
            # metrics.registry, so an import-time capture would read a stale
            # one once another test has reset the module (sweep, shard 2).
            for family in metrics.registry.collect():
                for sample in family.samples:
                    if sample.name.endswith("_created"):
                        continue  # the exposition timestamp, not a value
                    if prefix and not sample.name.startswith(prefix):
                        continue
                    if not all(sample.labels.get(key) == value for key, value in wanted.items()):
                        continue
                    samples.append(
                        {
                            "name": sample.name,
                            "labels": dict(sample.labels),
                            "value": sample.value,
                        }
                    )
                    if len(samples) >= limit:
                        break
                if len(samples) >= limit:
                    break
        except Exception as exc:  # noqa: BLE001 - the registry read must not crash the turn
            return err(f"the in-process metrics could not be read: {exc}", error_type="tool-error")
        return _ok({"samples": samples})

    return handler


def _traces() -> ToolHandler:
    async def handler(args: dict[str, Any]) -> ToolCallResult:
        try:
            since = _parse_since(args.get("since"))
        except ValueError as exc:
            return err(str(exc), error_type="validation-error")
        limit = _limit_or_error(args)
        if limit is None:
            return err("limit must be an integer of at least 1", error_type="validation-error")
        spans = get_span_buffer().spans(
            trace_id=args.get("trace_id"),
            name_prefix=args.get("name_prefix"),
            errors_only=bool(args.get("errors_only")),
            since=since,
            limit=limit,
        )
        return _ok({"spans": spans})

    return handler


def _apply_patch(patch_store: PatchStore) -> ToolHandler:
    async def handler(
        args: dict[str, Any], *, ctx: ToolContext | None = None
    ) -> ToolCallResult:
        try:
            verification = _VerificationArgs.model_validate(args.get("verification") or {})
        except ValidationError:
            return err(
                "a verification record is required: the workspace, the test "
                "command and its result that proved the fix",
                error_type="validation-error",
            )
        if not (
            verification.workspace_id.strip()
            and verification.command.strip()
            and verification.result.strip()
        ):
            return err(
                "the verification record must record a workspace, a command "
                "and a result; an empty one proves nothing",
                error_type="validation-error",
            )
        try:
            record = await asyncio.to_thread(
                patch_store.apply,
                args.get("diff") or "",
                Verification(
                    workspace_id=verification.workspace_id,
                    command=verification.command,
                    result=verification.result,
                ),
                ctx.session_id if ctx is not None else None,
            )
        except PatchRefused as exc:
            return err(str(exc), error_type="conflict")
        except (OSError, ValueError) as exc:
            return err(f"the patch could not be applied: {exc}", error_type="conflict")
        return _ok(
            {
                "patch_id": record.id,
                "files": [file.path for file in record.files],
                "state": record.state,
            }
        )

    return handler


def _revert_patch(patch_store: PatchStore) -> ToolHandler:
    async def handler(args: dict[str, Any]) -> ToolCallResult:
        patch_id = str(args.get("patch_id") or "").strip()
        if not patch_id:
            return err("a patch_id is required", error_type="validation-error")
        try:
            record = await asyncio.to_thread(patch_store.revert, patch_id)
        except PatchRefused as exc:
            # The same shapes the self_repair route maps (Task 6), on the
            # refusal's kind: an unknown id is a 404-shaped error, a
            # changed or not-live file a 409-shaped one.
            if exc.kind == "not_found":
                return err(str(exc), error_type="not-found")
            return err(str(exc), error_type="conflict")
        return _ok({"patch_id": record.id, "state": record.state})

    return handler


def _restart(config: AppConfig) -> ToolHandler:
    async def handler(args: dict[str, Any]) -> ToolCallResult:
        reason = str(args.get("reason") or "").strip()
        if not reason:
            return err("a reason is required", error_type="validation-error")
        try:
            ticket = await asyncio.to_thread(
                request_restart, reason, journal_dir=data_dir(config)
            )
        except Exception as exc:  # noqa: BLE001 - a failed journal write must not crash the turn
            return err(f"the restart could not be requested: {exc}", error_type="tool-error")
        return _ok(
            {
                "requested_at": ticket.requested_at.isoformat(),
                "reason": ticket.reason,
                "pid": ticket.pid,
            }
        )

    return handler


def _remote_preference(storage_provider: Any) -> ToolHandler:
    async def handler(_args: dict[str, Any]) -> ToolCallResult:
        row = await storage_provider.get_storage(SelfRepairPreference).get(
            SELF_REPAIR_PREFERENCE_ID
        )
        if row is None:
            return err(
                "the self-repair remote-action preference row is missing; "
                "the bootstrap creates it at startup",
                error_type="unavailable",
            )
        return _ok({"remote_action": row.remote_action.value})

    return handler


def _set_remote_preference(storage_provider: Any) -> ToolHandler:
    async def handler(args: dict[str, Any]) -> ToolCallResult:
        try:
            value = _SetRemotePreferenceArgs.model_validate(
                {"remote_action": args.get("remote_action")}
            ).remote_action
        except ValidationError:
            return err(
                "remote_action must be one of ask, fork_pull_request, issue or none",
                error_type="validation-error",
            )
        try:
            storage = storage_provider.get_storage(SelfRepairPreference)
            row = SelfRepairPreference(
                id=SELF_REPAIR_PREFERENCE_ID, remote_action=value
            )
            if await storage.get(SELF_REPAIR_PREFERENCE_ID) is None:
                row = await storage.create(row)
            else:
                row = await storage.update(row)
        except Exception as exc:  # noqa: BLE001 - a storage failure is a tool error, not a crash
            return err(f"the remote preference could not be stored: {exc}", error_type="storage-error")
        return _ok({"remote_action": row.remote_action.value})

    return handler


def _github_status_tool() -> ToolHandler:
    async def handler(_args: dict[str, Any]) -> ToolCallResult:
        try:
            status = await asyncio.to_thread(_github_status)
        except Exception as exc:  # noqa: BLE001 - a failed gh/git probe is a tool error, not a crash
            return err(f"the GitHub login situation could not be read: {exc}", error_type="tool-error")
        return _ok(asdict(status))

    return handler


def _open_pull_request_tool(config: AppConfig) -> ToolHandler:
    async def handler(args: dict[str, Any]) -> ToolCallResult:
        facts = await asyncio.to_thread(installation_facts, config)
        if not facts.clone_ref:
            return err(
                "the installed ref is unknown (no release version and no git "
                "commit), so the upstream clone cannot be targeted",
                error_type="tool-error",
            )
        try:
            url = await _open_pull_request(
                upstream=config.self_repair.upstream_repo,
                base_ref=facts.clone_ref,
                diff=str(args.get("diff") or ""),
                branch=str(args.get("branch") or ""),
                title=str(args.get("title") or ""),
                body=str(args.get("body") or ""),
            )
        except Exception as exc:  # noqa: BLE001 - a failed remote step is a tool error, not a crash
            return err(str(exc), error_type="provider-error")
        return _ok({"url": url})

    return handler


def _open_issue_tool(config: AppConfig) -> ToolHandler:
    async def handler(args: dict[str, Any]) -> ToolCallResult:
        try:
            url = await _open_issue(
                upstream=config.self_repair.upstream_repo,
                title=str(args.get("title") or ""),
                body=str(args.get("body") or ""),
            )
        except Exception as exc:  # noqa: BLE001 - a failed remote step is a tool error, not a crash
            return err(str(exc), error_type="provider-error")
        return _ok({"url": url})

    return handler


def _issue_link_tool(config: AppConfig) -> ToolHandler:
    async def handler(args: dict[str, Any]) -> ToolCallResult:
        try:
            url = await asyncio.to_thread(
                _issue_link,
                upstream=config.self_repair.upstream_repo,
                title=str(args.get("title") or ""),
                body=str(args.get("body") or ""),
            )
        except Exception as exc:  # noqa: BLE001 - a malformed upstream config is a tool error, not a crash
            return err(str(exc), error_type="tool-error")
        return _ok({"url": url})

    return handler


def _copy_installation(workspace_registry: Any) -> ToolHandler:
    async def handler(args: dict[str, Any]) -> ToolCallResult:
        workspace_id = str(args.get("workspace_id") or "").strip()
        if not workspace_id:
            return err("a workspace_id is required", error_type="validation-error")
        root = str(args.get("path") or ".").strip().strip("/") or "."
        try:
            workspace = await workspace_registry.get_workspace(workspace_id)
        except PrimerError as exc:
            return err(str(exc), error_type="not-found")
        target = f"{root}/primer"
        prefix = target + "/"
        try:
            existing = await workspace.list_files(target, recursive=True)
        except PrimerError:
            existing = []  # a fresh clone: nothing to remove
        package_root = _installed_package_root()
        new_files = await asyncio.to_thread(_package_files, package_root)
        new_names = {source.relative_to(package_root).as_posix() for source in new_files}
        removed = 0
        try:
            for entry in existing:
                relative = entry.path.removeprefix(prefix)
                if not relative or relative not in new_names:
                    await workspace.delete_file(entry.path)
                    removed += 1
            for source in new_files:
                relative = source.relative_to(package_root).as_posix()
                content = await asyncio.to_thread(source.read_bytes)
                await workspace.write_file(prefix + relative, content)
        except PrimerError as exc:
            return err(
                f"the installation could not be copied into {root!r}: {exc}; "
                "the target may hold a partial copy, re-running the tool repairs it",
                error_type="tool-error",
            )
        return _ok({"files": len(new_files), "removed": removed})

    return handler


def build_diagnostics_toolset(
    *,
    config: AppConfig,
    storage_provider: Any,
    workspace_registry: Any,
    patch_store: PatchStore,
) -> InternalToolsetProvider:
    """Construct the always-on ``diagnostics`` toolset.

    Every tool is admin-only (spec 5.8); the read tools are read_only.
    ``patch_store`` is the lifespan's ``app.state.self_repair_patch_store``
    (one store for the routes and the tools); ``workspace_registry`` lets
    ``copy_installation`` write into local, Docker and Kubernetes
    workspaces alike.
    """
    registry: dict[str, tuple[Tool, ToolHandler]] = {
        "installation": (
            make_tool(
                id="installation",
                toolset_id=TOOLSET_ID,
                args_schema=_NO_ARGS_SCHEMA,
                required_role="admin",
                read_only=True,
            ),
            _installation(config, patch_store),
        ),
        "logs": (
            make_tool(
                id="logs",
                toolset_id=TOOLSET_ID,
                args_schema=_LogsArgs.model_json_schema(),
                required_role="admin",
                read_only=True,
            ),
            _logs(config),
        ),
        "metrics": (
            make_tool(
                id="metrics",
                toolset_id=TOOLSET_ID,
                args_schema=_MetricsArgs.model_json_schema(),
                required_role="admin",
                read_only=True,
            ),
            _metrics(),
        ),
        "traces": (
            make_tool(
                id="traces",
                toolset_id=TOOLSET_ID,
                args_schema=_TracesArgs.model_json_schema(),
                required_role="admin",
                read_only=True,
            ),
            _traces(),
        ),
        "apply_patch": (
            make_tool(
                id="apply_patch",
                toolset_id=TOOLSET_ID,
                args_schema=_ApplyPatchArgs.model_json_schema(),
                required_role="admin",
            ),
            _apply_patch(patch_store),
        ),
        "revert_patch": (
            make_tool(
                id="revert_patch",
                toolset_id=TOOLSET_ID,
                args_schema=_RevertPatchArgs.model_json_schema(),
                required_role="admin",
            ),
            _revert_patch(patch_store),
        ),
        "restart": (
            make_tool(
                id="restart",
                toolset_id=TOOLSET_ID,
                args_schema=_RestartArgs.model_json_schema(),
                required_role="admin",
            ),
            _restart(config),
        ),
        "github_status": (
            make_tool(
                id="github_status",
                toolset_id=TOOLSET_ID,
                args_schema=_NO_ARGS_SCHEMA,
                required_role="admin",
                read_only=True,
            ),
            _github_status_tool(),
        ),
        "remote_preference": (
            make_tool(
                id="remote_preference",
                toolset_id=TOOLSET_ID,
                args_schema=_NO_ARGS_SCHEMA,
                required_role="admin",
                read_only=True,
            ),
            _remote_preference(storage_provider),
        ),
        "set_remote_preference": (
            make_tool(
                id="set_remote_preference",
                toolset_id=TOOLSET_ID,
                args_schema=_SetRemotePreferenceArgs.model_json_schema(),
                required_role="admin",
            ),
            _set_remote_preference(storage_provider),
        ),
        "open_pull_request": (
            make_tool(
                id="open_pull_request",
                toolset_id=TOOLSET_ID,
                args_schema=_OpenPullRequestArgs.model_json_schema(),
                required_role="admin",
            ),
            _open_pull_request_tool(config),
        ),
        "open_issue": (
            make_tool(
                id="open_issue",
                toolset_id=TOOLSET_ID,
                args_schema=_OpenIssueArgs.model_json_schema(),
                required_role="admin",
            ),
            _open_issue_tool(config),
        ),
        "issue_link": (
            make_tool(
                id="issue_link",
                toolset_id=TOOLSET_ID,
                args_schema=_IssueLinkArgs.model_json_schema(),
                required_role="admin",
                read_only=True,
            ),
            _issue_link_tool(config),
        ),
        "copy_installation": (
            make_tool(
                id="copy_installation",
                toolset_id=TOOLSET_ID,
                args_schema=_CopyInstallationArgs.model_json_schema(),
                required_role="admin",
            ),
            _copy_installation(workspace_registry),
        ),
    }
    return InternalToolsetProvider(TOOLSET_ID, registry)


__all__ = ["TOOLSET_ID", "build_diagnostics_toolset"]
