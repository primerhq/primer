"""On Windows only the tests named here may be skipped: any other skip fails the run, so that no Windows behaviour
goes unchecked without anybody seeing it."""

from __future__ import annotations

import sys

import pytest

# Each of these needs something only Unix has.
NEEDS_UNIX = frozenset(
    {
        "test_ops.py::test_write_file_sets_mode",  # permission bits
        "test_ops.py::test_write_file_preserves_mode",  # permission bits
        "test_ops_protocol_1_8.py::test_search_skips_a_fifo_instead_of_blocking",  # FIFOs
    }
)

_unlisted: list[str] = []


def pytest_runtest_logreport(report: pytest.TestReport | pytest.CollectReport) -> None:
    if sys.platform == "win32" and report.skipped and report.nodeid.rsplit("/", 1)[-1] not in NEEDS_UNIX:
        _unlisted.append(report.nodeid)


pytest_collectreport = pytest_runtest_logreport  # for a module that is skipped as a whole


def pytest_sessionfinish(session: pytest.Session) -> None:
    if _unlisted:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    if _unlisted:
        terminalreporter.write_line(
            "Skipped on Windows and not listed in runtime/tests/conftest.py: " + ", ".join(_unlisted), red=True
        )
