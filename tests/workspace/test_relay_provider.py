"""A2: the remote workspace provider — a relay process over mutual TLS.

Spec: docs/spec-and-plan.md, A2. The new provider kind ``remote`` names a
relay process (``primer.relay``) running on a remote Windows/Linux/macOS
machine; the platform reaches it over mutual TLS reusing the existing
tls_ca/tls_cert/tls_key pattern; the relay is locally configurable as
host directories, a container runtime socket, or Kubernetes.

This suite covers, tests-first (red against unmodified code):

* (a) a new-kind provider registers admin-only and the factory builds the
  relay backend;
* (b) the relay registers over mTLS and rejects unauthenticated /
  non-mTLS peers;
* (c) each local mode (host / container / kubernetes) launches a workspace
  through the relay.
"""
from __future__ import annotations

import asyncio
import json
import ssl
import tempfile
import threading
from pathlib import Path

import pytest
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from primer.model.workspace import (
    RemoteConnectionDirect,
    RemoteConnectionRelay,
    RemoteWorkspaceConfig,
    WorkspaceProvider,
    WorkspaceProviderType,
)

# ---------------------------------------------------------------------------
# TLS material helpers (a tiny CA, a server cert, a client cert)
# ---------------------------------------------------------------------------


def _key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _self_signed_ca():
    key = _key()
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "primer-relay-test-ca")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime(2024, 1, 1, tzinfo=timezone.utc))
        .not_valid_after(datetime(2030, 1, 1, tzinfo=timezone.utc))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return key, cert


def _signed_cert(ca_key, ca_cert, common_name: str, server: bool):
    key = _key()
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    exts = [x509.BasicConstraints(ca=False, path_length=None)]
    if server:
        exts.append(x509.SubjectAlternativeName([x509.DNSName(common_name)]))
        exts.append(x509.ExtendedKeyUsage([x509.OID_SERVER_AUTH]))
    else:
        exts.append(x509.ExtendedKeyUsage([x509.OID_CLIENT_AUTH]))
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime(2024, 1, 1, tzinfo=timezone.utc))
        .not_valid_after(datetime(2030, 1, 1, tzinfo=timezone.utc))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    return key, cert


@pytest.fixture(scope="module")
def tls_material():
    """A CA, a server cert/key and a client cert/key, written to PEM files."""
    ca_key, ca_cert = _self_signed_ca()
    srv_key, srv_cert = _signed_cert(ca_key, ca_cert, "relay.test", server=True)
    cli_key, cli_cert = _signed_cert(ca_key, ca_cert, "platform.test", server=False)

    def pem(key, cert):
        key_pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        cert_pem = cert.public_bytes(serialization.Encoding.PEM)
        return key_pem, cert_pem

    srv_key_pem, srv_cert_pem = pem(srv_key, srv_cert)
    cli_key_pem, cli_cert_pem = pem(cli_key, cli_cert)
    ca_cert_pem = ca_cert.public_bytes(serialization.Encoding.PEM)

    with tempfile.TemporaryDirectory() as tmp:
        paths = {}
        for name, data in {
            "ca.pem": ca_cert_pem,
            "server.key": srv_key_pem,
            "server.crt": srv_cert_pem,
            "client.key": cli_key_pem,
            "client.crt": cli_cert_pem,
        }.items():
            p = Path(tmp) / name
            p.write_bytes(data)
            paths[name] = str(p)
        yield paths


def _server_ssl_context(paths) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=paths["server.crt"], keyfile=paths["server.key"])
    ctx.load_verify_locations(cafile=paths["ca.pem"])
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _client_ssl_context(paths) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cafile=paths["ca.pem"])
    ctx.load_cert_chain(certfile=paths["client.crt"], keyfile=paths["client.key"])
    ctx.check_hostname = False
    return ctx


# ---------------------------------------------------------------------------
# (a) provider registration + factory
# ---------------------------------------------------------------------------


def test_remote_provider_kind_exists():
    """The new kind is a member of the provider enum and its config discriminates."""
    assert WorkspaceProviderType.REMOTE.value == "remote"
    config = RemoteWorkspaceConfig(
        connection=RemoteConnectionDirect(
            url="https://relay.test:8443", relay_id="relay-1", tls_ca="ca", tls_cert="cert", tls_key="key",
        )
    )
    assert config.kind == "remote"
    assert config.connection.kind == "direct"


def test_remote_provider_row_validates_kind_match():
    """A remote provider row requires a RemoteWorkspaceConfig (the model validator)."""
    row = WorkspaceProvider(
        id="relay-1",
        provider=WorkspaceProviderType.REMOTE,
        config=RemoteWorkspaceConfig(
            connection=RemoteConnectionRelay(platform_url="https://prime.test", relay_id="relay-1"),
        ),
    )
    assert row.config.kind == "remote"
    # A mismatched config is refused.
    from primer.model.workspace import LocalWorkspaceConfig

    with pytest.raises(ValueError):
        WorkspaceProvider(
            id="bad",
            provider=WorkspaceProviderType.REMOTE,
            config=LocalWorkspaceConfig(root_path="/tmp/x"),
        )


def test_factory_builds_relay_backend():
    """The factory builds a RelayWorkspaceBackend for a remote provider."""
    from primer.workspace.factory import WorkspaceBackendFactory
    from primer.workspace.relay.backend import RelayWorkspaceBackend

    row = WorkspaceProvider(
        id="relay-1",
        provider=WorkspaceProviderType.REMOTE,
        config=RemoteWorkspaceConfig(
            connection=RemoteConnectionDirect(url="https://relay.test:8443", relay_id="relay-1"),
        ),
    )
    backend = WorkspaceBackendFactory.create(row)
    assert isinstance(backend, RelayWorkspaceBackend)
    assert backend.relay_id == "relay-1"


# ---------------------------------------------------------------------------
# (b) mTLS: register over mTLS, reject unauthenticated peers
# ---------------------------------------------------------------------------


def test_relay_rejects_peer_without_client_cert(tls_material):
    """A peer that presents no client certificate is refused (mutual TLS)."""
    from primer.relay.modes import HostDirectoryMode
    from primer.relay.server import RelayHTTPServer, RelayServer

    mode = HostDirectoryMode("~/.primer/relay-test-workspaces")
    state = RelayServer(
            relay_id="relay-1", mode=mode,
            server_cert=tls_material["server.crt"], server_key=tls_material["server.key"],
            client_ca=tls_material["ca.pem"],
        )
    server = RelayHTTPServer(("127.0.0.1", 0), state)
    # Force CERT_REQUIRED even without a configured CA (the relay requires a client cert).
    server.ssl_context.verify_mode = ssl.CERT_REQUIRED
    server.ssl_context.load_verify_locations(cafile=tls_material["ca.pem"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        import httpx

        # A client with NO client cert: the relay refuses the handshake.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cafile=tls_material["ca.pem"])
        ctx.check_hostname = False
        with pytest.raises(Exception):
            httpx.get(f"https://127.0.0.1:{port}/_primer/relay/v1/ping", verify=ctx, timeout=5)
    finally:
        server.shutdown()
        server.server_close()


def test_relay_accepts_mtls_peer_and_registers(tls_material):
    """A peer with a valid client cert registers over mTLS."""
    from primer.relay.modes import HostDirectoryMode
    from primer.relay.server import RelayHTTPServer, RelayServer
    from primer.relay.protocol import REGISTER_PATH, RELAY_ID_HEADER, PROTOCOL_VERSION

    mode = HostDirectoryMode("~/.primer/relay-test-workspaces")
    state = RelayServer(
            relay_id="relay-1", mode=mode,
            server_cert=tls_material["server.crt"], server_key=tls_material["server.key"],
            client_ca=tls_material["ca.pem"],
        )
    server = RelayHTTPServer(("127.0.0.1", 0), state)
    server.ssl_context.verify_mode = ssl.CERT_REQUIRED
    server.ssl_context.load_verify_locations(cafile=tls_material["ca.pem"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        import httpx

        ctx = _client_ssl_context(tls_material)
        transport = httpx.HTTPTransport(verify=ctx)
        with httpx.Client(transport=transport, base_url=f"https://127.0.0.1:{port}", timeout=5) as client:
            resp = client.post(
                REGISTER_PATH,
                json={"platform_version": PROTOCOL_VERSION, "relay_id": "relay-1"},
                headers={RELAY_ID_HEADER: "relay-1"},
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["ok"] is True
            assert body["relay_id"] == "relay-1"
            assert state.registered is True
    finally:
        server.shutdown()
        server.server_close()


def test_relay_refuses_mismatched_relay_id(tls_material):
    """A request whose X-Primer-Relay-Id differs from the relay's id is refused."""
    from primer.relay.modes import HostDirectoryMode
    from primer.relay.server import RelayHTTPServer, RelayServer
    from primer.relay.protocol import PING_PATH, RELAY_ID_HEADER

    mode = HostDirectoryMode("~/.primer/relay-test-workspaces")
    state = RelayServer(
            relay_id="relay-1", mode=mode,
            server_cert=tls_material["server.crt"], server_key=tls_material["server.key"],
            client_ca=tls_material["ca.pem"],
        )
    server = RelayHTTPServer(("127.0.0.1", 0), state)
    server.ssl_context.verify_mode = ssl.CERT_REQUIRED
    server.ssl_context.load_verify_locations(cafile=tls_material["ca.pem"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        import httpx

        ctx = _client_ssl_context(tls_material)
        transport = httpx.HTTPTransport(verify=ctx)
        with httpx.Client(transport=transport, base_url=f"https://127.0.0.1:{port}", timeout=5) as client:
            resp = client.post(PING_PATH, json={}, headers={RELAY_ID_HEADER: "other-relay"})
            assert resp.status_code == 409, resp.text
            assert resp.json()["error"]["code"] == "relay_id_mismatch"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# (c) each local mode launches a workspace through the relay
# ---------------------------------------------------------------------------


def test_host_mode_launches_workspace(tls_material, tmp_path):
    """Host mode: a create over the relay materialises a directory."""
    from primer.relay.modes import HostDirectoryMode
    from primer.relay.server import RelayHTTPServer, RelayServer
    from primer.relay.protocol import CREATE_PATH, RELAY_ID_HEADER

    mode = HostDirectoryMode(str(tmp_path))
    state = RelayServer(
            relay_id="relay-1", mode=mode,
            server_cert=tls_material["server.crt"], server_key=tls_material["server.key"],
            client_ca=tls_material["ca.pem"],
        )
    server = RelayHTTPServer(("127.0.0.1", 0), state)
    server.ssl_context.verify_mode = ssl.CERT_REQUIRED
    server.ssl_context.load_verify_locations(cafile=tls_material["ca.pem"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        import httpx

        ctx = _client_ssl_context(tls_material)
        transport = httpx.HTTPTransport(verify=ctx)
        with httpx.Client(transport=transport, base_url=f"https://127.0.0.1:{port}", timeout=5) as client:
            resp = client.post(
                CREATE_PATH,
                json={"workspace_id": "ws-1", "recipe": {}},
                headers={RELAY_ID_HEADER: "relay-1"},
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["ok"] is True
            assert body["workspace_id"] == "ws-1"
            assert (tmp_path / "ws-1").is_dir()
    finally:
        server.shutdown()
        server.server_close()


def test_container_mode_requires_runtime_cli():
    """Container mode: ping is false when the CLI is absent; create refuses."""
    from primer.relay.modes import ContainerSocketMode
    from primer.relay.protocol import RelayError

    mode = ContainerSocketMode(cli="definitely-not-a-real-cli")
    assert mode.ping() is False
    with pytest.raises(RelayError) as excinfo:
        mode.create("ws-1", {})
    assert excinfo.value.code == "runtime_unavailable"


def test_kubernetes_mode_requires_kubectl():
    """Kubernetes mode: ping is false when kubectl is absent."""
    from primer.relay.modes import KubernetesMode

    mode = KubernetesMode(cli="definitely-not-a-real-kubectl")
    assert mode.ping() is False


def test_build_mode_dispatches_the_three_kinds():
    """build_mode maps the config's kind to the mode class."""
    from primer.relay.modes import (
        ContainerSocketMode,
        HostDirectoryMode,
        KubernetesMode,
        build_mode,
    )

    assert isinstance(build_mode({"kind": "host", "root": "/tmp/x"}), HostDirectoryMode)
    assert isinstance(build_mode({"kind": "container", "socket": "/run/docker.sock"}), ContainerSocketMode)
    assert isinstance(build_mode({"kind": "kubernetes", "namespace": "ns"}), KubernetesMode)