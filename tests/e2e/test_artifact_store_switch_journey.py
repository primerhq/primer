"""End-to-end: switch the artifact store to a filesystem store and back (plan 09, Task 10).

A filesystem provider is registered against the test's ``tmp_path`` root (its create prepares the folder and root marker), selected for new
writes (the selection probe leaves no files behind), refused deletion while it is the active store, then deselected and deleted cleanly,
leaving no blob file under the root.

The e2e server is a host process (``scripts/e2e/bringup.sh`` runs ``uv run primer api``) run by the same user as pytest, so the test's own
``tmp_path`` serves as the root. The suite runs serially (``-n0``), so no other test writes while this one has the filesystem store selected;
the ``finally`` selects again the store that was active when the test started (read first), whatever happens.
"""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest

PROVIDERS = "/v1/artifact_storage_providers"
ACTIVE = "/v1/artifact_storage_active_config"


def _blobs(root: Path) -> list[Path]:
    return [p for p in root.rglob("artifact-*") if p.is_file() and p.suffix != ".json"]


@pytest.mark.asyncio
async def test_switching_the_store_leaves_it_deletable_when_it_holds_nothing(client, tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    store_id = f"e2e-fs-{uuid4().hex[:8]}"
    provider_created = False
    found = await client.get(ACTIVE)
    assert found.status_code == 200, found.text
    active_before = found.json()["provider_id"]                 # restored at the end, whatever it was
    try:
        # 1. Register the filesystem store: the create prepares the folder and its marker.
        r = await client.post(PROVIDERS, json={"id": store_id, "provider": "filesystem", "config": {"root": str(root)}})
        assert r.status_code == 201, r.text
        provider_created = True
        assert os.path.isfile(root / ".primer-artifact-root")

        # 2. Select it for new files; the selection probe leaves nothing behind.
        r = await client.put(ACTIVE, json={"provider_id": store_id})
        assert r.status_code == 200, r.text
        assert (await client.get(ACTIVE)).json()["provider_id"] == store_id
        assert _blobs(root) == [], "the selection probe left nothing behind"

        # 3. The active store cannot be deleted.
        r = await client.delete(f"{PROVIDERS}/{store_id}")
        assert r.status_code == 409 and r.json()["extensions"]["error"] == "cascade_blocked", r.text
    finally:
        await client.put(ACTIVE, json={"provider_id": active_before})
        if provider_created:
            # It holds no artifacts, so once it is no longer the active store it can be deleted.
            r = await client.delete(f"{PROVIDERS}/{store_id}")
            assert r.status_code == 204, r.text
            assert _blobs(root) == [], "no blob file is left under the root"
