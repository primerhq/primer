"""The session-signing secret.

It is ``AuthConfig.session_secret`` (``PRIMER_AUTH__SESSION_SECRET`` or ``PRIMER_SESSION_SECRET``), else the one in
``system_state``, generated on first need (only if none is stored, and the stored value is returned).
"""

from __future__ import annotations

import secrets

from primer.api.config import AuthConfig
from primer.int.storage_provider import StorageProvider


def _generate_secret() -> str:
    """Cryptographically secure 32-byte hex secret (256 bits)."""
    return secrets.token_hex(32)


async def resolve_session_secret(
    *, storage: StorageProvider, auth_config: AuthConfig,
) -> str:
    """Return the secret to use for cookie signing, persisting a
    freshly generated one if neither the env var nor the DB has a value."""
    if auth_config.session_secret:
        return auth_config.session_secret
    state = await storage.get_system_state()
    if state.session_secret:
        return state.session_secret
    await storage.set_session_secret(_generate_secret())
    # A process booting alongside may have stored its secret first; the stored one is the only one every process agrees on.
    return (await storage.get_system_state()).session_secret
