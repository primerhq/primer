"""Outbound-request guard: refuse internal addresses (SSRF-03).

Agent tools (``http_request``, ``web_fetch``'s local adapter, ``download``)
fetch URLs chosen by a user or by an agent that may be prompt-injected. Without a guard those requests reach whatever the
platform process can reach: cloud metadata (169.254.169.254), the
Kubernetes API, the Postgres host, localhost admin ports.

The rule, applied to every new connection (so to every redirect hop of a
client that follows redirects; ``http_request`` and ``download`` do not,
the local ``web_fetch`` adapter does):

* resolve the host to ALL its A/AAAA records;
* refuse when ANY record is not a public unicast address (loopback,
  RFC1918, link-local incl. metadata, CGNAT, ULA, multicast, unspecified,
  reserved, and the IPv4-mapped / NAT64 / 6to4 forms of those);
* connect to the vetted address itself, so a second DNS answer (DNS
  rebinding) cannot swap in an internal one. The Host header and the TLS
  SNI / certificate check still use the original name.

The operator opts internal targets back in on two halves. The env baseline
(``egress_allow`` in :class:`~primer.api.config.AppConfig`, env
``PRIMER_EGRESS_ALLOW``, a JSON list of CIDRs, IPs or exact host names, empty
by default) is handed to :func:`configure_egress_allow` once at boot; the stored
setting (the ``EgressPolicy`` row an admin changes without a restart) is handed
to :func:`install_stored_allow` by the PUT route in its own process and by the
lifespan's 5 second refresh task in every process. The effective allowlist is
the union of both. The policy is process-wide because the guarded clients are
built deep inside factories that never see the config.

Public surface:

* :func:`vet_host` - resolve and check, return the addresses to connect to.
* :func:`guarded_async_client` - an :class:`httpx.AsyncClient` whose every
  connection goes through :func:`vet_host`.
* :func:`guarded_transport` - the transport under it, for a caller that
  routes requests itself; ``vet`` swaps in another address rule (the MCP
  OAuth client applies :mod:`primer.common.ssrf`'s policy this way).
* :class:`GuardedResolver` - the same rule as an aiohttp resolver (for the
  workspace url file mounts, which still use aiohttp; not wired yet).
* :func:`vet_ip_literal` - the literal-address check aiohttp needs (it
  bypasses its resolver for IP literals).
* :func:`url_targets_internal_literal` - the save-time form: a URL that writes an internal address (or localhost) out, no DNS involved.
* :func:`url_resolves_internal` - the save-time form for a name: one bounded lookup, for callers below admin.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import socket
import ssl
from collections.abc import Awaitable, Callable, Iterable
from functools import lru_cache
from typing import Any

import anyio
import httpcore
import httpx
from aiohttp.abc import AbstractResolver, ResolveResult

from primer.common import addrules


ALLOW_CONFIG_KEY = "PRIMER_EGRESS_ALLOW"

logger = logging.getLogger(__name__)

_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9])?)(\.[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9])?)*$"
)


class EgressRefused(httpx.RequestError):
    """An outbound request was refused because its target is internal.

    A subclass of :class:`httpx.RequestError` so every existing
    ``except httpx.RequestError`` handler turns it into a tool error rather
    than a crash.
    """


# ---- operator allowlist ------------------------------------------------------


_allow_networks: tuple[_IPNetwork, ...] = ()
_allow_hosts: frozenset[str] = frozenset()
#: The stored half (the ``EgressPolicy`` row): the env baseline above is
#: separate and keeps its own behaviour; the guard unions both.
_stored_networks: tuple[_IPNetwork, ...] = ()
_stored_hosts: frozenset[str] = frozenset()


def _norm_host(host: str) -> str:
    return host.strip().rstrip(".").lower()


def parse_egress_allow(
    entries: Iterable[str],
) -> tuple[tuple[_IPNetwork, ...], frozenset[str]]:
    """Split allowlist entries into networks and host names.

    An entry is a CIDR (``10.0.0.0/8``), a single address (``127.0.0.1``)
    or an exact host name (``registry.internal``). Raises ``ValueError``
    for anything else, so a typo fails at boot instead of silently
    allowing nothing.
    """
    nets: list[_IPNetwork] = []
    hosts: set[str] = set()
    for raw in entries:
        entry = raw.strip()
        if not entry:
            raise ValueError("egress_allow: empty entry")
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
            continue
        except ValueError:
            pass
        host = _norm_host(entry)
        if "/" in entry or not _HOSTNAME_RE.match(host):
            raise ValueError(
                f"egress_allow: {raw!r} is not a CIDR, an IP address or a host name"
            )
        hosts.add(host)
    return tuple(nets), frozenset(hosts)


def configure_egress_allow(entries: Iterable[str]) -> None:
    """Install the process-wide env baseline (called once by the lifespan)."""
    global _allow_networks, _allow_hosts
    _allow_networks, _allow_hosts = parse_egress_allow(entries)


def install_stored_allow(entries: list[str]) -> None:
    """Install the stored setting's half of the allowlist (the PUT route and the lifespan refresh task).

    The env baseline is untouched: the guard unions both. An entry that fails
    its check (unparseable, or under the metadata floor of
    :mod:`primer.common.egress_policy`) is a condition of the stored data, not
    of this process, so it is logged and the stored half stays empty (the
    baseline only) rather than crashing the guard or partly applying.
    """
    global _stored_networks, _stored_hosts
    from primer.common.egress_policy import check_allow_entries

    try:
        check_allow_entries(entries)
    except ValueError as exc:
        logger.warning("egress: the stored allowlist is refused, the env baseline only applies: %s", exc)
        _stored_networks, _stored_hosts = (), frozenset()
        return
    _stored_networks, _stored_hosts = parse_egress_allow(entries)


# ---- the address rule --------------------------------------------------------


def _is_public(ip: _IPAddress) -> bool:
    """The platform's one address rule (:mod:`primer.common.addrules`, shared with :mod:`primer.common.ssrf`)."""
    return addrules.is_public(ip)


def _is_allowed(ip: _IPAddress) -> bool:
    if _is_public(ip):
        return True
    # An allowlisted v4 range also admits the IPv6 forms that carry such an address (mapped, NAT64, 6to4, compatible, SIIT).
    candidates = [ip, addrules.unwrap(ip)]
    networks = _allow_networks + _stored_networks
    return any(c in net for c in candidates for net in networks if c.version == net.version)


def _host_allowed(name: str) -> bool:
    return name in _allow_hosts or name in _stored_hosts


def _refusal(host: str, ip: str) -> EgressRefused:
    return EgressRefused(
        f"refused: {host} resolves to a private address ({ip}); an admin can "
        f"allow it in Settings, Web, Allowed internal addresses (or with "
        f"system__set_egress_policy)"
    )


def _parse_ip(host: str) -> _IPAddress | None:
    try:
        return ipaddress.ip_address(host.strip("[]").split("%", 1)[0])
    except ValueError:
        return None


async def _resolve(host: str, port: int) -> list[str]:
    """Every address ``host`` resolves to (tests monkeypatch this)."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    out: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        addr = str(sockaddr[0]).split("%", 1)[0]
        if addr not in out:
            out.append(addr)
    return out


def vet_ip_literal(host: str) -> None:
    """Refuse ``host`` when it is an internal IP literal; names pass."""
    ip = _parse_ip(host)
    if ip is not None and not _is_allowed(ip):
        raise _refusal(host, str(ip))


def url_targets_internal_literal(url: str) -> bool:
    """Whether ``url``'s host is an internal address written out in the URL: an IP literal that is not public (and not on the operator allowlist),
    or ``localhost`` / ``*.localhost`` (not on it). The check a save can make without a DNS lookup; a NAME that resolves to an internal address is
    refused at connect time by :func:`vet_host`, which is the enforcement (a name can be re-bound after any save-time check).
    """
    from urllib.parse import urlsplit

    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    if not host:
        return False
    ip = _parse_ip(host)
    if ip is not None:
        return not _is_allowed(ip)
    name = _norm_host(host)
    return (name == "localhost" or name.endswith(".localhost")) and not _host_allowed(name)


#: How long a save-time resolution (:func:`url_resolves_internal`) may take before it gives up and says nothing.
RESOLVE_TIMEOUT_SECONDS = 2.0


async def url_resolves_internal(url: str) -> bool:
    """Whether ``url``'s host NAME resolves, now, to an address that is internal and not allowed (any one answer counts, as for :func:`vet_host`).

    The save-time half of the rule for a name (:func:`url_targets_internal_literal` is the half that needs no lookup). The lookup is bounded
    (:data:`RESOLVE_TIMEOUT_SECONDS`) and runs off the event loop (``getaddrinfo`` on a thread). A name that does not resolve, a timeout, a literal address
    (its own rule) and an allowlisted name all answer ``False``: this check never refuses on doubt, the connect-time guard still applies.
    It is a snapshot: a name can be re-bound after it (an admin-owned toolset edited by a grantee keeps that residual window, because the
    toolset's trusted author skips the connect-time guard).
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return False
    if not host or _parse_ip(host) is not None or _host_allowed(_norm_host(host)):
        return False
    port = port or (443 if parts.scheme == "https" else 80)
    try:
        addrs = await asyncio.wait_for(_resolve(host, port), RESOLVE_TIMEOUT_SECONDS)
    except (OSError, TimeoutError):
        return False
    for addr in addrs:
        ip = _parse_ip(addr)
        if ip is None or not _is_allowed(ip):
            return True
    return False


async def vet_host(host: str, port: int) -> list[str]:
    """Resolve ``host`` and return the addresses it is safe to connect to.

    Raises :class:`EgressRefused` when any address is internal and not on
    the operator allowlist (one bad record refuses the whole name: the
    client could otherwise be steered to it). An allowlisted host name
    skips the address check.
    """
    literal = _parse_ip(host)
    if literal is not None:
        vet_ip_literal(host)
        return [str(literal)]
    try:
        addrs = await _resolve(host, port)
    except OSError as exc:
        raise httpx.ConnectError(f"cannot resolve {host}: {exc}") from exc
    if not addrs:
        raise httpx.ConnectError(f"cannot resolve {host}: no addresses")
    if _host_allowed(_norm_host(host)):
        return addrs
    for addr in addrs:
        ip = _parse_ip(addr)
        if ip is None or not _is_allowed(ip):
            raise _refusal(host, addr)
    return addrs


# ---- httpx -------------------------------------------------------------------


class GuardedNetworkBackend(httpcore.AsyncNetworkBackend):
    """httpcore network backend that vets, then connects to the vetted IP.

    httpcore calls ``connect_tcp`` with the URL's host for every new
    connection (the first request and each redirect hop to a new origin);
    a reused pooled connection was vetted when it was opened. The TLS
    handshake that follows still gets the original name as SNI, so the
    certificate is checked against the name, not the IP.

    ``timeout`` (httpx's connect timeout) is ONE budget for the whole call:
    the resolution runs inside it, and the vetted addresses are tried in
    order with the time left split evenly across the attempts still to
    make (the last one gets all that remains). A blackholed first address
    therefore costs a share of the budget, not all of it. Addresses are
    tried one after another, not raced.
    """

    def __init__(
        self,
        inner: httpcore.AsyncNetworkBackend | None = None,
        *,
        vet: Callable[[str, int], Awaitable[list[str]]] | None = None,
    ) -> None:
        self._inner = inner or httpcore.AnyIOBackend()
        #: The address rule: :func:`vet_host` unless the caller names another (same contract: resolve, refuse, return the addresses to use).
        self._vet = vet

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        deadline = None if timeout is None else anyio.current_time() + timeout
        try:
            with anyio.fail_after(timeout):
                addrs = await (self._vet or vet_host)(host, port)
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(
                f"resolving {host} exceeded the {timeout}s connect timeout"
            ) from exc
        last: Exception | None = None
        for i, addr in enumerate(addrs):
            attempt_timeout: float | None = None
            if deadline is not None:
                remaining = deadline - anyio.current_time()
                if remaining <= 0:
                    break
                attempt_timeout = remaining / (len(addrs) - i)
            try:
                with anyio.fail_after(attempt_timeout):
                    return await self._inner.connect_tcp(
                        addr, port, timeout=attempt_timeout,
                        local_address=local_address, socket_options=socket_options,
                    )
            except TimeoutError as exc:
                last = httpcore.ConnectTimeout(f"connecting to {addr} timed out")
                last.__cause__ = exc
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last = exc
        if last is None:
            raise httpcore.ConnectTimeout(
                f"connecting to {host} exceeded the {timeout}s connect timeout"
            )
        raise last

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise EgressRefused("refused: unix sockets are not an allowed egress target")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


@lru_cache(maxsize=16)
def _cached_ssl_context(
    verify: bool, trust_env: bool, cert_file: str | None, cert_dir: str | None,
) -> ssl.SSLContext:
    """httpx.create_ssl_context for the bool-verify path, cached per input set.

    The cache-key inputs, named for the security review: the verify MODE
    (True/False), trust_env, and the two environment variables httpx reads
    at build time - SSL_CERT_FILE, and SSL_CERT_DIR when SSL_CERT_FILE is
    unset. The default branch's CA bundle (certifi.where()) is a
    per-process constant, not a key input, and netguard never passes
    httpx's ``cert`` parameter - a future caller that does must add the
    cert paths to the key.

    Two verify shapes deliberately bypass this cache: an ssl.SSLContext is
    returned as-is by httpx (nothing is built, nothing to cache), and the
    deprecated str-verify path keeps its per-call DeprecationWarning.

    Residual, per the key spec: a CA bundle swapped in place under the same
    path is not seen until the process restarts (the key carries the path,
    not the file's contents).
    """
    return httpx.create_ssl_context(verify=verify, trust_env=trust_env)


def _transport_ssl_context(
    verify: ssl.SSLContext | str | bool, trust_env: bool,
) -> ssl.SSLContext:
    """The TLS context for :func:`transport_over`, cached on the bool path."""
    if isinstance(verify, (ssl.SSLContext, str)):
        return httpx.create_ssl_context(verify=verify, trust_env=trust_env)
    cert_file = cert_dir = None
    if verify and trust_env:
        cert_file = os.environ.get("SSL_CERT_FILE") or None
        if cert_file is None:
            cert_dir = os.environ.get("SSL_CERT_DIR") or None
    return _cached_ssl_context(bool(verify), trust_env, cert_file, cert_dir)


def transport_over(
    network_backend: httpcore.AsyncNetworkBackend,
    *,
    verify: ssl.SSLContext | str | bool = True,
    trust_env: bool = True,
) -> httpx.AsyncHTTPTransport:
    """An httpx transport whose connections are opened by ``network_backend`` (httpx's defaults otherwise: HTTP/1.1, default limits)."""
    # The throwaway below exists only to type-check httpx's pool before the
    # guarded pool replaces it; its TLS context is discarded unread, so it is
    # built with verify=False to skip the CA-bundle parse (the context the
    # pool below carries comes from _transport_ssl_context, cached per input
    # set). The isinstance check does not depend on verify.
    transport = httpx.AsyncHTTPTransport(verify=False, trust_env=trust_env)
    # httpx exposes no network_backend knob; swap in a pool built with one.
    # Fail loudly if an httpx upgrade changes what the transport holds, rather
    # than silently keeping an unguarded pool.
    if not isinstance(transport._pool, httpcore.AsyncConnectionPool):  # noqa: SLF001
        raise RuntimeError(
            "netguard: httpx.AsyncHTTPTransport._pool is "
            f"{type(transport._pool).__name__}, not httpcore.AsyncConnectionPool; "  # noqa: SLF001
            "the egress guard cannot be installed"
        )
    # The pool keeps httpx's defaults (HTTP/1.1, default limits).
    transport._pool = httpcore.AsyncConnectionPool(  # noqa: SLF001
        ssl_context=_transport_ssl_context(verify, trust_env),
        max_connections=100,
        max_keepalive_connections=20,
        keepalive_expiry=5.0,
        network_backend=network_backend,
    )
    return transport


def guarded_transport(
    *,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
    vet: Callable[[str, int], Awaitable[list[str]]] | None = None,
    verify: ssl.SSLContext | str | bool = True,
    trust_env: bool = True,
) -> httpx.AsyncHTTPTransport:
    """A transport whose every connection is vetted (:class:`GuardedNetworkBackend`, with ``vet`` or :func:`vet_host`) and opened on the vetted
    address, on ``network_backend`` (tests pass an httpcore mock)."""
    return transport_over(GuardedNetworkBackend(network_backend, vet=vet), verify=verify, trust_env=trust_env)


def guarded_async_client(
    *,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
    verify: ssl.SSLContext | str | bool = True,
    trust_env: bool = True,
    **client_kwargs: Any,
) -> httpx.AsyncClient:
    """An :class:`httpx.AsyncClient` whose connections all pass :func:`vet_host`.

    ``network_backend`` is the backend the vetted connection is opened on
    (tests pass an httpcore mock). An explicit transport also means httpx
    ignores the ``HTTP(S)_PROXY`` environment, so the guard always sees
    the real destination. ``verify`` and ``trust_env`` reach the TLS
    context as they would on a plain httpx client (``trust_env`` there only
    means ``SSL_CERT_FILE`` / ``SSL_CERT_DIR``).
    """
    transport = guarded_transport(network_backend=network_backend, verify=verify, trust_env=trust_env)
    return httpx.AsyncClient(transport=transport, trust_env=trust_env, **client_kwargs)


# ---- aiohttp -----------------------------------------------------------------


class GuardedResolver(AbstractResolver):
    """aiohttp resolver applying :func:`vet_host`; aiohttp connects to its answer.

    aiohttp does not call the resolver for an IP-literal URL, so callers
    must also run :func:`vet_ip_literal` on each hop's host.
    """

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET,
    ) -> list[ResolveResult]:
        addrs = await vet_host(host, port)
        return [
            ResolveResult(
                hostname=host,
                host=addr,
                port=port,
                family=socket.AF_INET6 if ":" in addr else socket.AF_INET,
                proto=0,
                flags=socket.AI_NUMERICHOST,
            )
            for addr in addrs
        ]

    async def close(self) -> None:
        return None


__all__ = [
    "ALLOW_CONFIG_KEY",
    "EgressRefused",
    "GuardedNetworkBackend",
    "GuardedResolver",
    "configure_egress_allow",
    "guarded_async_client",
    "guarded_transport",
    "install_stored_allow",
    "url_resolves_internal",
    "url_targets_internal_literal",
    "parse_egress_allow",
    "transport_over",
    "vet_host",
    "vet_ip_literal",
]
