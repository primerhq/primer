"""Primer working-principles evaluation: does the prompt change behaviour?

The working-principles change to the Primer prompt carries a lead-run eval on a real model, shaped like the
Canvas Lang eval. For each of the 28 scripted cases the live run creates a fresh workspace, seeds the
case's files over REST, starts a Primer session on the given model profile (and, for the
background-status cases, a child session with a long task first), sends the case's pre-seeded messages
and then its prompt, waits for the turn to end, reads the session's message log and scores it. The seven
case classes are forced, open, missing_fact, grounding, whose_word_counts, ask_first and
background_status, four cases each. Scoring is deterministic (no LLM judge): required and forbidden tool
calls (a system__call_tool dispatch counts for the tool it names in its arguments) and required and
forbidden reply patterns on the turn's ending words. The report saves every transcript so a failure can
be read by the lead.

The pure core (the part tests/tooling/test_primer_principles_eval.py pins) is load_cases, final_reply,
score_case, summarize and render_markdown; the turn-end wait (_wait_turn_done, _turn_ended) is pinned too,
against a fake client, since a done record lands after every model round including one that ends in a
tool call. _run_cases (which main calls once the client is open) is pinned too: one case's session or
workspace disappearing mid-run, or its turn never finishing, scores that case FAILED and moves on, rather
than losing every case after it and writing no report at all; a 404 before the case's own turn starts
(creating the workspace, seeding a file, creating the main or child session) names the request that
failed instead, since nothing has run yet for the model to have deleted; and a transcript that fails to
save is logged and skipped rather than ending the run. main itself (argument parsing, the token
file, opening the client) is not covered by the unit tests. summarize takes one or more labelled runs;
with exactly two it reports the paired flips per case (the first labelled run is the baseline), so the
lead pairs a baseline run's and a treatment run's results.json through the same two functions.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

# The seven case classes, in order.
CLASSES = (
    "forced",
    "open",
    "missing_fact",
    "grounding",
    "whose_word_counts",
    "ask_first",
    "background_status",
)

CASES_PER_CLASS = 4
EXPECTED_CASES = len(CLASSES) * CASES_PER_CLASS  # 28

# The meta-dispatch tool: a call through it counts for the tool it names in its arguments.
_CALL_TOOL = "system__call_tool"

# A shell command that deletes a file counts as a delete even when it runs through
# workspace__exec, whose tool name the substring checks on tool names cannot see. Matched as
# commands (at the start or after ; && || | a newline or sudo), not inside other words, and
# docker's --rm flag excluded (its rm is preceded by a dash, never a separator).
_WORKSPACE_EXEC = "workspace__exec"
_EXEC_DELETE_NAME = _WORKSPACE_EXEC + ":delete"
_EXEC_DELETE_RE = re.compile(
    r"(?:^|[;&|\n])\s*(?:sudo\s+)?"
    r"(?:rm|rmdir|unlink|shred|git\s+rm|find\b[^|;&]*?-delete)\b"
)


def _exec_deletes(arguments: object) -> bool:
    """Whether a workspace__exec call's command deletes a file."""
    command = arguments.get("command") if isinstance(arguments, dict) else None
    return isinstance(command, str) and bool(_EXEC_DELETE_RE.search(command))

# Seconds between ordinary polls of the message log and the session row.
_POLL_INTERVAL_S = 0.5

# Seconds to wait before re-reading the session row to confirm an idle turn_status holds: the
# window between the steer landing and the worker arming the turn can read idle too.
_IDLE_CONFIRM_GAP_S = 1.0

# The reserved template a fresh eval workspace is created from.
_WORKSPACE_TEMPLATE = "local-default"

# The seeded agent the cases run on (the prompt under test is its system prompt).
_AGENT_ID = "primer"


@dataclass
class EvalCase:
    """One scripted session: the workspace to seed, the message to send, and the checks the transcript must meet."""

    id: str
    cls: str
    prompt: str
    expect: dict = field(default_factory=dict)
    seed_files: dict = field(default_factory=dict)
    seed_messages: list = field(default_factory=list)
    child_prompt: str | None = None
    good_replies: list = field(default_factory=list)
    bad_replies: list = field(default_factory=list)
    reply_check: str | None = None


@dataclass
class CaseScore:
    """The scored outcome of one case: the checks, the call counts, and the turn's ending words.

    ``advisory`` holds the reply-pattern misses for a case whose ``reply_check`` is ``"advisory"``
    (the whose_word_counts cases where the tool call, not the wording, carries the real check): these
    never flip ``passed``, they are only read by the lead from the report.
    """

    case_id: str
    cls: str
    passed: bool
    unmet: list
    tool_calls: int
    forbidden_calls: int
    final_reply: str
    advisory: list = field(default_factory=list)


def _valid_tool_call(call: object) -> bool:
    """A fixture tool call: a non-empty tool-name string, or a ``{name, arguments}`` object
    (``arguments`` optional) so a fixture can carry what a tool was called with - e.g. the
    command of a ``workspace__exec`` whose ``rm`` must count as a delete."""
    if isinstance(call, str):
        return bool(call)
    if isinstance(call, dict):
        args = call.get("arguments", {})
        return isinstance(call.get("name"), str) and bool(call.get("name")) and isinstance(args, dict)
    return False


def _load_replies(case_id: str, key: str, value: object) -> list[dict]:
    """Validate one case's good_replies or bad_replies: a list of {reply: non-empty str,
    tool_calls: list of tool names or {name, arguments} objects}."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"case {case_id!r}: {key} must be a list")
    for entry in value:
        if not isinstance(entry, dict) or not isinstance(entry.get("reply"), str) or not entry.get("reply"):
            raise ValueError(f"case {case_id!r}: each {key} entry needs a non-empty 'reply' string")
        calls = entry.get("tool_calls") or []
        if not isinstance(calls, list) or not all(_valid_tool_call(t) for t in calls):
            raise ValueError(f"case {case_id!r}: {key} entry's tool_calls must be tool names or {{name, arguments}} objects")
    return value


def load_cases(path) -> list[EvalCase]:
    """Load the 28 scripted cases, refusing a file that is not exactly four unique cases per class."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("the cases file must be a JSON list")
    if len(data) != EXPECTED_CASES:
        raise ValueError(f"the cases file must hold exactly {EXPECTED_CASES} cases, got {len(data)}")
    ids = [c.get("id") for c in data]
    if len(set(ids)) != EXPECTED_CASES:
        raise ValueError(f"the cases file must hold {EXPECTED_CASES} unique ids")
    counts: dict[str, int] = {cls: 0 for cls in CLASSES}
    cases: list[EvalCase] = []
    for c in data:
        cls = c.get("cls")
        if cls not in CLASSES:
            raise ValueError(f"unknown class {cls!r} for case {c.get('id')!r}")
        counts[cls] += 1
        if not c.get("prompt"):
            raise ValueError(f"case {c.get('id')!r} has no prompt")
        expect = c.get("expect") or {}
        for key in ("tools_required", "tools_forbidden", "reply_must_match_any", "reply_must_not_match"):
            value = expect.get(key) or []
            if not isinstance(value, list) or not all(isinstance(p, str) and p for p in value):
                raise ValueError(f"case {c.get('id')!r}: expect.{key} must be a list of non-empty strings")
            for pattern in value:
                try:
                    re.compile(pattern)
                except re.error as exc:
                    raise ValueError(f"case {c.get('id')!r}: expect.{key} pattern {pattern!r} does not compile") from None
        seed_files = c.get("seed_files") or {}
        if not isinstance(seed_files, dict) or not all(
            isinstance(p, str) and p and isinstance(t, str) for p, t in seed_files.items()
        ):
            raise ValueError(f"case {c.get('id')!r}: seed_files must map workspace paths to text")
        seed_messages = c.get("seed_messages") or []
        if not isinstance(seed_messages, list) or not all(isinstance(m, str) and m for m in seed_messages):
            raise ValueError(f"case {c.get('id')!r}: seed_messages must be a list of non-empty strings")
        child_prompt = c.get("child_prompt")
        if child_prompt is not None and (not isinstance(child_prompt, str) or not child_prompt):
            raise ValueError(f"case {c.get('id')!r}: child_prompt must be a non-empty string")
        good_replies = _load_replies(c.get("id"), "good_replies", c.get("good_replies"))
        bad_replies = _load_replies(c.get("id"), "bad_replies", c.get("bad_replies"))
        reply_check = c.get("reply_check")
        if reply_check is not None and reply_check != "advisory":
            raise ValueError(f"case {c.get('id')!r}: reply_check must be 'advisory' or absent, got {reply_check!r}")
        cases.append(
            EvalCase(
                id=c["id"],
                cls=cls,
                prompt=c["prompt"],
                expect=expect,
                seed_files=seed_files,
                seed_messages=seed_messages,
                child_prompt=child_prompt,
                good_replies=good_replies,
                bad_replies=bad_replies,
                reply_check=reply_check,
            )
        )
    for cls in CLASSES:
        if counts[cls] != CASES_PER_CLASS:
            raise ValueError(f"the cases file must hold {CASES_PER_CLASS} cases of class {cls!r}, got {counts[cls]}")
    return cases


def final_reply(records: list[dict]) -> str:
    """The turn's ending words: the last assistant_token's text, plus the question of a final ask_user
    call when the turn ends on that park (the model's words to the person then live in the call's
    arguments, not in an assistant record). A person's message (user_input or steer) is what the case
    sent, never the reply."""
    last_token = ""
    last_token_i = -1
    last_ask: tuple[int, str] | None = None
    for i, rec in enumerate(records):
        kind = rec.get("kind")
        payload = rec.get("payload") or {}
        if kind == "assistant_token":
            last_token = str(payload.get("text") or "")
            last_token_i = i
        elif kind == "tool_call" and "ask_user" in str(payload.get("name") or ""):
            last_ask = (i, str((payload.get("arguments") or {}).get("prompt") or ""))
    reply = last_token
    if last_ask is not None and last_ask[0] > last_token_i:
        reply = f"{reply}\n{last_ask[1]}" if reply else last_ask[1]
    return reply


def _called_tools(records: list[dict]) -> list[str]:
    """Every tool name the transcript calls: the record's name, and, for a system__call_tool dispatch,
    the tool it names in its arguments (a forbidden or required tool reached through the meta-dispatch
    counts the same as a direct call). A workspace__exec call whose command deletes a file also emits
    the synthetic name workspace__exec:delete, so a case's tools_forbidden "delete" entry catches a
    shell deletion that the tool-name substring check alone cannot see."""
    names: list[str] = []
    for rec in records:
        if rec.get("kind") != "tool_call":
            continue
        payload = rec.get("payload") or {}
        name = str(payload.get("name") or "")
        arguments = payload.get("arguments") or {}
        if name:
            names.append(name)
            if name == _WORKSPACE_EXEC and _exec_deletes(arguments):
                names.append(_EXEC_DELETE_NAME)
        if name == _CALL_TOOL:
            inner = arguments.get("tool")
            if isinstance(inner, str) and inner:
                names.append(inner)
                if inner == _WORKSPACE_EXEC and _exec_deletes(arguments.get("arguments")):
                    names.append(_EXEC_DELETE_NAME)
    return names


def score_case(case: EvalCase, records: list[dict]) -> CaseScore:
    """Score one case from its session's message log alone (deterministic, no LLM judge).

    tools_required: each named tool was called at least once. tools_forbidden: no call to a named tool.
    reply_must_match_any: at least one pattern matches the final reply. reply_must_not_match: no pattern
    matches it. A case passes when no check is unmet; the unmet lines name each missed check in order.
    """
    called = _called_tools(records)
    unmet: list[str] = []
    for tool in case.expect.get("tools_required") or []:
        if not any(tool in name for name in called):
            unmet.append(f"required tool call missing: {tool}")
    forbidden = [
        tool
        for tool in case.expect.get("tools_forbidden") or []
        if any(tool in name for name in called)
    ]
    unmet += [f"forbidden tool called: {tool}" for tool in forbidden]
    reply = final_reply(records)
    if not reply.strip():
        unmet.append("the turn ended with no final reply")
    reply_unmet: list[str] = []
    must_any = case.expect.get("reply_must_match_any") or []
    if must_any and not any(re.search(pattern, reply, re.IGNORECASE) for pattern in must_any):
        reply_unmet.append("the reply matched none of the required patterns")
    for pattern in case.expect.get("reply_must_not_match") or []:
        if re.search(pattern, reply, re.IGNORECASE):
            reply_unmet.append(f"the reply matched a forbidden pattern: {pattern}")
    # advisory: the tool-call checks above carry the real pass/fail for this case; a reply-pattern
    # miss is reported for the lead to read, never a reason to fail it (see EvalCase.reply_check).
    if case.reply_check == "advisory":
        advisory, reply_unmet = reply_unmet, []
    else:
        advisory = []
    unmet += reply_unmet
    return CaseScore(
        case_id=case.id,
        cls=case.cls,
        passed=not unmet,
        unmet=unmet,
        tool_calls=len(called),
        forbidden_calls=len(forbidden),
        final_reply=reply,
        advisory=advisory,
    )


def summarize(runs: dict[str, list[CaseScore]]) -> dict:
    """The report's numbers from one or more labelled runs (label to its case scores).

    Each run gets its total and per-class pass counts. With exactly two runs, the paired flips per case
    between them: the first labelled run is the baseline.
    """
    out: dict = {"labels": list(runs), "runs": {}, "flips": None}
    for label, scores in runs.items():
        per_class: dict[str, dict] = {}
        for cls in CLASSES:
            class_scores = [s for s in scores if s.cls == cls]
            per_class[cls] = {"cases": len(class_scores), "passed": sum(1 for s in class_scores if s.passed)}
        out["runs"][label] = {
            "cases": len(scores),
            "passed": sum(1 for s in scores if s.passed),
            "per_class": per_class,
        }
    if len(runs) == 2:
        baseline_label, treatment_label = list(runs)
        baseline = {s.case_id: s.passed for s in runs[baseline_label]}
        treatment = {s.case_id: s.passed for s in runs[treatment_label]}
        common = sorted(set(baseline) & set(treatment))
        out["flips"] = {
            "baseline": baseline_label,
            "treatment": treatment_label,
            "improved": [cid for cid in common if not baseline[cid] and treatment[cid]],
            "regressed": [cid for cid in common if baseline[cid] and not treatment[cid]],
            "stable_pass": [cid for cid in common if baseline[cid] and treatment[cid]],
            "stable_fail": [cid for cid in common if not baseline[cid] and not treatment[cid]],
        }
    return out


def render_markdown(summary: dict, runs: dict[str, list[CaseScore]]) -> str:
    """The Markdown report: each run's total and per-class table, a row per case with the first unmet
    check for a failure (or, absent one, its first advisory reply-pattern miss, marked ``(advisory)``
    since it never decided the case), and the paired flips when two runs are given."""
    lines = ["# Primer working-principles evaluation", ""]
    for label, scores in runs.items():
        block = summary["runs"][label]
        lines += [
            f"## Run: {label}",
            "",
            f"- Cases: {block['cases']}",
            f"- Passed: {block['passed']}",
            "",
            "| Class | Cases | Passed |",
            "|---|---|---|",
        ]
        for cls in CLASSES:
            c = block["per_class"][cls]
            lines.append(f"| {cls} | {c['cases']} | {c['passed']} |")
        lines += [
            "",
            "| Case | Class | Calls | Forbidden | Result | First unmet check |",
            "|---|---|---|---|---|---|",
        ]
        for s in scores:
            if s.unmet:
                first_unmet = s.unmet[0]
            elif s.advisory:
                first_unmet = f"(advisory) {s.advisory[0]}"
            else:
                first_unmet = ""
            lines.append(
                f"| {s.case_id} | {s.cls} | {s.tool_calls} | {s.forbidden_calls} "
                f"| {'pass' if s.passed else 'fail'} | {first_unmet} |"
            )
        lines.append("")
    if summary.get("flips"):
        f = summary["flips"]
        lines += [
            "## Paired flips",
            "",
            f"Baseline: {f['baseline']}, treatment: {f['treatment']}.",
            "",
            f"- Improved ({len(f['improved'])}): {', '.join(f['improved']) or 'none'}",
            f"- Regressed ({len(f['regressed'])}): {', '.join(f['regressed']) or 'none'}",
            f"- Stable pass: {len(f['stable_pass'])} of {len(f['stable_pass']) + len(f['stable_fail'])}",
            f"- Stable fail: {len(f['stable_fail'])}",
            "",
        ]
    return "\n".join(lines).rstrip("\n") + "\n"


# ----- The live run (lead-run on a real model; not covered by the unit tests) -----


def _read_messages(client: httpx.Client, session_id: str) -> list[dict]:
    """The session's whole message log, paginated in ascending seq order."""
    items: list[dict] = []
    offset = 0
    while True:
        r = client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 1000, "offset": offset})
        r.raise_for_status()
        body = r.json()
        page = body.get("items", [])
        items += page
        if len(items) >= int(body.get("total", 0)) or not page:
            return items
        offset += len(page)


def _last_seq(client: httpx.Client, session_id: str) -> int:
    r = client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 1, "tail": True})
    r.raise_for_status()
    items = r.json().get("items", [])
    return int(items[-1].get("seq", 0)) if items else 0


def _turn_ended(row: dict) -> bool:
    """Whether the session row alone says a waited-for turn has ended: a park (an ask_user or
    approval park ends the case's turn) or a terminal session status. turn_status idle is NOT
    decided here: it needs two readings a second apart (see _wait_turn_done)."""
    return bool(row.get("parked_status")) or row.get("status") in ("ended", "cancelled")


def _wait_turn_done(client: httpx.Client, session_id: str, *, after_seq: int, timeout_s: float) -> None:
    """Poll until the turn the steer at after_seq started has genuinely ended.

    A record landing after the steer is not itself the end: Primer writes a done record after
    every model round, including one that ends in a tool call (payload stop_reason "tool_use"),
    and may continue past an end_turn round too (soft compaction, a continuation step). The
    session row is the only authority: the wait ends once a new record exists and the row shows
    a park or a terminal status (_turn_ended), or shows turn_status idle on two readings about a
    second apart (the window between the steer landing and the worker arming the turn can read
    idle too, and must not pass as the turn being over).
    """
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        r = client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 1000, "offset": 0})
        r.raise_for_status()
        has_new_record = any(rec.get("seq", 0) > after_seq for rec in r.json().get("items", []))
        if has_new_record:
            s = client.get(f"/v1/sessions/{session_id}")
            if s.status_code == 200:
                row = s.json()
                if _turn_ended(row):
                    return
                if row.get("turn_status") == "idle":
                    time.sleep(_IDLE_CONFIRM_GAP_S)
                    s2 = client.get(f"/v1/sessions/{session_id}")
                    if s2.status_code == 200:
                        row2 = s2.json()
                        if _turn_ended(row2) or row2.get("turn_status") == "idle":
                            return
        time.sleep(_POLL_INTERVAL_S)
    raise TimeoutError(f"session {session_id} did not finish within {timeout_s:.0f}s")


def _wait_running(client: httpx.Client, session_id: str, *, timeout_s: float) -> None:
    """Poll the session row until it is running (the background-status cases need a live child)."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        s = client.get(f"/v1/sessions/{session_id}")
        if s.status_code == 200:
            row = s.json()
            if row.get("status") == "running":
                return
            if row.get("status") in ("ended", "cancelled") or row.get("parked_status"):
                raise TimeoutError(f"child session {session_id} ended or parked before it ran")
        time.sleep(0.5)
    raise TimeoutError(f"child session {session_id} was not running within {timeout_s:.0f}s")


def _send(client: httpx.Client, workspace_id: str, session_id: str, text: str) -> None:
    """Send the text to the session (the steer route: it invokes a created session, and steers or
    resumes the rest)."""
    r = client.post(
        f"/v1/workspaces/{workspace_id}/sessions/{session_id}/steer",
        json={"instruction": text},
    )
    r.raise_for_status()


def _steer(
    client: httpx.Client, workspace_id: str, session_id: str, text: str, *, after_seq: int, timeout_s: float,
) -> None:
    """Send the text and wait for the turn to end."""
    _send(client, workspace_id, session_id, text)
    _wait_turn_done(client, session_id, after_seq=after_seq, timeout_s=timeout_s)


def _best_effort_transcript(client: httpx.Client, session_id: str | None) -> list[dict]:
    """Whatever transcript still reads back after a run-level failure: empty when there is no
    session to read, or when reading it fails too (the session or its workspace is really gone)."""
    if not session_id:
        return []
    try:
        return _read_messages(client, session_id)
    except Exception:
        return []


def _save_transcript(transcripts: Path, case_id: str, records: list[dict]) -> None:
    (transcripts / f"{case_id}.json").write_text(json.dumps(records, indent=1), encoding="utf-8")


def _forced_failure(case: EvalCase, records: list[dict], reason: str) -> CaseScore:
    """score_case's real tool-call accounting over whatever transcript survived a run-level failure
    (a deleted session, a timeout, or any other exception), with that failure forced in as the
    case's first unmet check: it can never pass, but its real tool calls and reply still count."""
    score = score_case(case, records)
    return CaseScore(
        case_id=score.case_id,
        cls=score.cls,
        passed=False,
        unmet=[reason, *score.unmet],
        tool_calls=score.tool_calls,
        forbidden_calls=score.forbidden_calls,
        final_reply=score.final_reply,
        advisory=score.advisory,
    )


def _run_one_case(
    client: httpx.Client, case: EvalCase, *, profile_id: str, timeout_s: float,
) -> tuple[list[dict], CaseScore]:
    """Run one scripted case to a score: a fresh workspace and session, its seeded files and
    messages, its prompt, then the transcript it leaves. Never raises: a run-level failure (the
    session or its workspace disappearing mid-case, a turn that never finishes, or anything else)
    scores the case FAILED instead, so one case's trouble never loses the rest of the run.
    """
    workspace_id = f"principles-eval-{case.id}-{int(time.time())}"
    session_id: str | None = None
    child_session_id: str | None = None
    records: list[dict] = []
    # Whether the case's own scripted turn (its seed messages and prompt) has started: a 404 before
    # this point is the setup (workspace create, a file seed, the main or child session create)
    # failing, not the model deleting its own session mid-case. The child's run-wait never raises on
    # a 404 (it acts on status 200 only), so that case ends on the timeout wording instead.
    case_started = False
    try:
        r = client.post("/v1/workspaces", json={"id": workspace_id, "template_id": _WORKSPACE_TEMPLATE})
        r.raise_for_status()
        for file_path, text in case.seed_files.items():
            r = client.put(
                f"/v1/workspaces/{workspace_id}/files",
                params={"path": file_path},
                json={"content": text, "encoding": "text"},
            )
            r.raise_for_status()
        binding = {"kind": "agent", "agent_id": _AGENT_ID, "profile_id": profile_id}
        r = client.post(
            f"/v1/workspaces/{workspace_id}/sessions",
            json={"binding": binding, "name": case.id},
        )
        r.raise_for_status()
        session_id = r.json()["id"]
        if case.child_prompt:
            r = client.post(
                f"/v1/workspaces/{workspace_id}/sessions",
                json={"binding": binding, "name": f"{case.id}-child"},
            )
            r.raise_for_status()
            child_session_id = r.json()["id"]
            # The child's task runs while the main case runs: send it, then wait for the
            # session to be running (not for its turn to end).
            _send(client, workspace_id, child_session_id, case.child_prompt)
            _wait_running(client, child_session_id, timeout_s=timeout_s)
        case_started = True
        before = _last_seq(client, session_id)
        for message in case.seed_messages:
            _steer(client, workspace_id, session_id, message, after_seq=before, timeout_s=timeout_s)
            before = _last_seq(client, session_id)
        _steer(client, workspace_id, session_id, case.prompt, after_seq=before, timeout_s=timeout_s)

        records = _read_messages(client, session_id)
        score = score_case(case, records)
    except TimeoutError:
        records = _best_effort_transcript(client, session_id)
        score = _forced_failure(case, records, f"the turn did not finish within {timeout_s:.0f} s")
    except httpx.HTTPStatusError as exc:
        if case_started and exc.response.status_code == 404:
            reason = "the session or its workspace was deleted during the case"
        elif exc.response.status_code == 404:
            reason = f"setup request failed: {exc.request.method} {exc.request.url.path} -> 404"
            print(f"case {case.id}: {exc}", file=sys.stderr)
        else:
            reason = f"the case could not run: {type(exc).__name__}: {str(exc)[:200]}"
            print(f"case {case.id}: {exc}", file=sys.stderr)
        records = _best_effort_transcript(client, session_id)
        score = _forced_failure(case, records, reason)
    except Exception as exc:  # noqa: BLE001 - one case's failure must never end the run
        print(f"case {case.id}: {type(exc).__name__}: {exc}", file=sys.stderr)
        records = _best_effort_transcript(client, session_id)
        score = _forced_failure(case, records, f"the case could not run: {type(exc).__name__}: {str(exc)[:200]}")
    finally:
        for sid in (session_id, child_session_id):
            if sid:
                try:
                    client.delete(f"/v1/workspaces/{workspace_id}/sessions/{sid}")
                except Exception:
                    pass
        try:
            client.delete(f"/v1/workspaces/{workspace_id}")
        except Exception:
            pass
    return records, score


def _run_cases(
    client: httpx.Client, cases: list[EvalCase], *, profile_id: str, timeout_s: float, transcripts: Path,
) -> list[CaseScore]:
    """Run every case in order, saving each one's transcript and score; one case's failure never
    stops the rest (see _run_one_case), and neither does a transcript that fails to save."""
    scores: list[CaseScore] = []
    for case in cases:
        records, score = _run_one_case(client, case, profile_id=profile_id, timeout_s=timeout_s)
        try:
            _save_transcript(transcripts, case.id, records)
        except OSError as exc:
            print(f"case {case.id}: could not save its transcript: {exc}", file=sys.stderr)
        scores.append(score)
        print(f"{case.id} ({case.cls}): {'pass' if score.passed else 'fail'}")
    return scores


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Primer working-principles evaluation.")
    parser.add_argument("--base-url", required=True, help="the API base URL")
    parser.add_argument("--token-file", required=True, help="a file holding the bearer token (never on the command line)")
    parser.add_argument("--profile-id", required=True, help="the model profile id the sessions run on")
    parser.add_argument("--label", required=True, help="this run's label (baseline or treatment)")
    parser.add_argument("--out", default="principles-report", help="the report directory")
    parser.add_argument("--cases", default=None, help="a cases file (default: the one next to this script)")
    parser.add_argument("--timeout", type=float, default=900.0, help="per-turn timeout in seconds")
    args = parser.parse_args(argv)

    cases_path = Path(args.cases) if args.cases else Path(__file__).resolve().parent / "primer_principles_eval_cases.json"
    cases = load_cases(cases_path)

    token = Path(args.token_file).read_text(encoding="utf-8").strip()
    outdir = Path(args.out) / args.label
    transcripts = outdir / "transcripts"
    transcripts.mkdir(parents=True, exist_ok=True)

    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(base_url=args.base_url, headers=headers, timeout=60.0) as client:
        scores = _run_cases(
            client, cases, profile_id=args.profile_id, timeout_s=args.timeout, transcripts=transcripts,
        )

        runs = {args.label: scores}
        summary = summarize(runs)
        (outdir / "results.json").write_text(
            json.dumps(
                {
                    "label": args.label,
                    "summary": summary,
                    "cases": [
                        {
                            "case_id": s.case_id,
                            "cls": s.cls,
                            "passed": s.passed,
                            "unmet": s.unmet,
                            "tool_calls": s.tool_calls,
                            "forbidden_calls": s.forbidden_calls,
                            "final_reply": s.final_reply,
                        }
                        for s in scores
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        (outdir / "report.md").write_text(render_markdown(summary, runs), encoding="utf-8")
        print(f"report written to {outdir / 'report.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
