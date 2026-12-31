"""One primer process calls another over https: whom it trusts, and for which name."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from primer.common.tls import trusting
from primer.model.runner import DestroyParams, RunnerMachine
from primer.model.workspace_refusal import MachineOfflineError
from primer.workspace.remote.link import MachineLink
from tests.api._machines import database, machine, primer
from tests.runner._primer import certificates

_NAME = "primer.invalid"
#: What a process answers that was reached: it is not connected to the machine.
_REACHED = "answered HTTP 503"


@pytest.fixture
async def storage(tmp_path):
    async with database(tmp_path) as provider:
        yield provider


@pytest.mark.parametrize(
    ("name", "itself", "trusted", "said"),
    [
        (None, False, True, _REACHED),
        (None, False, False, "certificate of the primer process at .* was refused .*PRIMER_TLS_CA_FILE"),
        (_NAME, False, True, "was refused .*not valid for '127.0.0.1'.*PRIMER_ADVERTISE_URL"),
        (_NAME, True, True, _REACHED),
        (None, True, True, f"was refused .*not valid for '{_NAME}'"),
    ],
    ids=["another process", "an unknown authority", "another name", "itself over loopback", "itself, another name"],
)
@pytest.mark.parametrize("use", ["call", "dial"])
async def test_the_certificate_is_checked_for_the_advertised_name(
    storage, tmp_path, monkeypatch, name, itself, trusted, said, use
) -> None:
    ca_file, _ = certificates(tmp_path, name)
    async with primer(storage, certificate=tmp_path / "leaf.pem") as api:
        noted = []
        monkeypatch.setattr(api.hub, "note_peer", noted.append)
        await machine(storage)
        advertised = f"https://{_NAME}" if itself else api.url
        await storage.get_storage(RunnerMachine).update(
            (await api.row()).model_copy(
                update={"owner_url": advertised, "connection_id": "c-1", "last_seen_at": datetime.now(UTC)}
            )
        )
        link = MachineLink(
            storage,
            provider_id="remote-1",
            machine_name="mac-mini",
            secret=api.hub.secret,
            owner_url=lambda: advertised if itself else "https://caller.invalid",
            local_url=api.url if itself else None,
            tls=trusting(ca_file) if trusted else None,
        )
        try:
            with pytest.raises(MachineOfflineError, match=said):
                if use == "call":
                    await link.call("destroy", DestroyParams(workspace_id="ws-1"), workspace_id="ws-1", timeout=5)
                else:
                    await link.dial("ws-1", {})
        finally:
            await link.aclose()
        assert bool(noted) is (said == _REACHED)
