"""The diagnostics toolset (spec 5.1 to 5.5, plan Task 7).

Every tool is admin-only; the read tools are read_only and the write tools
ship an approval gate in ``admin_gates.ADMIN_GATES``. The buffer-backed
tools (logs, metrics, traces) are exercised against fixture buffers, and
the collaborators (patch store, storage, github module, workspace
registry) are injected or monkeypatched, so no tool talks to a real
upstream or signals the process.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from primer.api.config import AppConfig
from primer.diagnostics.installation import InstallationFacts, data_dir
from primer.diagnostics.patches import PatchRecord, PatchedFile, PatchStore, Verification
from primer.model.principal import PrincipalRef
from primer.model.tool_approval import RequiredApprovalConfig
from primer.model.yield_ import ToolContext
from primer.toolset import admin_gates
from primer.toolset.diagnostics import build_diagnostics_toolset
from primer.toolset.system import build_system_toolset
from primer.toolset.tool_docs import doc_for
from tests.mcp.test_required_role_completeness import reserved_provider_registry  # noqa: F401  (the fixture: a registry with every built-in toolset wired)


TOOL_IDS = [
    "installation",
    "logs",
    "metrics",
    "traces",
    "apply_patch",
    "revert_patch",
    "restart",
    "github_status",
    "remote_preference",
    "set_remote_preference",
    "open_pull_request",
    "open_issue",
    "issue_link",
    "copy_installation",
]
READ_TOOL_IDS = [
    "installation",
    "logs",
    "metrics",
    "traces",
    "github_status",
    "remote_preference",
    "issue_link",
]
WRITE_TOOL_IDS = [
    "apply_patch",
    "revert_patch",
    "restart",
    "set_remote_preference",
    "open_pull_request",
    "open_issue",
    "copy_installation",
]


class _FakePreferenceStorage:
    def __init__(self, row: Any = None) -> None:
        self.row = row

    async def get(self, row_id: str) -> Any:
        return self.row

    async def create(self, row: Any) -> Any:
        self.row = row
        return row

    async def update(self, row: Any) -> Any:
        self.row = row
        return row


class _FakeStorageProvider:
    def __init__(self, row: Any = None) -> None:
        self.storage = _FakePreferenceStorage(row)

    def get_storage(self, model: Any) -> _FakePreferenceStorage:
        return self.storage


class _FakeWorkspace:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.deleted: list[str] = []

    async def list_files(self, path: str = ".", *, recursive: bool = False, **kw: Any):
        prefix = path.rstrip("/") + "/"

        class _Entry:
            def __init__(self, p: str) -> None:
                self.path = p

        return [_Entry(p) for p in sorted(self.files) if p.startswith(prefix)]

    async def read_file(self, path: str) -> bytes:
        return self.files[path]

    async def write_file(self, path: str, content: bytes) -> None:
        self.files[path] = content

    async def delete_file(self, path: str, *, recursive: bool = False) -> None:
        self.deleted.append(path)
        self.files.pop(path, None)


class _FakeWorkspaceRegistry:
    def __init__(self, workspace: _FakeWorkspace | None = None) -> None:
        self.workspace = workspace or _FakeWorkspace()

    async def get_workspace(self, workspace_id: str) -> _FakeWorkspace:
        if workspace_id != "ws-1":
            from primer.model.except_ import NotFoundError

            raise NotFoundError(f"workspace {workspace_id!r} not found")
        return self.workspace


def _build(
    config: AppConfig,
    storage: _FakeStorageProvider,
    registry: _FakeWorkspaceRegistry,
    store: PatchStore,
) -> Any:
    return build_diagnostics_toolset(
        config=config,
        storage_provider=storage,
        workspace_registry=registry,
        patch_store=store,
    )


@pytest.fixture()
def toolset(tmp_path: Path) -> tuple[Any, dict[str, Any]]:
    """The toolset over fixture collaborators.

    ``package`` is a throwaway package root; ``store`` a real PatchStore
    over it. The github module, the restart journal and the process-wide
    buffers are monkeypatched per test, so nothing leaves the process.
    """
    from primer.toolset.diagnostics import tools as dtools

    package = tmp_path / "package"
    (package / "mod").mkdir(parents=True)
    (package / "mod" / "thing.py").write_text("VALUE = 1\n", encoding="utf-8")
    store = PatchStore(package, tmp_path / "store")
    provider = _build(AppConfig(), _FakeStorageProvider(), _FakeWorkspaceRegistry(), store)
    return provider, {"tools": dtools, "store": store, "package": package}


async def _call(provider: Any, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = await provider.call(tool_name=tool, arguments=args)
    return json.loads(result.output)


def test_descriptors_are_admin_and_read_only_flags_match(toolset: Any) -> None:
    provider, _ = toolset
    tools = {t.id: t for t, _ in list(provider._registry.values())}  # noqa: SLF001
    assert set(tools) == set(TOOL_IDS), set(tools) ^ set(TOOL_IDS)
    for tool in tools.values():
        assert tool.required_role == "admin", tool.id
        assert tool.toolset_id == "diagnostics", tool.id
    for name in READ_TOOL_IDS:
        assert tools[name].read_only is True, name
    for name in WRITE_TOOL_IDS:
        assert tools[name].read_only is False, name


def test_write_tools_ship_an_admin_gate() -> None:
    for name in WRITE_TOOL_IDS:
        assert ("diagnostics", name) in admin_gates.ADMIN_GATES, name
        assert admin_gates.ADMIN_GATES[("diagnostics", name)] == RequiredApprovalConfig(), name


def test_every_tool_has_a_registry_doc(toolset: Any) -> None:
    provider, _ = toolset
    for tool, _ in list(provider._registry.values()):  # noqa: SLF001
        doc = doc_for("diagnostics", tool.id)
        assert doc is not None, tool.id
        assert tool.description.startswith(doc.purpose), tool.id
        assert "Use when" in tool.description, tool.id


async def test_installation_returns_the_facts_and_the_patches(toolset: Any) -> None:
    provider, fixtures = toolset
    record = PatchRecord(
        id="patch-1",
        created_at=datetime(2026, 12, 7, tzinfo=UTC),
        version="0.1",
        files=[PatchedFile(path="mod/thing.py", sha256_before="a", sha256_after="b")],
        verification=Verification(workspace_id="ws-1", command="pytest", result="1 passed"),
        session_id="sess-1",
        state="stale",
    )
    manifest_dir = fixtures["store"]._store / "patch-1"  # noqa: SLF001
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.json").write_text(record.model_dump_json(), encoding="utf-8")

    body = await _call(provider, "installation", {})
    assert body["installation"]["version"], body
    assert body["installation"]["upstream_repo"] == "primerhq/primer"
    assert body["installation"]["data_dir"], body
    assert [p["id"] for p in body["patches"]] == ["patch-1"]
    assert body["patches"][0]["state"] == "stale"


async def test_logs_filters_and_reads_the_log_file(
    toolset: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, fixtures = toolset
    dtools = fixtures["tools"]
    store = fixtures["store"]

    class _Probe:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def records(self, **kwargs: Any) -> list[dict[str, Any]]:
            self.kwargs = kwargs
            now = datetime.now(UTC).timestamp()
            return [
                {
                    "timestamp": now - 30,
                    "level": "INFO",
                    "logger": "primer.core",
                    "message": "quiet",
                    "session_id": None,
                    "trace_id": None,
                },
                {
                    "timestamp": now - 10,
                    "level": "ERROR",
                    "logger": "primer.core",
                    "message": "the thing failed",
                    "session_id": "sess-1",
                    "trace_id": "abc",
                },
            ]

    probe = _Probe()
    monkeypatch.setattr(dtools, "get_log_buffer", lambda: probe)

    secret = "sk-live-0123456789abcdef"
    file_lines = [
        {
            "timestamp": "2026-12-07T00:00:01+00:00",
            "level": "ERROR",
            "logger": "primer.core",
            "message": f"POST https://api.example.com/v1?api_key={secret} returned 500",
        },
        {"timestamp": "2026-12-07T00:00:02+00:00", "level": "INFO", "logger": "other", "message": "noise"},
        {
            "timestamp": "2026-12-07T00:00:03+00:00",
            "level": "ERROR",
            "logger": "primer.core",
            "message": "another failure",
        },
    ]
    log_file = tmp_path / "server.log"
    log_file.write_text("\n".join(json.dumps(line) for line in file_lines) + "\n", encoding="utf-8")
    config = AppConfig()
    config.log_file = log_file
    provider = _build(config, _FakeStorageProvider(), _FakeWorkspaceRegistry(), store)

    body = await _call(
        provider,
        "logs",
        {"min_level": "ERROR", "include_file": True, "limit": 100000},
    )
    records = body["records"]
    # Newest first: the buffer rows (the newest records) ahead of the older
    # file rows; the min_level filter drops the INFO rows in both sources.
    assert [r["message"] for r in records] == [
        "the thing failed",
        "another failure",
        "POST https://api.example.com/v1?api_key=[REDACTED] returned 500",
    ]
    assert secret not in json.dumps(body), "the file secret must not leave the server"
    # include_file without a log_file answers from the buffer alone.
    buffer_only = _build(AppConfig(), _FakeStorageProvider(), _FakeWorkspaceRegistry(), store)
    body = await _call(buffer_only, "logs", {"include_file": True, "since": None})
    assert [r["message"] for r in body["records"]] == ["the thing failed", "quiet"]


class _CountingRead:
    """A file handle wrapper that counts the bytes ``read`` takes."""

    def __init__(self, handle: Any) -> None:
        self._handle = handle
        self.bytes = 0

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._handle.seek(offset, whence)

    def read(self, size: int = -1) -> bytes:
        chunk = self._handle.read(size)
        self.bytes += len(chunk)
        return chunk

    def __enter__(self) -> "_CountingRead":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self._handle.close()
        return False


class _CountingPath(Path):
    """A Path whose binary reads count their bytes (the bounded-tail check)."""

    def open(self, *args: Any, **kwargs: Any) -> Any:
        self.counted = _CountingRead(super().open(*args, **kwargs))
        return self.counted


def test_file_records_reads_only_the_bounded_tail(toolset: Any, tmp_path: Path) -> None:
    """A log file bigger than the cap costs a capped read, and the newest matching line still lands first (review A, Minor 2)."""
    provider, fixtures = toolset
    dtools = fixtures["tools"]
    cap = dtools._MAX_FILE_SCAN_BYTES

    log = tmp_path / "server.log"
    with log.open("w", encoding="utf-8") as handle:
        for i in range(40_000):  # ~8 MiB of older filler lines
            handle.write(json.dumps(
                {"timestamp": f"2026-12-06T00:{i // 60:02d}:{i % 60:02d}+00:00",
                 "level": "INFO", "logger": "primer.core", "message": f"filler {i} " + "x" * 150}
            ) + "\n")
        handle.write(json.dumps(
            {"timestamp": "2026-12-07T00:00:00+00:00", "level": "ERROR",
             "logger": "primer.core", "message": "the newest failure"}
        ) + "\n")
    assert log.stat().st_size > cap, "the fixture must outgrow the cap"

    path = _CountingPath(log)
    records = dtools._file_records(
        path, stop_after=None, min_level="ERROR", logger_prefix=None, contains=None,
        session_id=None, trace_id=None, since=None, cap=10,
    )
    assert [r["message"] for r in records] == ["the newest failure"], records
    assert 0 < path.counted.bytes <= cap, "the read must stay within the cap"
    assert path.counted.bytes < log.stat().st_size, "and must not read the whole file"

    # A file smaller than the cap reads from 0 (the clamp), not a refused seek.
    small = tmp_path / "small.log"
    small.write_text(json.dumps(
        {"timestamp": "2026-12-07T00:00:00+00:00", "level": "ERROR",
         "logger": "primer.core", "message": "the only failure"}
    ) + "\n", encoding="utf-8")
    small_path = _CountingPath(small)
    rows = dtools._file_records(
        small_path, stop_after=None, min_level="ERROR", logger_prefix=None, contains=None,
        session_id=None, trace_id=None, since=None, cap=10,
    )
    assert [r["message"] for r in rows] == ["the only failure"], rows
    assert small_path.counted.bytes == small.stat().st_size


async def test_logs_caps_the_limit_at_1000(toolset: Any) -> None:
    provider, fixtures = toolset
    dtools = fixtures["tools"]
    probe = _ProbeMany(1200)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(dtools, "get_log_buffer", lambda: probe)
    body = await _call(provider, "logs", {"limit": 100000})
    assert len(body["records"]) == 1000, "the limit is capped at 1,000"
    assert body["records"][0]["message"] == "record 1199", "newest first"
    monkeypatch.undo()


class _ProbeMany:
    """A buffer standing in for 1,200 buffered records."""

    def __init__(self, count: int) -> None:
        now = datetime.now(UTC).timestamp()
        self._records = [
            {
                "timestamp": now - (count - i),
                "level": "INFO",
                "logger": "primer.core",
                "message": f"record {i}",
                "session_id": None,
                "trace_id": None,
            }
            for i in range(count)
        ]

    def records(self, **kwargs: Any) -> list[dict[str, Any]]:
        limit = kwargs.get("limit")
        kept = self._records
        return kept[-limit:] if limit is not None else kept


async def test_metrics_filters_by_prefix_and_labels(toolset: Any) -> None:
    provider, _ = toolset
    from primer.observability import metrics

    marker = "diag-test-provider"
    metrics.llm_tokens_total.labels(provider=marker, direction="in").inc(7)
    metrics.tool_calls_total.labels(name="web__search", outcome="ok").inc(1)
    expected = next(
        s.value
        for family in metrics.registry.collect()
        for s in family.samples
        if s.name == "llm_tokens_total" and s.labels.get("provider") == marker
    )

    body = await _call(
        provider,
        "metrics",
        {"name_prefix": "llm_tokens", "labels": {"provider": marker, "direction": "in"}},
    )
    names = {s["name"] for s in body["samples"]}
    assert names == {"llm_tokens_total"}, body
    assert body["samples"][0]["value"] == expected
    assert body["samples"][0]["labels"]["provider"] == marker
    empty = await _call(provider, "metrics", {"name_prefix": "claim_", "labels": {"nope": "1"}})
    assert empty["samples"] == []


async def test_metrics_reads_the_live_registry_after_a_reset(toolset: Any) -> None:
    """reset_for_test rebinds metrics.registry; the tool reads it at call time, so a counter after a reset is visible (sweep, shard 2)."""
    provider, _ = toolset
    from primer.observability import metrics

    marker = "diag-test-after-reset"
    metrics.reset_for_test()
    metrics.llm_tokens_total.labels(provider=marker, direction="in").inc(3)

    body = await _call(
        provider,
        "metrics",
        {"name_prefix": "llm_tokens", "labels": {"provider": marker, "direction": "in"}},
    )
    assert {s["name"] for s in body["samples"]} == {"llm_tokens_total"}, body
    assert body["samples"][0]["value"] == 3.0, body


async def test_traces_filters_and_caps(toolset: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, fixtures = toolset
    dtools = fixtures["tools"]

    class _Probe:
        def spans(self, **kwargs: Any) -> list[dict[str, Any]]:
            return [
                {
                    "trace_id": "a" * 32,
                    "span_id": "b" * 16,
                    "parent_id": None,
                    "name": "turn",
                    "status": "ERROR",
                    "start": 1,
                    "end": 2,
                    "attributes": {"error": "boom"},
                }
            ]

    monkeypatch.setattr(dtools, "get_span_buffer", lambda: _Probe())
    body = await _call(provider, "traces", {"errors_only": True, "name_prefix": "turn"})
    assert body["spans"][0]["name"] == "turn"
    assert body["spans"][0]["status"] == "ERROR"


async def test_apply_patch_requires_a_verification_record(toolset: Any) -> None:
    provider, fixtures = toolset
    diff = (
        "--- a/mod/thing.py\n"
        "+++ b/mod/thing.py\n"
        "@@ -1 +1 @@\n"
        "-VALUE = 1\n"
        "+VALUE = 2\n"
    )
    error = await _call(
        provider,
        "apply_patch",
        {"diff": diff, "verification": {"workspace_id": "", "command": "", "result": ""}},
    )
    assert error["type"] == "validation-error", error
    assert fixtures["store"].list() == []

    ok = await _call(
        provider,
        "apply_patch",
        {
            "diff": diff,
            "verification": {"workspace_id": "ws-1", "command": "pytest", "result": "1 passed"},
        },
    )
    assert ok.get("type", "") != "conflict", ok
    assert ok["files"] == ["mod/thing.py"], ok
    assert (fixtures["package"] / "mod" / "thing.py").read_text() == "VALUE = 2\n"

    refused = await _call(
        provider,
        "apply_patch",
        {
            "diff": diff.replace("mod/thing", "../escape"),
            "verification": {"workspace_id": "ws-1", "command": "pytest", "result": "1 passed"},
        },
    )
    assert refused["type"] == "conflict", refused


async def test_revert_patch_answers_from_the_store(toolset: Any) -> None:
    provider, _ = toolset
    error = await _call(provider, "revert_patch", {"patch_id": "nope"})
    assert error["type"] == "not-found", error
    assert "unknown patch id" in error["message"], error


async def test_restart_passes_the_journal_dir(toolset: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, _ = toolset
    from primer.toolset.diagnostics import tools as dtools

    calls: list[dict[str, Any]] = []

    def _fake_request_restart(reason: str, **kwargs: Any) -> Any:
        calls.append({"reason": reason, **kwargs})
        from primer.diagnostics.restart import RestartTicket

        return RestartTicket(requested_at=datetime(2026, 12, 7, tzinfo=UTC), reason=reason, pid=42)

    monkeypatch.setattr(dtools, "request_restart", _fake_request_restart)
    body = await _call(provider, "restart", {"reason": "apply the patch"})
    assert body["reason"] == "apply the patch" and body["pid"] == 42
    assert calls and calls[0]["journal_dir"] == data_dir(AppConfig())
    assert calls[0]["reason"] == "apply the patch"


async def test_remote_preference_get_and_set(toolset: Any) -> None:
    from primer.diagnostics.patches import PatchStore as _PS
    from primer.model.self_repair import SelfRepairPreference

    row = SelfRepairPreference(id="_self_repair_preference", remote_action="issue")
    store = _PS(Path("/tmp/diag-none"), Path("/tmp/diag-store"))
    missing_provider = _build(AppConfig(), _FakeStorageProvider(), _FakeWorkspaceRegistry(), store)
    missing = await _call(missing_provider, "remote_preference", {})
    assert missing["type"] == "unavailable", missing

    provider = _build(AppConfig(), _FakeStorageProvider(row), _FakeWorkspaceRegistry(), store)
    body = await _call(provider, "remote_preference", {})
    assert body == {"remote_action": "issue"}
    set_body = await _call(provider, "set_remote_preference", {"remote_action": "none"})
    assert set_body == {"remote_action": "none"}
    reread = await _call(provider, "remote_preference", {})
    assert reread == {"remote_action": "none"}


async def test_remote_tools_take_the_upstream_from_config(toolset: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, _ = toolset
    from primer.toolset.diagnostics import tools as dtools

    seen: dict[str, Any] = {}

    def _fake_issue_link(**kwargs: Any) -> str:
        seen["issue_link"] = kwargs
        return "https://github.com/primerhq/primer/issues/new?title=x"

    async def _fake_open_issue(**kwargs: Any) -> str:
        seen["open_issue"] = kwargs
        return "https://github.com/primerhq/primer/issues/1"

    async def _fake_open_pull_request(**kwargs: Any) -> str:
        seen["open_pull_request"] = kwargs
        return "https://github.com/primerhq/primer/pull/1"

    monkeypatch.setattr(dtools, "_issue_link", _fake_issue_link)
    monkeypatch.setattr(dtools, "_open_issue", _fake_open_issue)
    monkeypatch.setattr(dtools, "_open_pull_request", _fake_open_pull_request)
    monkeypatch.setattr(
        dtools,
        "installation_facts",
        lambda config: InstallationFacts(
            version="1.2.3",
            python="3.12",
            shape="pip",
            package_root="/pkg",
            upstream_repo="primerhq/primer",
            clone_ref="v1.2.3",
            log_destination="stdout",
            metrics_path="/metrics",
            storage_kind="sqlite",
            data_dir="/data",
        ),
    )

    link = await _call(provider, "issue_link", {"title": "t", "body": "b"})
    assert link["url"].startswith("https://github.com/primerhq/primer/issues/new")
    assert seen["issue_link"]["upstream"] == "primerhq/primer"

    issue = await _call(provider, "open_issue", {"title": "t", "body": "b"})
    assert issue["url"] == "https://github.com/primerhq/primer/issues/1"
    assert seen["open_issue"]["upstream"] == "primerhq/primer"

    pr = await _call(
        provider,
        "open_pull_request",
        {"diff": "d", "branch": "fix/x", "title": "Fix", "body": "b"},
    )
    assert pr["url"] == "https://github.com/primerhq/primer/pull/1"
    assert seen["open_pull_request"]["upstream"] == "primerhq/primer"
    assert seen["open_pull_request"]["base_ref"] == "v1.2.3"


async def test_github_status_reports_the_login_situation(toolset: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    provider, _ = toolset
    from primer.toolset.diagnostics import tools as dtools

    @dataclass(frozen=True)
    class _Status:
        gh_installed: bool = True
        gh_logged_in: bool = True
        gh_login: str = "octo"
        git_credential: bool = False
        git_login: None = None

    monkeypatch.setattr(dtools, "_github_status", lambda: _Status())
    body = await _call(provider, "github_status", {})
    assert body["gh_installed"] is True and body["gh_login"] == "octo"
    assert "token" not in json.dumps(body).lower()


async def test_copy_installation_writes_the_package_into_the_workspace(
    toolset: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, _ = toolset
    from primer.toolset.diagnostics import tools as dtools

    package = tmp_path / "installed"
    primer_dir = package / "primer"
    (primer_dir / "mod").mkdir(parents=True)
    (primer_dir / "mod" / "a.py").write_text("A = 1\n", encoding="utf-8")
    (primer_dir / "top.py").write_text("T = 1\n", encoding="utf-8")
    monkeypatch.setattr(dtools, "_installed_package_root", lambda: primer_dir)

    registry = _FakeWorkspaceRegistry()
    registry.workspace.files["ws-root/primer/stale.py"] = b"old"
    store = PatchStore(Path("/tmp/diag-none"), Path("/tmp/diag-store"))
    provider = _build(AppConfig(), _FakeStorageProvider(), registry, store)
    body = await _call(
        provider,
        "copy_installation",
        {"workspace_id": "ws-1", "path": "ws-root"},
    )
    assert body["files"] == 2 and body["removed"] == 1, body
    assert registry.workspace.files["ws-root/primer/mod/a.py"] == b"A = 1\n"
    assert registry.workspace.files["ws-root/primer/top.py"] == b"T = 1\n"
    assert registry.workspace.deleted == ["ws-root/primer/stale.py"]

    gone = await _call(provider, "copy_installation", {"workspace_id": "missing", "path": "x"})
    assert gone["type"] == "not-found", gone


class _RefusingDeleteWorkspace(_FakeWorkspace):
    """The workspace file API double that refuses every delete (M1)."""

    async def delete_file(self, path: str, *, recursive: bool = False) -> None:
        from primer.model.except_ import PrimerError

        raise PrimerError("the workspace refused the delete")


async def test_copy_installation_a_failing_delete_answers_a_tool_error(
    toolset: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A PrimerError mid-delete answers the fixed tool error instead of escaping the handler (M1)."""
    _provider, fixtures = toolset
    from primer.toolset.diagnostics import tools as dtools

    registry = _FakeWorkspaceRegistry(_RefusingDeleteWorkspace())
    registry.workspace.files["ws-root/primer/stale.py"] = b"old"
    monkeypatch.setattr(dtools, "_installed_package_root", lambda: fixtures["package"])
    store = PatchStore(Path("/tmp/diag-none"), Path("/tmp/diag-store"))
    provider = _build(AppConfig(), _FakeStorageProvider(), registry, store)

    body = await _call(provider, "copy_installation", {"workspace_id": "ws-1", "path": "ws-root"})
    assert body["type"] == "tool-error", body
    assert "copied into" in body["message"], body
    assert "re-running the tool repairs it" in body["message"], "the target is partial; the error must say a re-run repairs it"
    # the failure landed in the delete phase: none of the new files were written
    assert not any(p.startswith("ws-root/primer/mod/") for p in registry.workspace.files)


async def test_error_messages_are_redacted(toolset: Any) -> None:
    """A secret planted in the error text leaves masked: the err path shares the mask (M2)."""
    provider, _ = toolset
    token = "sk-bearer-ABCDEFGH12345678"
    result = await provider.call(tool_name="logs", arguments={"since": f"Bearer {token}"})
    assert result.is_error
    assert json.loads(result.output)["type"] == "validation-error"
    assert token not in result.output
    assert "[REDACTED]" in result.output


# ---- Ruling (i): the primer agent reaches this toolset through system__call_tool ----------------------------------------
# The diagnostics tools are NOT in the primer agent's own tool list; the run's principal is
# ranked against the INNER tool's role by the call_tool dispatcher (primer.agent.inner_dispatch).


@pytest.fixture
def system_toolset(fake_storage_provider, reserved_provider_registry):  # noqa: F811 - the re-exported fixture
    """The real system toolset over the production-shaped registry (it carries the diagnostics provider)."""
    return build_system_toolset(
        storage_provider=fake_storage_provider,
        provider_registry=reserved_provider_registry,
    )


def _run_ctx(role: str) -> ToolContext:
    """A run context ranked as the named role (the role gate reads ``initiated_by``)."""
    return ToolContext(
        tool_call_id="call-d1", session_id="sess-d1", workspace_id=None, chat_id=None,
        initiated_by=PrincipalRef(type="user", id=f"sr-{role}", display=f"SR {role}", role=role, source="local"),
    )


async def test_call_tool_runs_installation_for_an_admin(system_toolset: Any) -> None:
    result = await system_toolset.call(
        tool_name="call_tool",
        arguments={"tool": "diagnostics__installation", "arguments": {}},
        ctx=_run_ctx("admin"),
    )
    assert not result.is_error, result.output
    body = json.loads(result.output)
    assert body["installation"]["version"], body
    assert body["installation"]["upstream_repo"] == "primerhq/primer"


async def test_call_tool_refuses_installation_for_a_non_admin(system_toolset: Any) -> None:
    result = await system_toolset.call(
        tool_name="call_tool",
        arguments={"tool": "diagnostics__installation", "arguments": {}},
        ctx=_run_ctx("user"),
    )
    assert result.is_error
    body = json.loads(result.output)
    assert body["type"] == "forbidden", body
    assert "admin" in body["message"]


async def test_search_tools_finds_the_diagnostics_toolset(system_toolset: Any) -> None:
    result = await system_toolset.call(
        tool_name="search_tools", arguments={"query": "diagnostics", "limit": 50},
    )
    assert not result.is_error, result.output
    rows = json.loads(result.output)
    tools = [row["tool"] for row in rows["tools"]]
    # the toolset is found: every one of its fourteen tools ranks in (a name
    # match on the toolset-id word beats description-only matches)
    assert len([t for t in tools if t.startswith("diagnostics__")]) == len(TOOL_IDS)
    assert "diagnostics__installation" in tools
