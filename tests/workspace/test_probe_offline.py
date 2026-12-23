"""The probe and an offline machine: misses from before and after an outage do not add up (spec 5.9 of the remote provider)."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from primer.model.workspace_refusal import MachineOfflineError

from tests.workspace.test_probe_does_not_lose_refused_workspaces import _row, _task


async def test_a_refusal_clears_the_miss_count_so_an_outage_never_fails_the_workspace() -> None:
    offline = MachineOfflineError("mac-mini", last_seen_at=datetime.now(timezone.utc))
    registry = MagicMock()
    registry.get_workspace = AsyncMock(side_effect=[RuntimeError("down"), RuntimeError("down"), offline, RuntimeError("down")])
    task, storage = _task([_row("ws-remote")], registry)

    with patch("primer.workspace.probe.reconcile_sessions_to_workspace_lost", new=AsyncMock()) as reconcile:
        for _ in range(4):
            await task.tick()

    reconcile.assert_not_awaited()
    assert all(c.args[1].get("phase") != "failed" for c in storage.patch_if.await_args_list)
