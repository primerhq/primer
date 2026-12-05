"""Heading anchors: the ``#anchor`` form of a page's markdown headings.

Runbooks work, task 1. ``page_anchors`` is the one implementation the
``runbook.parts`` validation and ``system__wiki_read``'s anchor reads (task 2)
share, so a heading's anchor is stable across both.
"""
from __future__ import annotations

from primer.knowledge.wiki.anchors import heading_anchor, page_anchors


def test_a_plain_title_lowercases_and_hyphenates():
    assert heading_anchor("Find skills") == "find-skills"


def test_every_run_of_punctuation_becomes_one_hyphen():
    assert heading_anchor("Harvest a skill (given a link)") == "harvest-a-skill-given-a-link"


def test_a_title_with_no_letters_or_digits_is_section():
    assert heading_anchor("***") == "section"


def test_page_anchors_gives_each_heading_its_anchor_level_and_line():
    body = "# T\n\nintro\n## Steps\n\none\n## Steps\n\nmore\n### Detail\n"
    assert page_anchors(body) == [
        ("t", 1, 0),
        ("steps", 2, 3),
        ("steps-1", 2, 6),
        ("detail", 3, 9),
    ]


def test_a_third_repeat_of_an_anchor_takes_minus_two():
    body = "## Steps\nx\n## Steps\nx\n## Steps\n"
    assert [anchor for anchor, _level, _line in page_anchors(body)] == ["steps", "steps-1", "steps-2"]


def test_headings_inside_a_fenced_block_are_not_headings():
    body = "# T\n\n```sh\n# a comment\n## not a heading\n```\n\n## Real\n"
    assert page_anchors(body) == [("t", 1, 0), ("real", 2, 7)]


def test_a_line_that_is_not_an_atx_heading_is_not_a_heading():
    body = "#tag\n1. # not\n##\n## Real\n"
    assert page_anchors(body) == [("real", 2, 3)]
