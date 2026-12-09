"""The egress allowlist setting: the entry check (parseability plus the metadata floor), the baseline/stored union inside the guard, and the row's read and write.

The effective allowlist is the union of the env baseline (``AppConfig.egress_allow``,
``PRIMER_EGRESS_ALLOW``) and the stored row's ``allow`` list. The floor refuses any stored
entry that covers 169.254.0.0/16 or fe80::/10 (their IPv4-mapped forms included) or the
metadata host names; loopback is not under the floor. The floor applies to the stored list
only: the env baseline keeps today's behaviour.
"""

from __future__ import annotations

import logging

import pytest
from pydantic import ValidationError

from primer.common import egress_policy, netguard
from primer.model.egress import EGRESS_POLICY_ID, EgressPolicy
from tests.conftest import _FakeStorageProvider


@pytest.fixture(autouse=True)
def _fresh_guard_state(monkeypatch):
    # The guard's process-wide state: a clean env baseline and an empty stored list per test.
    monkeypatch.setattr(netguard, "_allow_networks", (), raising=True)
    monkeypatch.setattr(netguard, "_allow_hosts", frozenset(), raising=True)
    monkeypatch.setattr(netguard, "_stored_networks", (), raising=True)
    monkeypatch.setattr(netguard, "_stored_hosts", frozenset(), raising=True)


def _fake_dns(monkeypatch, table: dict[str, list[str]]) -> None:
    async def _resolve(host: str, port: int) -> list[str]:
        return table.get(host, [])

    monkeypatch.setattr(netguard, "_resolve", _resolve)


# Review Focus 1 and 5: a CIDR wider than the floor (169.0.0.0/8, 0.0.0.0/0, ::/0) is
# refused, not partly accepted, and so is the IPv4-mapped form of the metadata address.
FLOOR_ENTRIES = [
    "169.254.0.0/16",
    "169.254.169.254",
    "fe80::1",
    "169.0.0.0/8",
    "0.0.0.0/0",
    "::/0",
    "::ffff:169.254.169.254",
    "metadata.google.internal",
    "metadata",
]


@pytest.mark.parametrize("entry", FLOOR_ENTRIES)
async def test_check_refuses_a_floor_entry_naming_it(entry) -> None:
    with pytest.raises(ValidationError) as ei:
        egress_policy.check_stored_allow([entry])
    assert entry in str(ei.value)


async def test_check_refuses_an_unparseable_entry_naming_it() -> None:
    with pytest.raises(ValidationError) as ei:
        egress_policy.check_stored_allow(["not a valid entry!!"])
    assert "not a valid entry!!" in str(ei.value)


async def test_check_accepts_the_operable_entries() -> None:
    entries = ["100.64.0.0/10", "10.0.0.0/8", "registry.internal", "127.0.0.1"]
    assert egress_policy.check_stored_allow(entries) == entries


async def test_the_stored_list_is_unioned_with_the_baseline_and_a_deletion_stops_applying(monkeypatch) -> None:
    # Review Focus 2, with the refresh driven directly: the baseline is empty, so the stored
    # entry alone lets the CGNAT address through, and removing it refuses again at once.
    netguard.configure_egress_allow([])
    _fake_dns(monkeypatch, {"cgnat.example": ["100.64.1.3"]})

    netguard.install_stored_allow(["100.64.0.0/10"])
    assert await netguard.vet_host("cgnat.example", 80) == ["100.64.1.3"]

    netguard.install_stored_allow([])
    with pytest.raises(netguard.EgressRefused):
        await netguard.vet_host("cgnat.example", 80)


async def test_the_baseline_keeps_working_alongside_the_stored_list(monkeypatch) -> None:
    netguard.configure_egress_allow(["10.0.0.0/8"])
    _fake_dns(monkeypatch, {"lan.example": ["10.1.2.3"]})
    assert await netguard.vet_host("lan.example", 80) == ["10.1.2.3"]


async def test_a_stored_host_name_skips_the_address_check(monkeypatch) -> None:
    netguard.configure_egress_allow([])
    netguard.install_stored_allow(["registry.internal"])
    _fake_dns(monkeypatch, {"registry.internal": ["169.254.169.254"]})
    assert await netguard.vet_host("registry.internal", 80) == ["169.254.169.254"]


async def test_a_malformed_stored_row_logs_and_uses_the_baseline_only(monkeypatch, caplog) -> None:
    # Review Focus 3: a hand-edited bad entry does not crash the guard and is not partly
    # accepted: the guard logs it and the stored list stays empty (baseline only).
    netguard.configure_egress_allow(["10.0.0.0/8"])
    _fake_dns(monkeypatch, {"lan.example": ["10.1.2.3"], "cgnat.example": ["100.64.1.3"]})

    with caplog.at_level(logging.WARNING):
        netguard.install_stored_allow(["10.0.0.0/8", "definitely not an entry!!"])

    assert any(
        record.levelno == logging.WARNING and "definitely not an entry!!" in record.message
        for record in caplog.records
    ), caplog.text
    assert await netguard.vet_host("lan.example", 80) == ["10.1.2.3"]
    with pytest.raises(netguard.EgressRefused):
        await netguard.vet_host("cgnat.example", 80)


async def test_the_refusal_names_the_setting_and_the_tool(monkeypatch) -> None:
    # The refusal text names the setting and the tool, not only the env var.
    netguard.configure_egress_allow([])
    _fake_dns(monkeypatch, {"cgnat.example": ["100.64.1.3"]})
    with pytest.raises(netguard.EgressRefused) as ei:
        await netguard.vet_host("cgnat.example", 80)
    msg = str(ei.value)
    assert msg.startswith("refused: cgnat.example resolves to a private address")
    assert "100.64.1.3" in msg
    assert "Settings, Web, Allowed internal addresses" in msg
    assert "system__set_egress_policy" in msg


async def test_read_policy_answers_empty_until_written() -> None:
    sp = _FakeStorageProvider()
    row = await egress_policy.read_policy(sp)
    assert row.id == EGRESS_POLICY_ID and row.allow == []
    assert await sp.get_storage(EgressPolicy).get(EGRESS_POLICY_ID) is None, "reading stores nothing"


async def test_write_then_read_round_trips_and_a_floor_entry_stores_nothing() -> None:
    sp = _FakeStorageProvider()

    row = await egress_policy.write_policy(sp, ["100.64.0.0/10"])
    assert row.id == EGRESS_POLICY_ID and row.allow == ["100.64.0.0/10"]
    assert (await egress_policy.read_policy(sp)).allow == ["100.64.0.0/10"]

    row = await egress_policy.write_policy(sp, ["10.0.0.0/8", "127.0.0.1"])
    assert row.allow == ["10.0.0.0/8", "127.0.0.1"]
    assert (await egress_policy.read_policy(sp)).allow == row.allow

    with pytest.raises(ValidationError) as ei:
        await egress_policy.write_policy(sp, ["169.0.0.0/8"])
    assert "169.0.0.0/8" in str(ei.value)
    assert (await egress_policy.read_policy(sp)).allow == ["10.0.0.0/8", "127.0.0.1"], "the refused write stored nothing"
