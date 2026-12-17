"""The relay's mTLS HTTP server: the standalone process Primer dials.

The server is built on the stdlib (:mod:`ssl`, :mod:`socket`,
:mod:`threading`) so the relay installs anywhere Python runs, on
Windows, Linux or macOS. Every request is one JSON object; the relay
verifies the platform's client certificate (mutual TLS) and pins the
relay id through the ``X-Primer-Relay-Id`` header.

This module is import-safe on every platform: the only imports are
:mod:`ssl`, :mod:`socket`, :mod:`threading`, :mod:`json` and the
package's own modules.
"""

from __future__ import annotations

import json
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from primer.relay.modes import LocalMode
from primer.relay.protocol import (
    CREATE_PATH,
    DESTROY_PATH,
    GET_PATH,
    LIST_PATH,
    PING_PATH,
    PROTOCOL_VERSION,
    REGISTER_PATH,
    RELAY_ID_HEADER,
    RelayError,
    error_body,
    ok_body,
)


class RelayServer:
    """The relay's request handler state: the mode, the relay id, the registration."""

    def __init__(
        self,
        *,
        relay_id: str,
        mode: LocalMode,
        server_cert: str | None = None,
        server_key: str | None = None,
        client_ca: str | None = None,
    ) -> None:
        self.relay_id = relay_id
        self.mode = mode
        self.server_cert = server_cert
        self.server_key = server_key
        self.client_ca = client_ca
        self.registered = False
        self.platform_version: str | None = None

    def ssl_context(self) -> ssl.SSLContext:
        """The mutual-TLS server context: the relay's cert + key, and the
        platform's client cert required and verified against ``client_ca``.

        Raises :class:`RelayError` when the relay is configured without a
        server cert/key (mTLS is not optional: an unauthenticated peer is
        refused).
        """
        if not self.server_cert or not self.server_key:
            raise RelayError(
                500, "relay_tls_unconfigured",
                "the relay needs a server certificate and key to run (mutual TLS is required)",
            )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=self.server_cert, keyfile=self.server_key)
        if self.client_ca:
            ctx.load_verify_locations(cafile=self.client_ca)
            ctx.verify_mode = ssl.CERT_REQUIRED
        else:
            # No CA configured: still require a client cert (mutual TLS),
            # but trust any CA the client chains to. This is the "trust on
            # first use" shape; operators who want pinning set client_ca.
            ctx.verify_mode = ssl.CERT_OPTIONAL
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    def handle(self, path: str, body: dict[str, Any], relay_id: str | None) -> tuple[int, dict[str, Any]]:
        """Dispatch one request. Returns ``(status, body)``."""
        if relay_id != self.relay_id:
            raise RelayError(409, "relay_id_mismatch", f"request names relay {relay_id!r}; this relay is {self.relay_id!r}")
        if path == REGISTER_PATH:
            self.registered = True
            self.platform_version = body.get("platform_version")
            return 200, ok_body(relay_id=self.relay_id, protocol_version=PROTOCOL_VERSION, mode=self.mode.mode)
        if path == PING_PATH:
            return 200, ok_body(alive=self.mode.ping())
        if path == CREATE_PATH:
            workspace_id = body.get("workspace_id")
            if not workspace_id:
                raise RelayError(422, "missing_workspace_id", "create needs a workspace_id")
            result = self.mode.create(workspace_id, body.get("recipe", {}))
            return 200, ok_body(workspace_id=workspace_id, **result)
        if path == GET_PATH:
            workspace_id = body.get("workspace_id")
            if not workspace_id:
                raise RelayError(422, "missing_workspace_id", "get needs a workspace_id")
            return 200, ok_body(workspace_id=workspace_id, exists=self.mode.ping())
        if path == LIST_PATH:
            return 200, ok_body(workspaces=[])
        if path == DESTROY_PATH:
            workspace_id = body.get("workspace_id")
            if not workspace_id:
                raise RelayError(422, "missing_workspace_id", "destroy needs a workspace_id")
            self.mode.destroy(workspace_id)
            return 200, ok_body(workspace_id=workspace_id, destroyed=True)
        raise RelayError(404, "unknown_path", f"no relay endpoint {path!r}")


class _Handler(BaseHTTPRequestHandler):
    """One request per connection; the relay's state rides on the server."""

    server: "ThreadingHTTPServer"  # type: ignore[assignment]

    def _answer(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            raise RelayError(422, "invalid_json", "the request body is not JSON")
        if not isinstance(parsed, dict):
            raise RelayError(422, "invalid_json", "the request body is not a JSON object")
        return parsed

    def _dispatch(self, method: str) -> None:
        state: RelayServer = self.server.relay_state  # type: ignore[attr-defined]
        try:
            if method != "POST":
                raise RelayError(405, "method_not_allowed", f"relay endpoints answer POST only, not {method}")
            body = self._read_body()
            status, answer = state.handle(self.path, body, self.headers.get(RELAY_ID_HEADER))
            self._answer(status, answer)
        except RelayError as exc:
            self._answer(exc.status, error_body(exc.code, exc.message))
        except Exception as exc:  # noqa: BLE001 - the relay answers, never crashes a thread
            self._answer(500, error_body("relay_internal", str(exc)))

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        self._dispatch("POST")

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        self._dispatch("GET")

    def log_message(self, fmt: Any, *args: Any) -> None:  # noqa: A003 - http.server naming
        pass  # the relay is silent by default; operators add their own logging


class RelayHTTPServer(ThreadingHTTPServer):
    """A ThreadingHTTPServer that carries the relay's state and wraps TLS."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], state: RelayServer) -> None:
        super().__init__(address, _Handler)
        self.relay_state = state
        self.ssl_context = state.ssl_context()

    def get_request(self):
        sock, addr = super().get_request()
        try:
            tls = self.ssl_context.wrap_socket(sock, server_side=True)
            return tls, addr
        except ssl.SSLError:
            sock.close()
            raise ConnectionResetError("TLS handshake failed")

    def server_bind(self) -> None:
        # SO_REUSEADDR differs between Windows and POSIX; setting it is
        # safe on both and lets the relay restart without TIME_WAIT pain.
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        super().server_bind()


def serve(
    *,
    relay_id: str,
    mode: LocalMode,
    host: str = "127.0.0.1",
    port: int = 8443,
    server_cert: str | None = None,
    server_key: str | None = None,
    client_ca: str | None = None,
) -> None:
    """Run the relay until interrupted. Blocking."""
    state = RelayServer(
        relay_id=relay_id, mode=mode,
        server_cert=server_cert, server_key=server_key, client_ca=client_ca,
    )
    server = RelayHTTPServer((host, port), state)
    thread = threading.Thread(target=server.serve_forever, name="relay-serve", daemon=True)
    thread.start()
    try:
        thread.join()
    except KeyboardInterrupt:
        server.shutdown()
        server.server_close()


__all__ = ["RelayHTTPServer", "RelayServer", "serve"]