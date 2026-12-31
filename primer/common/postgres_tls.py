"""The connect arguments of a Postgres config, for every place that opens a connection."""

from __future__ import annotations

import ssl
from typing import Any

from primer.common.tls import pem_lines
from primer.model.except_ import ConfigError
from primer.model.providers.storage import _PostgresBaseConfig


def connect_arguments(config: _PostgresBaseConfig) -> dict[str, Any]:
    """asyncpg's ``host``, ``port``, ``user``, ``password``, ``database`` and, when ``tls`` is set, ``ssl``."""
    arguments: dict[str, Any] = {
        "host": config.hostname,
        "port": config.port,
        "user": config.username,
        "password": config.password.get_secret_value(),
        "database": config.database,
    }
    if config.tls == "verify-full":
        arguments["ssl"] = _verifying_context(config)
    elif config.tls is not None:
        arguments["ssl"] = config.tls
    return arguments


def _verifying_context(config: _PostgresBaseConfig) -> ssl.SSLContext:
    """Checks the certificate and the host name against ``tls_ca``, or the system's CAs."""
    ca = config.tls_ca
    try:
        if not ca:
            return ssl.create_default_context()
        if "-----BEGIN" in ca:
            return ssl.create_default_context(cadata=pem_lines(ca))
        return ssl.create_default_context(cafile=ca)
    except (OSError, ValueError, TypeError) as exc:  # TypeError: PEM text that is not ASCII
        raise ConfigError(f"the CA certificate (tls_ca) for Postgres at {config.hostname} cannot be read") from exc


__all__ = ["connect_arguments"]
