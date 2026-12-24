"""The growth check counts what it says it counts, and fails only above a limit."""

import pytest

from scripts import check_growth

SAMPLE = '''"""Module text.

Review fix: this line counts.
"""

# RFC 7807 § 3 does not count, and neither does a review of the plan.
# Phase 2: a step label does not count.
# Phase 2 of the plan counts.
# ticket 01a00000 counts
# spec section 4 counts
# pull request #1234 counts
LABEL = "ticket 01a00000 in a string does not count"


def short():
    return 1  # Task 7 counts


def long():
''' + "    x = 1\n" * check_growth.LONG_FUNCTION + "\n" * check_growth.LONG_FILE
FOUND = [6, 1, 1]


@pytest.mark.parametrize("which", [0, 1, 2])
@pytest.mark.parametrize(("room", "code"), [(0, 0), (1, 0), (-1, 1)])
def test_counts_and_limits(tmp_path, monkeypatch, capsys, which, room, code):
    for base in check_growth.ROOTS:
        (tmp_path / base).mkdir(parents=True)
    (tmp_path / "primer" / "sample.py").write_text(SAMPLE, encoding="utf-8")
    assert list(check_growth.count(tmp_path).values()) == FOUND

    numbers = [n + room * (i == which) for i, n in enumerate(FOUND)]
    limits = dict(zip(check_growth.LIMITS, numbers, strict=True))
    monkeypatch.setattr(check_growth, "LIMITS", limits)
    assert check_growth.main(tmp_path) == code
    assert ("lower the limit" in capsys.readouterr().out) == (room > 0)
