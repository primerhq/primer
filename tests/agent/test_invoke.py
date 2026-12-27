from primer.agent.invoke import count_invocation_depth


def test_depth_count_increments_and_resets():
    assert _depth() == 0
    with count_invocation_depth():
        assert _depth() == 1
        with count_invocation_depth():
            assert _depth() == 2
    assert _depth() == 0


def _depth():
    from primer.agent.invoke import _DEPTH
    return _DEPTH.get()
