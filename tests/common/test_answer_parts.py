"""The plain markdown form of an answer's parts."""

from __future__ import annotations

import pytest

from primer.common.answer_parts import plain_answer

# None: the very same text comes back.
_ROWS = [
    (
        "callout",
        '<Callout type="warn" title="Careful">\n  Do not restart it.\n</Callout>',
        "**Careful**\n\nDo not restart it.",
    ),
    (
        "card between lines",
        'Before:\n<Card title="Build">\nPassed.\n</Card>\nAfter.',
        "Before:\n\n**Build**\n\nPassed.\n\nAfter.",
    ),
    (
        "parts inside parts",
        '<Columns>\n  <Card title="A">one</Card>\n  <Details summary="Log">two</Details>\n</Columns>',
        "**A**\n\none\n\n**Log**\n\ntwo",
    ),
    (
        "steps are numbered",
        '<Steps>\n<Step title="Build">\nRun it.\n</Step>\n<Step title="Ship">Push.</Step>\n</Steps>',
        "1. **Build**\n\n   Run it.\n\n2. **Ship**\n\n   Push.",
    ),
    (
        "tabs",
        '<Tabs><Tab label="macOS">brew install it</Tab></Tabs>',
        "**macOS**\n\nbrew install it",
    ),
    ("a stat", '<Stat label="Passed" value={412} />', "Passed: 412"),
    (
        "stats in a row",
        '<Stat label="Passed" value={412} />\n<Stat label="Failed">0</Stat>',
        "- Passed: 412\n- Failed: 0",
    ),
    ("progress", '<Progress label="Tests" value={3} max={4} />', "Tests: 75%"),
    (
        "a connect tag",
        '<Connect toolset="kb" />',
        "Sign in to kb in the console: Toolsets > kb > Connect",
    ),
    ("a connect tag without a toolset", "<Connect />", None),
    ("badge", 'It is <Badge tone="ok">live</Badge> now.', "It is live now."),
    (
        "replies",
        "Next?\n<Reply>Run the tests</Reply>\n<Reply>Stop here</Reply>",
        "Next?\n- Run the tests\n- Stop here",
    ),
    (
        "replies on one line",
        "Next?\n\n<Reply>Merge it</Reply> <Reply>Wait</Reply>\n\nBye",
        "Next?\n\n- Merge it\n- Wait\n\nBye",
    ),
    ("a reply in a sentence", "Say <Reply>yes</Reply> <Reply>or no</Reply>.", "Say yes or no."),
    (
        "table",
        '<Table data={[{name: "a|b", ok: true}, {name: "c", ok: false}]} />',
        "| name | ok |\n| --- | --- |\n| a\\|b | true |\n| c | false |",
    ),
    (
        "chart",
        '<Chart title="Runs" data={[["mon", 3], ["tue", 5]]} columns={["day", "runs"]} />',
        "**Runs**\n\n| day | runs |\n| --- | --- |\n| mon | 3 |\n| tue | 5 |",
    ),
    ("one blank line around a block", "a\n\n\n<Card>b</Card>\n\n\nc", "a\n\nb\n\nc"),
    (
        "a value that is no literal",
        '<Stat label="n" value={count + 1} />',
        "n: {count + 1}",
    ),
    ("an unknown tag", "<Note>hi</Note> <Badge>new</Badge>", "<Note>hi</Note> new"),
    ("deeper than ten", "<Card>" * 11 + "x" + "</Card>" * 11, "<Card>x</Card>"),
    ("no part", "Plain **markdown**, and a < b.", None),
    ("in a fence", '```\n<Card title="x">y</Card>\n```', None),
    ("in a code span", "Write `<Badge>x</Badge>` here.", None),
    ("in a code span of two backticks", "Write `` <Badge>`x`</Badge> `` here.", None),
    ("a closing tag alone", "</Card>", None),
    ("never closed", '<Card title="x">\nbody', None),
    ("broken", "<Card title=>x</Card>", None),
    ("a block part in a line of text", 'Text <Card title="x">y</Card>', None),
    ("no usable data", "<Table data={rows} />", None),
    ("nothing to say", "<Card></Card>", None),
    (
        "openers that never close end the reading",
        "<Card a={\n" * 2000 + "<Badge>ok</Badge>",
        None,
    ),
]


@pytest.mark.parametrize(
    ("source", "expected"), [row[1:] for row in _ROWS], ids=[row[0] for row in _ROWS]
)
def test_plain_answer(source: str, expected: str | None) -> None:
    plain = plain_answer(source)
    if expected is None:
        assert plain is source
    else:
        assert plain == expected
