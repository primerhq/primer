"""Abstract base class for Secret providers.

A *Secret provider* resolves named secrets (API keys, tokens, private
keys) to their values at runtime. It is the backing store for
``secret``-sourced workspace file mounts: a workspace template may
declare ``FileMount(source=_SecretSource(name="deploy_key"))`` and the
provider supplies the bytes without the value ever living in the
template row.

One application constructs one provider at startup, calls
``initialize`` once, then resolves secrets on demand:

.. code-block:: python

    provider = SecretProviderFactory.create(config)
    await provider.initialize()
    try:
        token = await provider.get_secret("deploy_key")
    finally:
        await provider.aclose()

Concrete impls bind to one backend (process env, Vault, k8s Secrets,
etc.). The default backend (the ``store`` provider) reads the ``Secret``
table first, then the process env; the ``env`` backend
(:class:`primer.secret.env.EnvSecretProvider`) reads process environment
variables.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from pydantic import SecretStr

if TYPE_CHECKING:
    from primer.access.person import Person


class SecretProvider(ABC):
    """Backend-agnostic resolver for named secrets."""

    @abstractmethod
    async def initialize(self) -> None:
        """Open any backend connections. Idempotent."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release backend resources. Idempotent."""

    @abstractmethod
    async def get_secret(
        self, name: str, *, identity: "Person | None" = None
    ) -> SecretStr | None:
        """Return the secret value for ``name``, or ``None`` if absent.

        ``identity`` is the :class:`~primer.access.person.Person` whose
        access a per-row backend enforces: the store backend resolves a
        row only when the identity holds at least ``read`` on it (a
        ``None`` identity reads only public rows). Backends without
        per-row access (env) ignore it.

        Returning ``None`` (not raising) distinguishes a missing secret
        from a backend failure. Callers that require the secret raise
        their own error on ``None``.
        """
