"""The growth check counts what it says it counts, and fails only above a limit."""

import pytest

from scripts import check_growth

SAMPLE = '''"""Module text.

Review fix: this line counts.
"""

# RFC 7807 § 3 does not count, and neither does a review of the plan.
LABEL = "ticket 01a12171 in a string does not count"


def short():
    return 1  # Task 7 counts


def long():
''' + "    x = 1\n" * check_growth.LONG_FUNCTION + "\n" * check_growth.LONG_FILE


@pytest.mark.parametrize(("room", "code"), [(0, 0), (1, 0), (-1, 1)])
def test_counts_and_limits(tmp_path, monkeypatch, capsys, room, code):
    for base in check_growth.ROOTS:
        (tmp_path / base).mkdir(parents=True)
    (tmp_path / "primer" / "sample.py").write_text(SAMPLE, encoding="utf-8")
    assert list(check_growth.count(tmp_path).values()) == [2, 1, 1]

    limits = dict(zip(check_growth.LIMITS, (2 + room, 1, 1), strict=True))
    monkeypatch.setattr(check_growth, "LIMITS", limits)
    assert check_growth.main(tmp_path) == code
    assert ("lower the limit" in capsys.readouterr().out) == (room > 0)
