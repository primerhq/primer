"""The self-repair boot step: a patch recorded against another version reads stale (spec 5.4).

The lifespan calls ``mark_self_repair_patches_stale`` after the data
migrations: a patch whose recorded version differs from the running one is
flipped to ``stale`` (it is listed as such and never reapplied), and a patch
of the running version stays ``live``.
"""
from __future__ import annotations

import json
from pathlib import Path

from primer.api._app_lifespan_phases import mark_self_repair_patches_stale
from primer.api.config import AppConfig
from primer.diagnostics.patches import PatchStore, Verification
from primer.model.provider import SqliteConfig, StorageProviderConfig, StorageProviderType
from primer.model.scheduler import RuntimeMode

ORIGINAL = "x = 1\ny = 2\nz = 3\n"

DIFF = """diff --git a/mod.py b/mod.py
--- a/mod.py
+++ b/mod.py
@@ -1,3 +1,3 @@
 x = 1
-y = 2
+y = 22
 z = 3
"""

VERIFICATION = Verification(workspace_id="ws-1", command="uv run pytest", result="1 passed")


def _boot_config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        runtime_mode=RuntimeMode.API,
        auto_bootstrap=True,
        db=StorageProviderConfig(
            provider=StorageProviderType.SQLITE,
            config=SqliteConfig(path=tmp_path / "p.sqlite"),
        ),
    )


def _store(tmp_path: Path) -> PatchStore:
    return PatchStore(tmp_path / "pkg", tmp_path / "self-repair" / "patches")


def _record_a_patch(tmp_path: Path) -> str:
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "mod.py").write_text(ORIGINAL, encoding="utf-8")
    return _store(tmp_path).apply(DIFF, VERIFICATION, None).id


def test_a_boot_marks_a_recorded_patch_of_another_version_stale(tmp_path: Path) -> None:
    patch_id = _record_a_patch(tmp_path)
    # an earlier version applied the patch; the upgrade to the running one
    # left its record behind
    manifest = tmp_path / "self-repair" / "patches" / patch_id / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["version"] = "9.9.9"
    manifest.write_text(json.dumps(data), encoding="utf-8")

    mark_self_repair_patches_stale(_boot_config(tmp_path))

    assert _store(tmp_path).list()[0].state == "stale"


def test_a_boot_keeps_a_patch_of_the_running_version_live(tmp_path: Path) -> None:
    _record_a_patch(tmp_path)

    mark_self_repair_patches_stale(_boot_config(tmp_path))

    assert _store(tmp_path).list()[0].state == "live"


def test_a_boot_without_a_patch_store_does_nothing(tmp_path: Path) -> None:
    mark_self_repair_patches_stale(_boot_config(tmp_path))  # raises nothing
