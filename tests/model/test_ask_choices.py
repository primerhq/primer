"""The answer shape of an ``ask_user`` prompt with ``choices``.

A choices question is answered with ``{"choices": [<label>, ...], "other":
<text> | null}``. The console builds that object directly; a chat channel
builds it from the person's reply (a number, or numbers separated by
commas or spaces when the question allows several).
``validate_choices_answer`` enforces the rules the respond route answers
422 for; ``parse_choices_reply`` reads one text reply into the same object.
"""

from __future__ import annotations

import pytest

from primer.model.ask_choices import (
    ChoicesAnswerRefusedError,
    parse_choices_reply,
    validate_choices_answer,
)


def _choices(*labels: str, desc: dict[str, str] | None = None) -> list[dict]:
    out = []
    for label in labels:
        item: dict = {"label": label}
        if desc and label in desc:
            item["description"] = desc[label]
        out.append(item)
    return out


CHOICES = _choices("Blue", "Green", "Red", desc={"Blue": "the safe one"})


class TestValidateChoicesAnswer:
    def test_a_single_pick_is_valid(self):
        validate_choices_answer(
            {"choices": ["Blue"], "other": None}, CHOICES,
            multiple=False, allow_other=True,
        )

    def test_other_alone_is_valid(self):
        validate_choices_answer(
            {"choices": [], "other": "teal, please"}, CHOICES,
            multiple=False, allow_other=True,
        )

    def test_fewer_keys_is_valid(self):
        validate_choices_answer({"choices": ["Green"]}, CHOICES,
                                multiple=True, allow_other=False)

    def test_multiple_picks_need_multiple_true(self):
        with pytest.raises(ValueError, match="single"):
            validate_choices_answer(
                {"choices": ["Blue", "Green"], "other": None}, CHOICES,
                multiple=False, allow_other=True,
            )

    def test_multiple_picks_are_valid_when_multiple(self):
        validate_choices_answer(
            {"choices": ["Blue", "Red"]}, CHOICES, multiple=True, allow_other=True,
        )

    def test_other_plus_a_pick_is_fine_only_when_multiple(self):
        validate_choices_answer(
            {"choices": ["Blue"], "other": "and teal"}, CHOICES,
            multiple=True, allow_other=True,
        )
        with pytest.raises(ValueError, match="single"):
            validate_choices_answer(
                {"choices": ["Blue"], "other": "and teal"}, CHOICES,
                multiple=False, allow_other=True,
            )

    def test_unknown_label_is_refused(self):
        with pytest.raises(ValueError, match="not one of"):
            validate_choices_answer(
                {"choices": ["Yellow"]}, CHOICES, multiple=False, allow_other=True,
            )

    def test_a_repeated_label_is_refused(self):
        with pytest.raises(ValueError, match="twice"):
            validate_choices_answer(
                {"choices": ["Blue", "Blue"]}, CHOICES, multiple=True, allow_other=True,
            )

    def test_an_empty_answer_is_refused(self):
        for body in ({}, {"choices": [], "other": None}, {"choices": [], "other": "   "}):
            with pytest.raises(ValueError, match="at least one"):
                validate_choices_answer(body, CHOICES, multiple=True, allow_other=True)

    def test_other_is_refused_when_the_question_has_none(self):
        with pytest.raises(ValueError, match="write-your-own"):
            validate_choices_answer(
                {"choices": [], "other": "teal"}, CHOICES,
                multiple=False, allow_other=False,
            )

    def test_other_must_be_a_string_or_null(self):
        with pytest.raises(ValueError, match="string"):
            validate_choices_answer(
                {"choices": [], "other": 7}, CHOICES, multiple=False, allow_other=True,
            )

    def test_choices_must_be_a_list_of_labels(self):
        for bad in ("Blue", ["Blue", 3]):
            with pytest.raises(ValueError, match="list of"):
                validate_choices_answer(
                    {"choices": bad}, CHOICES, multiple=False, allow_other=True,
                )

    def test_extra_keys_are_refused(self):
        with pytest.raises(ValueError, match="only carry"):
            validate_choices_answer(
                {"choices": ["Blue"], "other": None, "notes": "x"}, CHOICES,
                multiple=False, allow_other=True,
            )

    def test_a_non_object_answer_is_refused(self):
        with pytest.raises(ValueError, match="object"):
            validate_choices_answer("Blue", CHOICES, multiple=False, allow_other=True)

    def test_the_returned_answer_normalises_a_blank_other_to_null(self):
        # A pick plus whitespace-only other: the resumed tool result must
        # carry other: null, not the blank text.
        answer = validate_choices_answer(
            {"choices": ["Blue"], "other": "   "}, CHOICES,
            multiple=False, allow_other=True,
        )
        assert answer == {"choices": ["Blue"], "other": None}

    def test_the_returned_answer_strips_other(self):
        answer = validate_choices_answer(
            {"choices": ["Green"], "other": "  teal, please  "}, CHOICES,
            multiple=True, allow_other=True,
        )
        assert answer == {"choices": ["Green"], "other": "teal, please"}

    def test_the_returned_answer_carries_both_keys(self):
        # An answer posted without the other key still resumes as the full
        # {choices, other} shape.
        answer = validate_choices_answer(
            {"choices": ["Red"]}, CHOICES, multiple=True, allow_other=False,
        )
        assert answer == {"choices": ["Red"], "other": None}


class TestParseChoicesReply:
    def test_a_number_picks_that_choice(self):
        answer, notice = parse_choices_reply("2", CHOICES, multiple=False, allow_other=True)
        assert answer == {"choices": ["Green"], "other": None}
        assert notice is None

    def test_numbers_are_parsed_in_presentation_order(self):
        answer, _ = parse_choices_reply("3, 1", CHOICES, multiple=True, allow_other=True)
        assert answer == {"choices": ["Red", "Blue"], "other": None}

    def test_a_repeated_number_is_picked_once(self):
        answer, _ = parse_choices_reply("1, 1", CHOICES, multiple=True, allow_other=True)
        assert answer == {"choices": ["Blue"], "other": None}

    def test_text_is_other_when_allowed(self):
        answer, _ = parse_choices_reply("teal, please", CHOICES,
                                        multiple=False, allow_other=True)
        assert answer == {"choices": [], "other": "teal, please"}

    def test_text_is_refused_when_not_allowed(self):
        answer, notice = parse_choices_reply("teal, please", CHOICES,
                                             multiple=False, allow_other=False)
        assert answer is None
        assert "number" in notice

    def test_an_out_of_range_number_is_refused_even_when_other_is_allowed(self):
        answer, notice = parse_choices_reply("4", CHOICES, multiple=False, allow_other=True)
        assert answer is None
        assert notice

    def test_zero_is_not_a_choice(self):
        answer, _ = parse_choices_reply("0", CHOICES, multiple=False, allow_other=False)
        assert answer is None

    def test_two_numbers_on_a_single_question_are_refused(self):
        answer, notice = parse_choices_reply("1, 2", CHOICES, multiple=False, allow_other=True)
        assert answer is None
        assert "single" in notice

    def test_blank_is_refused(self):
        answer, _ = parse_choices_reply("   ", CHOICES, multiple=False, allow_other=True)
        assert answer is None

    def test_a_mixed_reply_falls_back_to_other(self):
        answer, _ = parse_choices_reply("1 and maybe teal", CHOICES,
                                        multiple=True, allow_other=True)
        assert answer == {"choices": [], "other": "1 and maybe teal"}

    def test_the_refusal_error_carries_its_notice(self):
        err = ChoicesAnswerRefusedError("Please answer with a number.")
        assert err.notice == "Please answer with a number."
