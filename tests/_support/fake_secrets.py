"""Secret provider fakes."""

from __future__ import annotations

from pydantic import SecretStr

from primer.int.secret_provider import SecretProvider


class MappedSecrets(SecretProvider):
    def __init__(self, secrets: dict[str, SecretStr]) -> None:
        self._secrets = secrets

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def get_secret(self, name: str) -> SecretStr | None:
        return self._secrets.get(name)


class DenyingSecretProvider(SecretProvider):
    def __init__(
        self, secrets: dict[str, str], *, denied: frozenset[str] = frozenset()
    ) -> None:
        self._secrets = secrets
        self._denied = denied
        self.calls: list[tuple[str, object]] = []

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def get_secret(self, name: str, *, identity=None) -> SecretStr | None:
        self.calls.append((name, identity))
        if name in self._denied:
            return None
        value = self._secrets.get(name)
        return SecretStr(value) if value is not None else None


class RecordingSecretProvider(SecretProvider):
    def __init__(self, secrets: dict[str, str]) -> None:
        self._secrets = secrets
        self.calls: list[tuple[str, object]] = []

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def get_secret(self, name: str, *, identity=None) -> SecretStr | None:
        self.calls.append((name, identity))
        value = self._secrets.get(name)
        return SecretStr(value) if value is not None else None
