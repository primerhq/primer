"""RelayWorkspaceBackend — workspace provider backed by a remote relay process.

The relay (``primer.relay``) runs on a remote Windows/Linux/macOS machine
and launches workspaces locally (host directories, a container runtime
socket, or Kubernetes). The platform reaches the relay over mutual TLS
and every workspace operation is one JSON request over the relay's mTLS
endpoint (see :mod:`primer.relay.protocol`).

The backend holds the relay's connection settings (endpoint or platform
URL, relay id, CA / client cert / client key) and speaks the protocol;
it never touches the remote machine directly. The TLS fields reuse the
existing ``tls_ca`` / ``tls_cert`` / ``tls_key`` pattern of
:class:`~primer.model.workspace.ContainerConnectionRemote`.
"""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

from primer.model.except_ import ConfigError, NotFoundError
from primer.model.workspace import (
    RemoteConnectionDirect,
    RemoteConnectionRelay,
    RemoteWorkspaceConfig,
    WorkspaceTemplate,
    WorkspaceTemplateOverrides,
)
from primer.relay.protocol import (
    CREATE_PATH,
    DESTROY_PATH,
    GET_PATH,
    LIST_PATH,
    PING_PATH,
    PROTOCOL_VERSION,
    REGISTER_PATH,
    RELAY_ID_HEADER,
)
from primer.workspace.base_backend import BaseWorkspaceBackend
from primer.workspace.relay_workspace import RelayWorkspace

logger = logging.getLogger(__name__)


class RelayWorkspaceBackend(BaseWorkspaceBackend):
    """:class:`WorkspaceProvider` backed by a remote relay over mutual TLS."""

    def __init__(self, config: RemoteWorkspaceConfig) -> None:
        super().__init__()
        if not isinstance(config, RemoteWorkspaceConfig):
            raise ConfigError("provider='remote' requires a RemoteWorkspaceConfig")
        self._config = config
        self._session: aiohttp.ClientSession | None = None
        self._registered = False

    # ---- connection ----------------------------------------------------

    def _endpoint(self) -> str:
        conn = self._config.connection
        if isinstance(conn, RemoteConnectionDirect):
            return conn.url.rstrip("/")
        if isinstance(conn, RemoteConnectionRelay):
            # The relay dials the platform; the platform's own endpoint is
            # where it dispatches back. For a relay-kind connection the
            # platform_url names the platform, and the relay's own endpoint
            # is derived from it (the relay registers and the platform
            # reaches it through the registration).
            return conn.platform_url.rstrip("/")
        raise ConfigError(f"unknown remote connection kind: {conn.kind!r}")

    @property
    def relay_id(self) -> str:
        return self._config.connection.relay_id

    def _ssl_context(self) -> Any:
        """The mutual-TLS client context: verify the relay against the CA,
        present the client cert/key when configured.

        ``tls_ca`` / ``tls_cert`` / ``tls_key`` reuse the container
        remote's pattern: the CA pins the relay's certificate, the client
        cert/key are what the relay verifies.
        """
        import ssl

        conn = self._config.connection
        ca = getattr(conn, "tls_ca", None)
        cert = getattr(conn, "tls_cert", None)
        key = getattr(conn, "tls_key", None)
        if not ca and not cert:
            # No CA and no client cert: a plain TLS connection to the
            # relay (system trust store), which is the minimum the relay
            # accepts (it requires a client cert, so this shape only works
            # against a relay configured with CERT_OPTIONAL).
            return ssl.create_default_context()
        ctx = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
        if cert:
            key_value = key.get_secret_value() if key is not None else None
            if key_value is None:
                raise ConfigError(
                    "a remote provider connection with tls_cert needs tls_key"
                )
            ctx.load_cert_chain(certfile=cert, keyfile=None, )  # key passed below
            # load_cert_chain wants a key file; write the key to a temp file
            # only when the key is inline. When it is a reference it was
            # already resolved to a value by the registry's secret seam.
            import tempfile
            import os

            fd, key_path = tempfile.mkstemp(suffix=".pem")
            try:
                with os.fdopen(fd, "w") as fh:
                    fh.write(key_value)
                ctx.load_cert_chain(certfile=cert, keyfile=key_path)
            finally:
                os.unlink(key_path)
        return ctx

    async def _client_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=self._ssl_context()),
                headers={RELAY_ID_HEADER: self.relay_id},
            )
        return self._session

    async def _request(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        session = await self._client_session()
        async with session.post(self._endpoint() + path, json=body) as resp:
            payload = await resp.json(content_type=None)
            if resp.status >= 400:
                err = payload.get("error", {}) if isinstance(payload, dict) else {}
                raise NotFoundError(
                    f"relay {self.relay_id!r} answered {resp.status}: {err.get('message', payload)}"
                )
            return payload

    # ---- lifecycle -----------------------------------------------------

    async def initialize(self) -> None:
        if self._initialised:
            return
        session = await self._client_session()
        async with session.post(
            self._endpoint() + REGISTER_PATH,
            json={"platform_version": PROTOCOL_VERSION, "relay_id": self.relay_id},
        ) as resp:
            payload = await resp.json(content_type=None)
            if resp.status >= 400:
                err = payload.get("error", {}) if isinstance(payload, dict) else {}
                raise ConfigError(
                    f"relay {self.relay_id!r} refused registration: {err.get('message', payload)}"
                )
            self._registered = True
        self._initialised = True

    async def aclose(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._initialised = False

    # ---- backend operations --------------------------------------------

    async def create(
        self,
        template: WorkspaceTemplate,
        *,
        overrides: WorkspaceTemplateOverrides | None = None,
        workspace_id: str | None = None,
        resolvers: Any = None,
    ) -> RelayWorkspace:
        if not self._initialised:
            await self.initialize()
        merged = self.merge_overrides(template, overrides)
        recipe: dict[str, Any] = {
            "env": merged.env_unwrapped(),
            "init_commands": merged.init_commands,
        }
        payload = await self._request(CREATE_PATH, {
            "workspace_id": workspace_id,
            "recipe": recipe,
        })
        ws = RelayWorkspace(
            workspace_id=payload["workspace_id"],
            backend=self,
            template=template,
            relay_result=payload,
        )
        await self._register(workspace_id or payload["workspace_id"], ws)
        return ws

    async def _reattach(self, workspace_id: str, template: WorkspaceTemplate | None) -> RelayWorkspace | None:
        if not self._initialised:
            await self.initialize()
        payload = await self._request(GET_PATH, {"workspace_id": workspace_id})
        if not payload.get("exists"):
            return None
        return RelayWorkspace(
            workspace_id=workspace_id,
            backend=self,
            template=template,
            relay_result=payload,
        )

    async def list(self) -> list[str]:
        if not self._initialised:
            await self.initialize()
        payload = await self._request(LIST_PATH, {})
        return payload.get("workspaces", [])

    async def destroy(self, workspace_id: str) -> None:
        if not self._initialised:
            await self.initialize()
        await self._request(DESTROY_PATH, {"workspace_id": workspace_id})
        async with self._lock:
            self._workspaces.pop(workspace_id, None)

    async def ping_relay(self) -> bool:
        """Whether the relay is alive (the probe's liveness check)."""
        if not self._initialised:
            await self.initialize()
        payload = await self._request(PING_PATH, {})
        return bool(payload.get("alive"))


__all__ = ["RelayWorkspaceBackend"]