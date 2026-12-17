"""The Primer relay wire protocol: one JSON object per HTTP request/response.

The relay (``primer.relay``) is a standalone process on a remote
Windows/Linux/macOS machine. The platform reaches it over mutual TLS and
every operation is ONE JSON object over ONE HTTP request/response — no
streaming, no framing beyond HTTP itself. This module is the single
definition of the protocol both sides import, so a change here cannot
silently split the two.

Framing decision (recorded in docs/design-notes.md): JSON over HTTP, not
WebSocket. Reasons: the platform already ships ``aiohttp`` (client) and
the relay needs no extra server dependency (the relay uses the stdlib
``http.server`` + ``ssl``); request/response maps 1:1 onto the
``WorkspaceBackend`` calls; mTLS is the transport's job, so the protocol
carries no auth of its own beyond the relay-id pin; and a plain HTTP
surface is the easiest to firewall, proxy and test.

Endpoints (all POST, JSON body, JSON answer):

* ``/_primer/relay/v1/register``    — the relay announces itself (id,
  platform version, local mode). The platform answers with its own id.
* ``/_primer/relay/v1/ping``        — liveness.
* ``/_primer/relay/v1/workspaces``  — create a workspace (backend call).
* ``/_primer/relay/v1/workspaces/get`` — re-attach / fetch a handle.
* ``/_primer/relay/v1/workspaces/list`` — list workspace ids.
* ``/_primer/relay/v1/workspaces/destroy`` — destroy a workspace.

Every request carries the header ``X-Primer-Relay-Id`` with the relay's
id; a request whose header differs from the relay's registered id is
refused (409). The relay verifies the platform's client certificate
(mutual TLS); the platform verifies the relay's certificate against the
configured CA and pins the relay id.
"""

from __future__ import annotations

from typing import Any

#: The protocol version both sides advertise. Bumped on any incompatible
#: wire change; a mismatch refuses the register handshake.
PROTOCOL_VERSION = "1.0"

#: The URL prefix every relay endpoint lives under.
PREFIX = "/_primer/relay/v1"

#: The header carrying the relay's id on every request.
RELAY_ID_HEADER = "X-Primer-Relay-Id"

REGISTER_PATH = PREFIX + "/register"
PING_PATH = PREFIX + "/ping"
CREATE_PATH = PREFIX + "/workspaces"
GET_PATH = PREFIX + "/workspaces/get"
LIST_PATH = PREFIX + "/workspaces/list"
DESTROY_PATH = PREFIX + "/workspaces/destroy"

#: The relay's local modes. Each maps to how the relay materialises a
#: workspace on its own machine.
LOCAL_MODES = ("host", "container", "kubernetes")


class RelayError(Exception):
    """A protocol-level refusal the relay answers with a status code."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def error_body(code: str, message: str) -> dict[str, Any]:
    """The JSON body of an error answer."""
    return {"ok": False, "error": {"code": code, "message": message}}


def ok_body(**fields: Any) -> dict[str, Any]:
    """The JSON body of a successful answer."""
    return {"ok": True, **fields}


__all__ = [
    "CREATE_PATH",
    "DESTROY_PATH",
    "GET_PATH",
    "LIST_PATH",
    "LOCAL_MODES",
    "PING_PATH",
    "PREFIX",
    "PROTOCOL_VERSION",
    "REGISTER_PATH",
    "RELAY_ID_HEADER",
    "RelayError",
    "error_body",
    "ok_body",
]