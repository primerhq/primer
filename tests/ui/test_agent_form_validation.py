"""The agent form says what is wrong before it posts, and the status strip does not print a developer line (ADM-14 and ADM-15 of the 2026-10-08 admin review).

ADM-14: ``Bad Name!`` was accepted as an agent id (``POST /v1/agents`` answered 201; the model had no id pattern), and one press of Create on an empty form made a nameless agent whose
description the form had quietly replaced with ``(no description)``. An id is permanent and sits in URLs and in references, so a typo can only be fixed by delete and recreate, and a
description is how OTHER agents find an agent. The backend now enforces the same two rules on create (ticket 01a11c1c; the last section pins that the two are one rule); the id is checked when CREATING only (an existing agent's id is locked), the description when creating AND when editing:

* the id is optional (the backend assigns ``agent-<hex>`` when it is blank), but when it is typed it is lowercase letters, digits, hyphens and single underscores (two in a row are
  the separator of a scoped tool id, ``<toolset>__<tool>``), starting with a letter or digit,
  at most 63 characters, so it needs no URL escaping and cannot be mistaken for something else; surrounding spaces are not part of it and a whitespace-only id is a blank one (it used to be
  sent as the id ``"  "``, which the server then accepted);
* the description is required, on create AND on edit: clearing it on an existing agent used to save the literal "(no description)", and what is sent is the TRIMMED description (the lead's review
  of #566).

The messages go into the form's existing ``fieldErrors`` map under the server's own paths (``body.id``, ``body.description``), so a client refusal and a server 422 share one display, and a
server 422 on ``body.id`` finally has somewhere to show (it had no field).

ADM-15: the strip under "All references resolve" printed ``GET /v1/agents/<id>/status · last checked just now · polled every 30s``: the HTTP verb and path of an endpoint and a poll interval,
and "just now" was a fixed string. It now says that the check runs by itself while the window is open, and keeps the endpoint and interval in a tooltip.

``AG_validateNewAgent`` is pure and runs in MiniRacer on the real source; the form is JSX, so how it uses it is a source check, and ``tests/ui_e2e/test_agent_form_journey.py`` drives the real form.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = (ROOT / "ui" / "components" / "agents.jsx").read_text(encoding="utf-8")

_OPEN_CONTEXTS: list = []


@pytest.fixture(autouse=True)
def _close_isolates():
    yield
    while _OPEN_CONTEXTS:
        _OPEN_CONTEXTS.pop().close()


def _check(id_: str, description: str) -> dict:
    from py_mini_racer import MiniRacer

    start = SRC.index("function AG_validateNewAgent(")
    end = SRC.index("\n}\n", start) + 3
    ctx = MiniRacer()
    _OPEN_CONTEXTS.append(ctx)
    ctx.eval(SRC[start:end])
    return json.loads(ctx.eval(f"JSON.stringify(AG_validateNewAgent({json.dumps(id_)}, {json.dumps(description)}))"))


# ---- the id ---------------------------------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("id_", ["", "refund-triage", "my_agent_1", "a", "0day", "ag-u0007-ab12cd34", "a" * 63])
def test_a_blank_or_well_formed_id_is_accepted(id_: str) -> None:
    assert "body.id" not in _check(id_, "does a thing")


@pytest.mark.parametrize("id_", ["Bad Name!", "RefundTriage", "refund triage", "-leading", "_leading", "refund/triage", "refund.triage", "naïve", "a" * 64])
def test_an_id_that_would_need_escaping_or_is_ambiguous_is_refused_with_the_rule(id_: str) -> None:
    message = _check(id_, "does a thing")["body.id"]

    assert "lowercase letters, digits, hyphens and underscores" in message
    assert "refund-triage" in message, "the message carries an example"
    assert "cannot change" in message, "and says why it matters now: the name is permanent"


@pytest.mark.parametrize("id_", ["a__b", "acme__assistant", "x___y", "ends__"])
def test_two_underscores_in_a_row_are_refused_because_they_separate_a_scoped_tool_id(id_: str) -> None:
    """Two underscores in a row are the separator of a scoped tool id (``<toolset>__<tool>``): a REST-created ``acme__assistant`` would read as the tool ``assistant`` of toolset ``acme``."""
    message = _check(id_, "does a thing")["body.id"]

    assert "scoped tool id" in message, message


def test_surrounding_spaces_are_not_part_of_the_id() -> None:
    assert "body.id" not in _check("  refund-triage  ", "does a thing")


def test_a_whitespace_only_id_is_a_blank_one_not_an_id_of_spaces() -> None:
    """The form used to send it as the id ``"  "`` and the server accepted it."""
    assert "body.id" not in _check("   ", "does a thing")


# ---- the description ------------------------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("description", ["", "   ", "\n\t "])
def test_a_missing_description_is_refused_with_the_reason(description: str) -> None:
    message = _check("refund-triage", description)["body.description"]

    assert "Describe" in message and "other agents" in message


def test_a_description_is_accepted() -> None:
    assert "body.description" not in _check("refund-triage", "Triages refund requests")


def test_an_empty_form_reports_the_description_and_nothing_about_the_id() -> None:
    """One press of Create on an empty form: the id is optional (the backend assigns one), the description is not."""
    assert list(_check("", "")) == ["body.description"]


def test_both_problems_are_reported_together() -> None:
    assert sorted(_check("Bad Name!", "")) == ["body.description", "body.id"]


# ---- the form -------------------------------------------------------------------------------------------------------------------------------------------------


def _modal() -> str:
    start = SRC.index("function AG_NewAgentModal(")
    return SRC[start:SRC.index("function AG_StatusPanel(", start)]


def test_creating_and_editing_both_check_before_they_post_and_only_creating_checks_the_id() -> None:
    body = _modal()
    submit = body[body.index("const submit = async () => {"):]

    # the refusal also calls refused(): it brings the first message into view (review of #779, required fix 3; tests/ui/test_agent_refusal_reveal.py)
    # Soft compaction on without a threshold joins the same refusal (compaction controls Task 6): the threshold is
    # required by the model, and the message sits under its field like the others. The pin allows comments between
    # the statements (not code): a second check in between is a behaviour this test would have to see.
    gap = r'(?://[^\n]*\n\s*|\s)*'
    check = re.search(
        r'const problems = AG_validateNewAgent\(isEdit \? "" : id, description\);'
        + gap
        + r'if \(softCompactionOn && softCompactionThreshold\.trim\(\) === ""\) \{'
        + gap
        + r'problems\["body\.soft_compaction\.trigger_ratio"\] = [^;]+;'
        + gap
        + r'\}'
        + gap
        + r'if \(Object\.keys\(problems\)\.length\) \{ setFieldErrors\(problems\); refused\(\); return; \}',
        submit,
    )
    assert check, "both modes stop on a refusal (including soft compaction on without a threshold), and an edit passes a blank id so only its description is checked"
    assert "if (!isEdit) {\n      const problems" not in submit, "the check is no longer create-only"
    assert check.start() < submit.index("body = {"), "before the body is built, so nothing is sent"
    assert check.start() < submit.index("await "), "and before any request"


def test_the_description_sent_is_the_trimmed_one_and_no_placeholder_is_ever_substituted() -> None:
    """A typed description is trimmed; one the operator did not touch on an edit goes back as stored (audit G3-05, pinned by behaviour in
    tests/ui/test_agent_form_body.py)."""
    body = _modal()

    assert "description: isEdit && description === existing.description ? existing.description : description.trim()," in body
    assert '"(no description)"' not in body, "a blank description is refused, not replaced by a placeholder that is then saved"


def test_an_edit_that_clears_the_description_is_refused_and_one_that_keeps_it_is_not() -> None:
    """What the edit path passes to the check: a blank id (an existing agent's id is locked), so only the description can be refused."""
    assert list(_check("", "")) == ["body.description"]
    assert _check("", "an existing description") == {}


def test_the_id_sent_is_the_trimmed_one() -> None:
    body = _modal()

    assert "(id.trim() ? { id: id.trim() } : {})" in body, "a whitespace-only id is omitted, so the backend assigns one"
    assert "(id ? { id } : {})" not in body


def test_each_field_shows_its_message_and_drops_it_when_edited() -> None:
    body = _modal()

    for key, field in (("body.id", "id"), ("body.description", "description")):
        assert f'AG_fieldError(fieldErrors, "{key}")' in body, f"{key} has a place to show (the kit field's error, under its control)"
        assert re.search(r"set" + field.capitalize() + r"\(e\.target\.value\);\s*setFieldErrors\(\(m\) => \(\{ \.\.\.m, \"" + re.escape(key) + r"\": undefined \}\)\);", body), f"typing in {field} clears its message"


# ---- ADM-15 ------------------------------------------------------------------------------------------------------------------------------------------------------


def test_the_status_strip_does_not_print_the_endpoint_or_the_poll_interval() -> None:
    panel = SRC[SRC.index("function AG_StatusPanel("):]
    panel = panel[:panel.index("{issues.length > 0 && (")]

    visible = re.sub(r"title=\{`[^`]*`\}|title=\"[^\"]*\"", "", panel)
    assert "GET /v1/agents" not in visible and "polled every" not in visible and "last checked just now" not in visible, "no HTTP verb, path or fixed 'just now' in the visible text"
    assert "Checked automatically while this window is open" in panel
    assert "polled every 30s" in panel, "the technical detail is kept, in a tooltip"
    assert re.search(r'title=\{`GET /v1/agents/\$\{id\}/status, polled every 30s`\}', panel)


# ---- the console's rule and the backend's are one rule (ticket 01a11c1c) ------------------------------------------------------------------------------------------


def test_the_console_id_pattern_is_the_backends_pattern() -> None:
    """The form's regex is a copy of the backend's ``AGENT_ID_PATTERN`` (the backend now enforces it on create); a change to either must turn this red."""
    from primer.agent.agent_checks import AGENT_ID_PATTERN

    literal = re.search(r"if \(name && !/(.+)/\.test\(name\)\)", SRC)
    assert literal, "AG_validateNewAgent no longer tests the typed name against a regex literal"
    assert literal.group(1) == AGENT_ID_PATTERN


@pytest.mark.parametrize(
    "id_",
    ["refund-triage", "a", "0day", "my_agent_1", "a" * 63, "a" * 64, "Bad Name!", "RefundTriage", "-lead", "_lead", "a/b", "a.b", "naïve", "a__b", "", "   ", "  refund-triage  "],
)
def test_the_console_and_the_backend_accept_and_refuse_the_same_ids(id_: str) -> None:
    """What the form sends is the TRIMMED id, and a blank one is left out (the backend generates it): on that, the two agree."""
    from primer.agent.agent_checks import AGENT_ID_PATTERN

    sent = id_.strip()
    backend_refuses = bool(sent) and re.fullmatch(AGENT_ID_PATTERN, sent) is None

    assert ("body.id" in _check(id_, "does a thing")) == backend_refuses


# ---- the compaction knobs: the form's refusal and the model's bound are one rule -----------------------------------------------------------------------


def _refuses(helper: str, text: str) -> bool:
    """The form's number-input refusal helper, run for real in V8 on the real source (empty text is never refused: it keeps the runtime default)."""
    from py_mini_racer import MiniRacer

    start = SRC.index(f"function {helper}(")
    end = SRC.index("\n}\n", start) + 3
    ctx = MiniRacer()
    _OPEN_CONTEXTS.append(ctx)
    ctx.eval(SRC[start:end])
    return bool(ctx.eval(f"{helper}({json.dumps(text)})"))


def _model_accepts(field: str, value) -> bool:
    from pydantic import ValidationError

    from primer.model.agent import Agent, AgentModel

    try:
        Agent(id="agent-x", description="d", model=AgentModel(profile_id="prof-1"), **{field: value})
    except ValidationError:
        return False
    return True


def test_the_inputs_wire_their_own_refusal_helper() -> None:
    """The ratio input is guarded by the unit-interval helper and the two prune thresholds by the whole-number helper,
    each with the message that names the rule the model enforces."""
    assert 'numberHandlers("body.compaction_trigger_ratio", setCompactionTriggerRatio, "Enter a number between 0 and 1, or leave it empty for the default.", AG_outsideUnitInterval)' in SRC
    assert 'numberHandlers("body.compaction_prune_per_output_tokens", setCompactionPrunePerOutput, "Enter a whole number, or leave it empty for the default.", AG_underOne)' in SRC
    assert 'numberHandlers("body.compaction_prune_total_threshold", setCompactionPruneTotal, "Enter a whole number, or leave it empty for the default.", AG_underOne)' in SRC
    assert 'numberHandlers("body.soft_compaction.trigger_ratio", setSoftCompactionThreshold, "Enter a number of 1 to 99 percent, or turn soft compaction off.", AG_outsidePercentInterval)' in SRC


@pytest.mark.parametrize("text", ["", "0", "0.05", "0.4", "1", "1.5", "-1", "2"])
def test_the_console_and_the_backend_agree_on_the_compaction_trigger_ratio(text: str) -> None:
    """The form sends Number(text) (or null for a blank field) and the model keeps the ratio in (0, 1]: on that,
    the form's refusal and the model's 422 are one rule, so a value the form shows an error for is one the server
    would refuse, and a value it sends is one the server accepts."""
    sent = None if text.strip() == "" else float(text)
    assert _refuses("AG_outsideUnitInterval", text) is not _model_accepts("compaction_trigger_ratio", sent), text


@pytest.mark.parametrize("text", ["", "0", "0.5", "1", "1.9", "8000", "-1"])
def test_the_console_and_the_backend_agree_on_the_prune_thresholds(text: str) -> None:
    """The form floors the number it sends (a limit of 0.5 whole numbers is 0, and 0 is not a threshold) and the
    model keeps the thresholds at 1 or more: the form's refusal and the model's 422 are one rule on the sent value."""
    from math import floor

    sent = None if text.strip() == "" else floor(float(text))
    for field in ("compaction_prune_per_output_tokens", "compaction_prune_total_threshold"):
        assert _refuses("AG_underOne", text) is not _model_accepts(field, sent), (field, text)


# ---- the soft compaction threshold: a percent that must land in (0, 100) ---------------------------------------------------------------------


@pytest.mark.parametrize("text", ["", "0", "0.5", "1", "50", "99", "100", "100.5", "150", "-1"])
def test_the_soft_threshold_helper_keeps_the_ratio_in_the_open_unit_interval(text: str) -> None:
    """The threshold is a percent of the context and the form sends percent / 100: the model keeps the ratio in
    (0, 1) with both ends open, so 0 and 100 percent save 0 and 1 and are refused, and a blank field is no number
    (it is refused as missing when the switch is on, not here). The below-the-hard-trigger half of the model's rule
    is the server's and arrives as a field error (test_agent_form_errors)."""
    if text.strip() == "":
        assert _refuses("AG_outsidePercentInterval", text) is False
    else:
        assert _refuses("AG_outsidePercentInterval", text) is not (0 < float(text) < 100), text


@pytest.mark.parametrize("text", ["0.5", "1", "50", "80"])
def test_a_soft_threshold_the_form_sends_is_one_the_model_accepts(text: str) -> None:
    """Every value the form does NOT refuse (up to the hard trigger the form defers to the server) is one the model
    accepts: percent / 100 in (0, 0.9) with the model's default hard trigger."""
    assert _model_accepts("soft_compaction", {"trigger_ratio": float(text) / 100}), text
