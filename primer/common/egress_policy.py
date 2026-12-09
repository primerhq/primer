"""The egress allowlist setting's check and write, shared by the REST route and the system tools.

``PUT /v1/egress_policy`` (``primer/api/routers/egress.py``) and the ``set_egress_policy`` tool
(``primer/toolset/_system_egress.py``) store the same singleton row. Both run :func:`check_stored_allow`
before the write (the ``EgressPolicy`` row's field validator runs the same check, so a refused entry
refuses in every shape the row can take), so a tool cannot store what the route refuses, and the
refusal reads the same (the entry's words, in the raised ``ValidationError``).

:func:`read_policy` answers the setting (an empty list when the row is not stored yet) and
:func:`write_policy` creates or replaces the row. Neither touches the guard: the route refreshes its
own process at once (``netguard.install_stored_allow``); a tool does not, because the guard's state is
process-wide and a tool may run in another process, so every process picks the change up within the
lifespan refresh task's 5 seconds.
"""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING

from primer.common import netguard
from primer.model.egress import EGRESS_POLICY_ID, EgressPolicy

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider

#: The floor, stored list only (the env baseline keeps today's behaviour): any entry covering an
#: address in link-local IPv4 (which includes the cloud metadata address 169.254.169.254) or
#: link-local IPv6 is refused, as is the IPv4-mapped IPv6 form of the IPv4 range, and the metadata
#: host names. Loopback is not under the floor: an admin may allow it on purpose.
_FLOOR_V4 = ipaddress.ip_network("169.254.0.0/16")
_FLOOR_V6 = ipaddress.ip_network("fe80::/10")
_FLOOR_V4_MAPPED = ipaddress.ip_network("::ffff:169.254.0.0/112")
_FLOOR_HOSTS = frozenset({"metadata.google.internal", "metadata"})


def _entry_problem(entry: str) -> str | None:
    """Why the entry shape or the floor refuses ``entry``, or None when it is fine.

    A network or single-address form is refused when it covers an address of the floor (so a
    CIDR wider than the floor, ``169.0.0.0/8`` or ``0.0.0.0/0``, is refused whole, not partly
    accepted); a host name is refused only at the metadata names, and an entry that is neither a
    CIDR/IP nor a host name is refused as unparseable (``netguard.parse_egress_allow``'s shape).
    """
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
    """Validate ``entries`` the way the row does and return them.

    Raises pydantic's ``ValidationError`` naming the bad entry (the ``EgressPolicy`` field
    validator runs :func:`check_allow_entries`), so the route's 422 and the tool's
    ``validation-error`` read the same.
    """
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
