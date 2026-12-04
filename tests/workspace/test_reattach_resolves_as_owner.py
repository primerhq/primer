"""Re-attach resolves template env secrets as the workspace's owner (fix round 1, I-2).

The re-attach used to resolve with no identity (public and env secrets only):
after every process restart, a workspace whose template env named a non-public
secret failed to attach, and the durable placeholder re-entered a public
secret's environment for every principal. The re-attach now resolves as the
workspace's owner (the principal that created it): a secret the owner still
holds keeps the workspace working; one the owner no longer holds fails
closed, naming the secret, never the value. A legacy row without owners
keeps the old no-identity behaviour.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from pydantic import SecretStr

from primer.access.person import Person
from primer.api.registries.workspace_registry import WorkspaceRegistry
from primer.int.secret_provider import SecretProvider
from primer.model.access import Access
from primer.model.except_ import ConfigError
from primer.model.workspace import (
    LocalTemplateConfig,
    LocalWorkspaceConfig,
    Workspace as WorkspaceRow,
    WorkspaceProvider,
    WorkspaceProviderType,
    WorkspaceTemplate,
)

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None, reason="git CLI not available on PATH (the state repo needs it)"
)

VALUE = "env-secret-99"
OWNER = Person("owner-1", "user")


class _SecretProvider(SecretProvider):
    """A secret provider that resolves its one private name only for the identities it holds."""

    def __init__(self, holders: set[str]) -> None:
        self._holders = holders

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def get_secret(self, name: str, *, identity=None) -> SecretStr | None:
        if name != "DEPLOY_KEY":
            return None
        # No identity reads only public and env secrets: this one is private.
        if identity is None or identity.user_id not in self._holders:
            return None
        return SecretStr(VALUE)


def _template() -> WorkspaceTemplate:
    return WorkspaceTemplate(
        id="tpl",
        provider_id="local-1",
        description="",
        backend=LocalTemplateConfig(),
        env={"DEPLOY_KEY": SecretStr("${secret:DEPLOY_KEY}")},
    )


async def _created(fake_storage_provider, tmp_path: Path, holders: set[str]) -> str:
    await fake_storage_provider.get_storage(WorkspaceProvider).create(
        WorkspaceProvider(
            id="local-1",
            provider=WorkspaceProviderType.LOCAL,
            config=LocalWorkspaceConfig(root_path=str(tmp_path)),
            access=Access(public=True),
        )
    )
    registry = WorkspaceRegistry(
        fake_storage_provider, secret_provider=_SecretProvider(holders)
    )
    created = await registry.create(
        template=_template(),
        workspace_id="proj",
        access=Access.owned_by(OWNER.user_id),
        person=OWNER,
    )
    return created.id


async def test_a_reattach_with_a_secret_the_owner_still_holds_keeps_the_workspace(
    fake_storage_provider, tmp_path: Path
) -> None:
    ws_id = await _created(fake_storage_provider, tmp_path, {"owner-1"})

    fresh = await WorkspaceRegistry(
        fake_storage_provider, secret_provider=_SecretProvider({"owner-1"})
    ).get_workspace(ws_id)  # another process: re-attach from disk

    assert fresh._env == {"DEPLOY_KEY": VALUE}


async def test_a_reattach_with_the_owner_grant_revoked_fails_closed_naming_the_secret(
    fake_storage_provider, tmp_path: Path
) -> None:
    ws_id = await _created(fake_storage_provider, tmp_path, {"owner-1"})

    with pytest.raises(ConfigError) as caught:
        await WorkspaceRegistry(
            fake_storage_provider, secret_provider=_SecretProvider(set())
        ).get_workspace(ws_id)

    # The status names the secret, never the value (fix round 1, I-2).
    assert "DEPLOY_KEY" in str(caught.value)
    assert "workspace owner" in str(caught.value)
    assert VALUE not in str(caught.value)
    # And the failure repeats on the next attach: nothing is half-attached.
    with pytest.raises(ConfigError):
        await WorkspaceRegistry(
            fake_storage_provider, secret_provider=_SecretProvider(set())
        ).get_workspace(ws_id)


async def test_a_legacy_row_without_a_recorded_owner_says_so_and_fails_closed(
    fake_storage_provider, tmp_path: Path
) -> None:
    # A legacy row whose access block recorded no owner has no one to
    # re-share with: the fail-closed status must say the workspace has no
    # recorded owner (fix round 2, M-R2), naming the secret, never the value.
    ws_id = await _created(fake_storage_provider, tmp_path, {"owner-1"})
    storage = fake_storage_provider.get_storage(WorkspaceRow)
    row = await storage.get(ws_id)
    await storage.update(row.model_copy(update={"access": Access()}))

    with pytest.raises(ConfigError) as caught:
        await WorkspaceRegistry(
            fake_storage_provider, secret_provider=_SecretProvider(set())
        ).get_workspace(ws_id)

    message = str(caught.value)
    assert "DEPLOY_KEY" in message
    assert "no recorded owner" in message
    assert "workspace owner" not in message
    assert VALUE not in message
