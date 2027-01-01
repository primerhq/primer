"""On Windows only the tests named here may be skipped: any other skip fails the run, so that no Windows behaviour
goes unchecked without anybody seeing it."""

from __future__ import annotations

import sys

import pytest

# Each of these needs something only Unix has.
NEEDS_UNIX = frozenset(
    {
        # the runtime shows no browser off POSIX
        "test_browser_op.py::test_a_picture_is_passed_on_and_the_viewer_confirms_it",
        "test_browser_op.py::test_a_command_answers_with_the_tools_data_or_its_words",
        "test_browser_op.py::test_each_watcher_has_a_stream_of_its_own",
        "test_browser_op.py::test_the_stream_says_closed_when_the_tool_goes",
        "test_browser_op.py::test_a_dropped_connection_leaves_no_task_and_no_open_socket",
        "test_browser_op.py::test_what_is_too_large_is_left_out_and_the_connection_stays",
        "test_browser_op.py::test_a_command_gets_its_sessions_browser_and_its_own_env_wins",
        "test_ops.py::test_write_file_sets_mode",  # permission bits
        "test_ops.py::test_write_file_preserves_mode",  # permission bits
        "test_ops_protocol_1_8.py::test_search_skips_a_fifo_instead_of_blocking",  # FIFOs
        # signals, process groups and ps
        "test_parent_pipe.py::test_token_from_stdin_stops_when_stdin_ends",
        "test_parent_pipe.py::test_a_child_reading_stdin_gets_nothing_of_ours",
        "test_parent_pipe.py::test_the_token_is_in_neither_ps_nor_the_environment_file",
        "test_parent_pipe.py::test_a_second_runtime_does_not_keep_the_firsts_pipe_open",
        "test_parent_pipe.py::test_sigkill_of_the_parent_ends_the_runtime_and_its_command",
        "test_parent_pipe.py::test_a_stopping_runtime_ends_what_finished_commands_left_running[sigterm]",
        "test_parent_pipe.py::test_a_stopping_runtime_ends_what_finished_commands_left_running[the parent gone]",
        "test_parent_pipe.py::test_a_runtime_without_a_parent_pipe_leaves_them_running",
        "test_parent_pipe.py::test_a_runtime_without_a_parent_pipe_keeps_no_command_groups",
        "test_parent_pipe.py::test_a_command_group_is_kept_only_while_something_in_it_lives",
        "test_parent_pipe.py::test_a_group_that_ends_by_itself_is_forgotten_without_another_command",
        "test_spawn_cancel.py::test_an_exec_cancelled_while_it_starts_leaves_nothing_running[1]",
        "test_spawn_cancel.py::test_an_exec_cancelled_while_it_starts_leaves_nothing_running[2]",
        "test_spawn_cancel.py::test_a_second_cancel_while_the_group_is_being_stopped_leaves_nothing_running",
        "test_spawn_cancel.py::test_a_terminal_cancelled_while_it_starts_leaves_nothing_running_or_open[1]",
        "test_spawn_cancel.py::test_a_terminal_cancelled_while_it_starts_leaves_nothing_running_or_open[2]",
        "test_spawn_cancel.py::test_an_exec_a_client_stops_while_it_starts_leaves_nothing_running[cancel]",
        "test_spawn_cancel.py::test_an_exec_a_client_stops_while_it_starts_leaves_nothing_running[close]",
        "test_spawn_cancel.py::test_an_exec_a_client_stops_while_it_starts_leaves_nothing_running[cancel+close]",
        "test_spawn_cancel.py::test_a_terminal_a_client_closes_while_it_starts_is_hung_up[cancel]",
        "test_spawn_cancel.py::test_a_terminal_a_client_closes_while_it_starts_is_hung_up[close]",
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
