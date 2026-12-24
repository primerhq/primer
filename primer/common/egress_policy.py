"""The stored egress allowlist's check and write, shared by the REST route and the ``set_egress_policy`` tool.

Writing does not update the guard: the route refreshes its own process, and every process picks the change up within
the lifespan refresh task's 5 seconds.
"""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING

from primer.common import netguard
from primer.model.egress import EGRESS_POLICY_ID, EgressPolicy

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider

#: The floor for the stored list only (not the env baseline): an entry covering link-local IPv4 or IPv6 (cloud metadata
#: included), the mapped form of the IPv4 range, or a metadata host name is refused. Loopback may be allowed.
_FLOOR_V4 = ipaddress.ip_network("169.254.0.0/16")
_FLOOR_V6 = ipaddress.ip_network("fe80::/10")
_FLOOR_V4_MAPPED = ipaddress.ip_network("::ffff:169.254.0.0/112")
_FLOOR_HOSTS = frozenset({"metadata.google.internal", "metadata"})


def _entry_problem(entry: str) -> str | None:
    """Why the entry's shape or the floor refuses it, or None. An entry covering any floor address is refused whole."""
    raw = entry.strip()
    if not raw:
        return "is empty"
    try:
        net = ipaddress.ip_network(raw, strict=False)
    except ValueError:
        try:
            netguard.parse_egress_allow([entry])
        except ValueError:
            return "is not a CIDR, an IP address or a host name"
        if raw.rstrip(".").lower() in _FLOOR_HOSTS:
            return "is a cloud metadata host name"
        return None
    if net.version == 4:
        if net.overlaps(_FLOOR_V4):
            return "covers the link-local / metadata range 169.254.0.0/16"
        return None
    if net.overlaps(_FLOOR_V6):
        return "covers the IPv6 link-local range fe80::/10"
    if net.overlaps(_FLOOR_V4_MAPPED):
        return "covers the IPv4-mapped form of the link-local / metadata range 169.254.0.0/16"
    return None


def check_allow_entries(entries: list[str]) -> None:
    """Raise ``ValueError`` naming the first entry that is unparseable or under the floor."""
    for entry in entries:
        problem = _entry_problem(entry)
        if problem:
            raise ValueError(f"egress allow: {entry!r} {problem}")


def check_stored_allow(entries: list[str]) -> list[str]:
    """Validate ``entries`` as the row does (pydantic ``ValidationError``), so the route and the tool answer alike."""
    EgressPolicy(id=EGRESS_POLICY_ID, allow=list(entries))
    return list(entries)


async def read_policy(storage_provider: "StorageProvider") -> EgressPolicy:
    """The stored setting: the row, or an empty list when it is not stored yet (the env baseline is a separate read-only half)."""
    row = await storage_provider.get_storage(EgressPolicy).get(EGRESS_POLICY_ID)
    if row is None:
        return EgressPolicy(id=EGRESS_POLICY_ID, allow=[])
    return row


async def write_policy(storage_provider: "StorageProvider", allow: list[str]) -> EgressPolicy:
    """Validate ``allow`` (refusing the floor and the unparseable, naming the entry) and store it as the row."""
    check_stored_allow(allow)
    row = EgressPolicy(id=EGRESS_POLICY_ID, allow=list(allow))
    storage = storage_provider.get_storage(EgressPolicy)
    if await storage.get(EGRESS_POLICY_ID) is None:
        return await storage.create(row)
    return await storage.update(row)


__all__ = [
    "check_allow_entries",
    "check_stored_allow",
    "read_policy",
    "write_policy",
]
