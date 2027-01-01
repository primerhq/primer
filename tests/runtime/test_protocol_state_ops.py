from primer.workspace.runtime.protocol import OpName, PROTOCOL_VERSION
import primer_runtime.protocol as rt_protocol


def test_state_op_names_present_platform():
    assert OpName.STATE_COMMIT == "state_commit"
    assert OpName.STATE_READ == "state_read"
    assert OpName.STATE_HISTORY == "state_history"


def test_state_op_names_present_runtime():
    assert rt_protocol.OpName.STATE_COMMIT == "state_commit"
    assert rt_protocol.OpName.STATE_READ == "state_read"
    assert rt_protocol.OpName.STATE_HISTORY == "state_history"


def test_protocol_version_is_1_10_in_both_copies_and_the_server():
    # Both protocol copies and the server's own constant, which the hello answer reports and a client's capability
    # checks read. Same major as every 1.x peer, so they stay compatible: a client sends a newer op only to a runtime
    # that reports it.
    from primer_runtime import server

    assert PROTOCOL_VERSION == "1.10"
    assert rt_protocol.PROTOCOL_VERSION == "1.10"
    assert server.PROTOCOL_VERSION == "1.10"


def test_exec_cancel_op_present_in_both_copies():
    assert OpName.EXEC_CANCEL == "exec_cancel"
    assert rt_protocol.OpName.EXEC_CANCEL == "exec_cancel"


def test_exec_stdin_op_present_in_both_copies():
    assert OpName.EXEC_STDIN == "exec_stdin"
    assert rt_protocol.OpName.EXEC_STDIN == "exec_stdin"


def test_state_show_commit_op_present_in_both_copies():
    assert OpName.STATE_SHOW_COMMIT == "state_show_commit"
    assert rt_protocol.OpName.STATE_SHOW_COMMIT == "state_show_commit"
