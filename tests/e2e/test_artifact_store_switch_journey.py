"""Switch the artifact store to a filesystem store and back.

Creating it prepares the folder and its marker, selecting it leaves no probe file, the active store cannot be deleted,
and it deletes cleanly once deselected. The server shares pytest's user, so ``tmp_path`` is the root, and the suite runs
serially. ``finally`` restores the old store.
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
            # It holds no artifacts, so it can be deleted once it is not active.
            r = await client.delete(f"{PROVIDERS}/{store_id}")
            assert r.status_code == 204, r.text
            assert _blobs(root) == [], "no blob file is left under the root"
