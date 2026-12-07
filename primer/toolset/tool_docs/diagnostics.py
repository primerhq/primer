"""Docs for the ``diagnostics`` toolset: the self-repair surface (spec 5.1 to 5.5).

Written from the handlers in ``primer/toolset/diagnostics/tools.py``: the
read tools pull the installation facts and the in-memory log, metrics and
span buffers (all redacted before they leave the process); the write tools
drive the verified-patch store, the self-restart and the GitHub remote
actions. Every tool is admin-only, and the write tools ship an approval
gate (``primer.toolset.admin_gates``).
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "installation": ToolDoc(
        purpose=(
            "Report what this install is (version, Python, shape, package "
            "root, upstream repository, the ref to clone, log destination, "
            "metrics endpoint, storage kind, data directory), with no "
            "secrets, plus the self-repair patches applied to the installed "
            "code and their state."
        ),
        when=(
            "Use when you need to know what code and configuration you are "
            "running before diagnosing an error or preparing a repair. It "
            "reports the applied patches with their state (live, stale or "
            "reverted); to change a patch, use revert_patch."
        ),
        returns=(
            "`{installation, patches}`: installation is the fact list "
            "above (git_commit and git_dirty are null for a non-source "
            "install; clone_ref is null when the installed ref is "
            "unknown); patches lists every applied patch as `{id, "
            "created_at, version, files, verification, session_id, state}`."
        ),
        errors=(
            ToolErrorDoc(
                type="tool-error",
                meaning="the facts could not be described (for example the patch store is unreadable); check the server logs",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"installation":{"version":"2.14.0","shape":"docker",'
                    '"upstream_repo":"primerhq/primer","clone_ref":"v2.14.0",'
                    '"data_dir":"/app/data"},"patches":[]}'
                ),
            ),
            ToolExample(
                args={},
                returns="error tool-error: the installation could not be described: the patch manifest is unreadable",
            ),
        ),
    ),
    "logs": ToolDoc(
        purpose=(
            "Read the process's recent log records from the in-memory "
            "buffer, with filters for level, logger, text, session, trace "
            "and time, newest first."
        ),
        when=(
            "Use when you need what the process logged around a failure. "
            "Every record is redacted the way spans are. With include_file "
            "it also reads older lines from the log file (when this "
            "deployment logs to a file, the newest 8 MiB of it) with the "
            "same filters; for the session history, use the session "
            "turn-log tools."
        ),
        returns=(
            "`{records}`: each record is `{timestamp, level, logger, "
            "message, session_id, trace_id}` plus `exception` when the "
            "record carried one; newest first, at most 1000 records."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="a filter was unusable (an unknown level name, a since that is not ISO 8601, or a limit that is not a positive integer); fix the argument and retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"min_level": "ERROR", "limit": 50},
                returns=(
                    '{"records":[{"level":"ERROR","logger":"primer.api",'
                    '"message":"the patch could not be applied",'
                    '"session_id":"sess-1"}]}'
                ),
            ),
            ToolExample(
                args={"limit": 0},
                returns="error validation-error: limit must be an integer of at least 1",
            ),
        ),
    ),
    "metrics": ToolDoc(
        purpose=(
            "Read the in-process Prometheus registry: metric samples "
            "(name, labels, value) filtered by name prefix and label match."
        ),
        when=(
            "Use when you need current counters and gauges (tokens burned, "
            "tool calls, claim queue depth) without an HTTP round-trip - it "
            "works when the /metrics endpoint is gated or private. For one "
            "session's numbers, use the session timeline instead."
        ),
        returns=(
            "`{samples}`: each sample is `{name, labels, value}`, in "
            "exposition names (llm_tokens_total); at most `limit` samples "
            "(capped at 1000)."
        ),
        errors=(
            ToolErrorDoc(
                type="tool-error",
                meaning="the in-process registry could not be read; check the server logs",
            ),
        ),
        examples=(
            ToolExample(
                args={"name_prefix": "llm_tokens", "labels": {"provider": "openai"}},
                returns=(
                    '{"samples":[{"name":"llm_tokens_total",'
                    '"labels":{"provider":"openai","direction":"in"},'
                    '"value":152340.0}]}'
                ),
            ),
            ToolExample(
                args={"name_prefix": "claim_"},
                returns="error tool-error: the in-process metrics could not be read",
            ),
        ),
    ),
    "traces": ToolDoc(
        purpose=(
            "Read the process's recent finished spans from the in-memory "
            "buffer, filtered by trace id, name prefix, error status and "
            "time, as a flat list with parent ids."
        ),
        when=(
            "Use when a failing log line names a trace id and you need "
            "that request's spans to see where it went wrong. Spans arrive "
            "in completion order (children before parents); rebuild the "
            "tree from parent_id. For what the process logged, use logs."
        ),
        returns=(
            "`{spans}`: each span is `{trace_id, span_id, parent_id, name, "
            "status, start, end, attributes}`; at most `limit` spans "
            "(capped at 1000), the most recently ended first."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="since is not an ISO 8601 timestamp; fix the argument and retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"errors_only": True, "name_prefix": "turn"},
                returns=(
                    '{"spans":[{"name":"turn","status":"ERROR",'
                    '"parent_id":null,"attributes":{"error":"boom"}}]}'
                ),
            ),
            ToolExample(
                args={"limit": 0},
                returns="error validation-error: limit must be an integer of at least 1",
            ),
        ),
    ),
    "apply_patch": ToolDoc(
        purpose=(
            "Apply a verified fix (a unified diff) to the installed "
            "package, recording a manifest (originals, sha256 before and "
            "after, the verification record, the applying session) that "
            "lets it be reverted."
        ),
        when=(
            "Use when you have proved a fix against the installed code in "
            "a workspace (the diagnose-and-repair runbook) and it is the "
            "operator's turn to apply it. It refuses without a "
            "verification record (workspace, command, result) and when any "
            "path escapes the package or a hunk fails - then nothing is "
            "written. To undo an applied patch, use revert_patch."
        ),
        returns=(
            "`{patch_id, files, state}`: the new patch's id, the changed "
            "files (paths relative to the package root) and its state."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the verification record is missing or empty; it must name the workspace, the test command and its result",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the store refused the patch (a path outside the package, a symlink escape, or a hunk that does not apply); the message names the reason and no file was written",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "diff": (
                        "--- a/toolset/misc.py\n"
                        "+++ b/toolset/misc.py\n"
                        "@@ -1 +1 @@\n"
                        "-DEFAULT = 1\n"
                        "+DEFAULT = 2\n"
                    ),
                    "verification": {
                        "workspace_id": "ws-1",
                        "command": "pytest tests/toolset/test_misc.py -q",
                        "result": "12 passed",
                    },
                },
                returns='{"patch_id":"patch-2f91","files":["toolset/misc.py"],"state":"live"}',
            ),
            ToolExample(
                args={
                    "diff": "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-A\n+B\n",
                    "verification": {},
                },
                returns="error validation-error: a verification record is required: the workspace, the test command and its result that proved the fix",
            ),
        ),
    ),
    "revert_patch": ToolDoc(
        purpose=(
            "Restore the originals of an applied self-repair patch, when "
            "the patched files still hold the patched content."
        ),
        when=(
            "Use when an applied patch misbehaves and the operator wants "
            "the original code back. It checks the sha256 of every patched "
            "file: when one changed since the patch was applied it refuses "
            "and names the changed files."
        ),
        returns="`{patch_id, state}`: the patch and its new state (reverted).",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the patch id is unknown; list the applied patches from the installation facts first",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a file changed since the patch was applied (the message names it), or the patch is not live (it is stale or already reverted)",
            ),
        ),
        examples=(
            ToolExample(
                args={"patch_id": "patch-2f91"},
                returns='{"patch_id":"patch-2f91","state":"reverted"}',
            ),
            ToolExample(
                args={"patch_id": "nope"},
                returns="error not-found: unknown patch id 'nope'",
            ),
        ),
    ),
    "restart": ToolDoc(
        purpose=(
            "Ask this process to restart itself gracefully: it stops "
            "taking new work, lets in-flight calls finish up to the bound, "
            "then re-executes the same interpreter, arguments and "
            "environment, so the PID and the container stay."
        ),
        when=(
            "Use when the installed code must be picked up after applying "
            "a patch (apply_patch), or when the operator explicitly asks "
            "for a restart. It answers before the re-exec with the ticket; "
            "afterwards check health__health and rerun the failing "
            "operation. Ask only when a restart is actually needed - "
            "in-flight work is dropped."
        ),
        returns=(
            "`{requested_at, reason, pid}`: the ticket, recorded durably so "
            "the console and the installation facts can show the last "
            "restart."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="a reason is required; it is what the console shows for the last restart",
            ),
            ToolErrorDoc(
                type="tool-error",
                meaning="the restart could not be requested (for example the journal could not be written); the process did not restart",
            ),
        ),
        examples=(
            ToolExample(
                args={"reason": "apply the patch to toolset/misc.py"},
                returns=(
                    '{"requested_at":"2026-12-07T10:00:00+00:00",'
                    '"reason":"apply the patch to toolset/misc.py","pid":42}'
                ),
            ),
            ToolExample(
                args={"reason": ""},
                returns="error validation-error: a reason is required",
            ),
        ),
    ),
    "github_status": ToolDoc(
        purpose=(
            "Report whether gh is installed and logged in for github.com, "
            "and whether git has a stored credential there, with the login "
            "names when known - never a token."
        ),
        when=(
            "Use when the remote step of a repair is coming "
            "(open_pull_request, open_issue) and you need to know whether "
            "a login exists and which path the remote action will take. "
            "When nothing is logged in, issue_link still works: it needs "
            "no login."
        ),
        returns=(
            "`{gh_installed, gh_logged_in, gh_login, git_credential, "
            "git_login}`: booleans plus the login names (null when unknown)."
        ),
        errors=(
            ToolErrorDoc(
                type="tool-error",
                meaning="the gh or git probe failed (gh not runnable, git missing); the login situation is unknown",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"gh_installed":true,"gh_logged_in":true,'
                    '"gh_login":"octo","git_credential":false,"git_login":null}'
                ),
            ),
            ToolExample(
                args={},
                returns="error tool-error: the GitHub login situation could not be read: git not found",
            ),
        ),
    ),
    "remote_preference": ToolDoc(
        purpose=(
            "Read the stored remote action: what a self-repair may do on "
            "the upstream repository (ask, fork_pull_request, issue or "
            "none)."
        ),
        when=(
            "Use when the repair reaches its remote step, before acting on "
            "the upstream repository. When it is ask and a login exists, "
            "ask the person once with ask_user and store the answer with "
            "set_remote_preference; never ask again unless the operator "
            "resets it in the console."
        ),
        returns="`{remote_action}`: one of ask, fork_pull_request, issue or none.",
        errors=(
            ToolErrorDoc(
                type="unavailable",
                meaning="the preference row is missing; the bootstrap creates it at startup - check the server logs",
            ),
        ),
        examples=(
            ToolExample(args={}, returns='{"remote_action":"ask"}'),
            ToolExample(
                args={},
                returns="error unavailable: the self-repair remote-action preference row is missing; the bootstrap creates it at startup",
            ),
        ),
    ),
    "set_remote_preference": ToolDoc(
        purpose=(
            "Store the remote action a self-repair may take on the upstream "
            "repository (ask, fork_pull_request, issue or none)."
        ),
        when=(
            "Use when storing the person's answer after asking "
            "(remote_preference is ask), or when resetting the choice. The "
            "operator can change it in the console; the runbook acts on the "
            "stored value, never on a fresh ask."
        ),
        returns="`{remote_action}`: the stored value.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="remote_action is not one of ask, fork_pull_request, issue or none",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the row could not be written; the previous value is still stored",
            ),
        ),
        examples=(
            ToolExample(
                args={"remote_action": "issue"},
                returns='{"remote_action":"issue"}',
            ),
            ToolExample(
                args={"remote_action": "anything"},
                returns="error validation-error: remote_action must be one of ask, fork_pull_request, issue or none",
            ),
        ),
    ),
    "open_pull_request": ToolDoc(
        purpose=(
            "Open a pull request on the upstream repository with a verified "
            "fix: fork the repository under the logged-in account if "
            "needed, clone the fork at the installed ref, apply the diff, "
            "push the branch and open the pull request."
        ),
        when=(
            "Use when the remote step of a repair may open a pull request: "
            "the stored preference is fork_pull_request (remote_preference) "
            "or the person chose it when asked. It targets the installed "
            "ref (the release tag when the version is a release, else the "
            "commit); when nothing is logged in it uses the stored git "
            "credential, which stays in the Authorization header only. For "
            "a no-login fallback, use issue_link."
        ),
        returns="`{url}`: the pull request's URL.",
        errors=(
            ToolErrorDoc(
                type="provider-error",
                meaning="the remote step failed (no login or credential, a fork the account cannot see, or a diff that does not apply to the upstream ref); the message names the step",
            ),
            ToolErrorDoc(
                type="tool-error",
                meaning="the installed ref is unknown, so the clone cannot be targeted",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "diff": "--- a/toolset/misc.py\n+++ b/toolset/misc.py\n@@ -1 +1 @@\n-A\n+B\n",
                    "branch": "fix/misc-default",
                    "title": "Fix the misc default",
                    "body": "Root cause and the verified fix (see the runbook).",
                },
                returns='{"url":"https://github.com/primerhq/primer/pull/482"}',
            ),
            ToolExample(
                args={
                    "diff": "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-A\n+B\n",
                    "branch": "fix/x",
                    "title": "Fix",
                    "body": "b",
                },
                returns="error provider-error: no GitHub credential is stored; run gh auth login or store one",
            ),
        ),
    ),
    "open_issue": ToolDoc(
        purpose=(
            "Open an issue on the upstream repository with the root cause, "
            "the evidence and the diff in the body."
        ),
        when=(
            "Use when the remote step of a repair should open an issue: the "
            "stored preference is issue (or the person chose it when "
            "asked), or a fix cannot be prepared at all and the finding "
            "belongs upstream. The title and body are redacted before they "
            "leave the server. When no login exists, use issue_link instead."
        ),
        returns="`{url}`: the issue's URL.",
        errors=(
            ToolErrorDoc(
                type="provider-error",
                meaning="the remote step failed (no login or credential, or the repository is unreachable); the message names it",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "title": "Misc default is off by one",
                    "body": "Root cause: ..., evidence: ..., diff: ...",
                },
                returns='{"url":"https://github.com/primerhq/primer/issues/91"}',
            ),
            ToolExample(
                args={"title": "t", "body": "b"},
                returns="error provider-error: no GitHub credential is stored; run gh auth login or store one",
            ),
        ),
    ),
    "issue_link": ToolDoc(
        purpose=(
            "Build a prefilled issues/new URL for the upstream repository "
            "(no login needed) for the person to open."
        ),
        when=(
            "Use when the remote step of a repair may not act on the "
            "upstream repository: nothing is logged in, or the stored "
            "preference is none. It hands the person a ready link instead "
            "of acting on the upstream repository. The body is trimmed to "
            "stay under the URL length GitHub accepts, with a note when it "
            "was."
        ),
        returns="`{url}`: the prefilled issues/new URL.",
        errors=(
            ToolErrorDoc(
                type="tool-error",
                meaning="the link could not be built (the configured upstream repository, self_repair.upstream_repo, is malformed); nothing is a login problem here - this tool needs none",
            ),
        ),
        examples=(
            ToolExample(
                args={"title": "Misc default is off by one", "body": "Root cause: ..."},
                returns=(
                    '{"url":"https://github.com/primerhq/primer/issues/new?'
                    'title=...&body=..."}'
                ),
            ),
            ToolExample(
                args={"title": "t", "body": "b"},
                returns="error tool-error: the upstream repository must be an owner/repo pair: 'primerhq primer'",
            ),
        ),
    ),
    "copy_installation": ToolDoc(
        purpose=(
            "Copy the exact installed primer code into a workspace clone, "
            "over the clone's primer directory, so the runbook's tests run "
            "against the installed code, not the ref's."
        ),
        when=(
            "Use when the diagnose-and-repair runbook has cloned the "
            "upstream ref (the release tag when the version is a release, "
            "the source commit when known, else the default branch) and is "
            "about to write the failing test: the tests come from that ref, "
            "the code under test is the installed code. It works for local, "
            "Docker and Kubernetes workspaces through the workspace file "
            "API, and it removes files the installed package no longer has "
            "(empty directories stay)."
        ),
        returns="`{files, removed}`: the number of files written and removed.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the workspace does not exist; check its id (workspace listing tools)",
            ),
            ToolErrorDoc(
                type="tool-error",
                meaning="the installation could not be copied into the workspace (a write was refused, or the workspace went away); the message names the cause and that re-running the tool repairs the partial copy",
            ),
        ),
        examples=(
            ToolExample(
                args={"workspace_id": "ws-1", "path": "."},
                returns='{"files":4128,"removed":0}',
            ),
            ToolExample(
                args={"workspace_id": "missing", "path": "."},
                returns="error not-found: workspace 'missing' not found",
            ),
        ),
    ),
}
