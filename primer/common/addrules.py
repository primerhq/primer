"""The ONE address rule of the SSRF guards, used by :mod:`primer.common.netguard` and :mod:`primer.common.ssrf`.

An IPv6 address carrying an IPv4 one (mapped, NAT64, 6to4, IPv4-compatible, SIIT) is judged by the IPv4 address.
Python calls some of those forms ``is_global``, so ``is_global`` alone is not enough.
"""

from __future__ import annotations

import ipaddress

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.IPv6Network("::/96")
_IPV4_TRANSLATED = ipaddress.IPv6Network("::ffff:0:0:0/96")

#: Cloud metadata endpoints that are not (all) link-local: refused even when an operator turns the private-destination refusal off (ruling D19).
_METADATA = frozenset(
    ipaddress.ip_address(a)
    for a in ("169.254.169.254", "169.254.170.2", "100.100.100.200", "fd00:ec2::254")
)


def embedded_v4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address ``ip`` carries (any of the forms in the module docstring), else ``None``."""
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip in _NAT64 or ip in _IPV4_TRANSLATED:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip in _IPV4_COMPATIBLE and int(ip) > 1:  # :: and ::1 are themselves
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def unwrap(ip: IPAddress) -> IPAddress:
    """``ip``, or the IPv4 address it carries when it is an IPv6 form of one."""
    if isinstance(ip, ipaddress.IPv6Address):
        inner = embedded_v4(ip)
        if inner is not None:
            return inner
    return ip


def parse(address: str) -> IPAddress | None:
    """``address`` as an IP address (a zone id and brackets are dropped), else ``None``."""
    try:
        return ipaddress.ip_address(address.strip("[]").split("%", 1)[0])
    except ValueError:
        return None


def refusal_reason(ip: IPAddress) -> str | None:
    """Why ``ip`` is not a public unicast address, or ``None`` when it is."""
    ip = unwrap(ip)
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_loopback:
        return "loopback"
    if is_link_local_or_metadata(ip):
        return "link-local (includes the cloud metadata address)"
    if ip.is_multicast:
        return "multicast"
    if ip.is_private or not ip.is_global:
        return "private or reserved"
    return None


def is_public(ip: IPAddress) -> bool:
    """Whether ``ip`` (unwrapped) is a public unicast address."""
    return refusal_reason(ip) is None


def is_link_local_or_metadata(ip: IPAddress) -> bool:
    """Whether ``ip`` (unwrapped) is link-local (``169.254.0.0/16``, ``fe80::/10``) or a cloud metadata address: the destinations no opt-in
    opens (ruling D19)."""
    ip = unwrap(ip)
    return ip.is_link_local or ip in _METADATA


__all__ = ["embedded_v4", "is_link_local_or_metadata", "is_public", "parse", "refusal_reason", "unwrap"]
