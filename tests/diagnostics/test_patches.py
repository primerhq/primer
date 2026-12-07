"""Unit tests for the patch store that applies verified diffs to the installed package."""

from __future__ import annotations

import os
import threading
from hashlib import sha256
from pathlib import Path

import pytest

from primer.diagnostics.patches import (
    PatchRefused,
    PatchRecord,
    PatchStore,
    Verification,
)

ORIGINAL = "x = 1\ny = 2\nz = 3\n"
PATCHED = "x = 1\ny = 22\nz = 3\n"

DIFF = """diff --git a/mod.py b/mod.py
--- a/mod.py
+++ b/mod.py
@@ -1,3 +1,3 @@
 x = 1
-y = 2
+y = 22
 z = 3
"""

NEW_FILE_DIFF = """diff --git a/extra.py b/extra.py
--- /dev/null
+++ b/extra.py
@@ -0,0 +1,2 @@
+n1 = 1
+n2 = 2
"""

BAD_HUNK_DIFF = """diff --git a/mod.py b/mod.py
--- a/mod.py
+++ b/mod.py
@@ -1,3 +1,3 @@
 x = 1
-y = 999
+y = 22
 z = 3
"""

OUTSIDE = "o = 1\n"

TIMESTAMPED_DIFF = "--- a/mod.py\t2026-12-07 10:00:00.000000000 +0000\n+++ b/mod.py\t2026-12-07 10:00:01.000000000 +0000\n@@ -1,3 +1,3 @@\n x = 1\n-y = 2\n+y = 22\n z = 3\n"

TIMESTAMPED_NEW_FILE_DIFF = "--- /dev/null\t2026-12-07 10:00:00.000000000 +0000\n+++ b/extra.py\t2026-12-07 10:00:01.000000000 +0000\n@@ -0,0 +1,2 @@\n+n1 = 1\n+n2 = 2\n"

DELETE_DIFF = """diff --git a/extra.py b/extra.py
--- a/extra.py
+++ /dev/null
@@ -1,2 +0,0 @@
-n1 = 1
-n2 = 2
"""

VERIFICATION = Verification(workspace_id="ws-1", command="uv run pytest", result="1 passed")


def _hash(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _write_pkg(root: Path) -> None:
    root.mkdir(parents=True)
    (root / "mod.py").write_text(ORIGINAL, encoding="utf-8")


def _snapshot(base: Path) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for p in sorted(base.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[str(p.relative_to(base))] = p.read_bytes()
    return out


def _store(root: Path, tmp: Path) -> PatchStore:
    return PatchStore(root, tmp / "store")


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path) -> Path:
    root = tmp_path / "pkg"
    _write_pkg(root)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "target.py").write_text(OUTSIDE, encoding="utf-8")
    (root / "link.py").symlink_to(outside / "target.py")
    return root


def test_clean_diff_applies_and_records_files(root: Path, tmp_path: Path) -> None:
    store = _store(root, tmp_path)
    record = store.apply(DIFF, VERIFICATION, session_id="sess-1")
    assert isinstance(record, PatchRecord)
    assert record.state == "live"
    assert record.session_id == "sess-1"
    assert record.version
    assert record.verification == VERIFICATION
    assert (root / "mod.py").read_text(encoding="utf-8") == PATCHED
    assert len(record.files) == 1
    pf = record.files[0]
    assert pf.path == "mod.py"
    assert pf.sha256_before == _hash(ORIGINAL)
    assert pf.sha256_after == _hash(PATCHED)
    originals = tmp_path / "store" / record.id / "originals" / "mod.py"
    assert originals.read_bytes() == ORIGINAL.encode("utf-8")
    assert (tmp_path / "store" / record.id / "manifest.json").is_file()
    listed = store.list()
    assert len(listed) == 1
    assert listed[0].id == record.id
    assert listed[0].verification == record.verification


def test_timestamped_headers_record_tab_free_path_and_revert(
    root: Path, tmp_path: Path
) -> None:
    store = _store(root, tmp_path)
    record = store.apply(TIMESTAMPED_DIFF, VERIFICATION, None)
    assert len(record.files) == 1
    assert record.files[0].path == "mod.py"
    assert "\t" not in record.files[0].path
    assert record.files[0].sha256_before == _hash(ORIGINAL)
    assert record.files[0].sha256_after == _hash(PATCHED)
    assert (tmp_path / "store" / record.id / "originals" / "mod.py").is_file()
    assert (root / "mod.py").read_text(encoding="utf-8") == PATCHED
    reverted = store.revert(record.id)
    assert reverted.state == "reverted"
    assert (root / "mod.py").read_text(encoding="utf-8") == ORIGINAL


def test_timestamped_dev_null_new_file_applies(root: Path, tmp_path: Path) -> None:
    store = _store(root, tmp_path)
    record = store.apply(TIMESTAMPED_NEW_FILE_DIFF, VERIFICATION, None)
    assert record.files[0].path == "extra.py"
    assert (root / "extra.py").read_text(encoding="utf-8") == "n1 = 1\nn2 = 2\n"


def test_dotdot_path_is_refused_and_changes_nothing(root: Path, tmp_path: Path) -> None:
    diff = DIFF.replace("+++ b/mod.py", "+++ b/../outside.py")
    store = _store(root, tmp_path)
    before = _snapshot(tmp_path)
    with pytest.raises(PatchRefused, match="package root"):
        store.apply(diff, VERIFICATION, None)
    assert _snapshot(tmp_path) == before
    assert store.list() == []


def test_absolute_path_is_refused_and_changes_nothing(root: Path, tmp_path: Path) -> None:
    diff = DIFF.replace("+++ b/mod.py", f"+++ {tmp_path / 'abs.py'}")
    store = _store(root, tmp_path)
    before = _snapshot(tmp_path)
    with pytest.raises(PatchRefused, match="package root"):
        store.apply(diff, VERIFICATION, None)
    assert _snapshot(tmp_path) == before
    assert store.list() == []


def test_symlink_escape_is_refused_and_changes_nothing(root: Path, tmp_path: Path) -> None:
    diff = """diff --git a/link.py b/link.py
--- a/link.py
+++ b/link.py
@@ -1 +1 @@
-o = 1
+o = 999
"""
    store = _store(root, tmp_path)
    before = _snapshot(tmp_path)
    with pytest.raises(PatchRefused, match="package root"):
        store.apply(diff, VERIFICATION, None)
    assert _snapshot(tmp_path) == before
    assert store.list() == []
    assert (tmp_path / "outside" / "target.py").read_text(encoding="utf-8") == OUTSIDE


SYMLINK_DIFF = """diff --git a/evil_link b/evil_link
new file mode 120000
index 0000000..1234567
--- /dev/null
+++ b/evil_link
@@ -0,0 +1 @@
+/outside/target
"""


def test_symlink_mode_diff_is_refused_and_creates_no_link(
    root: Path, tmp_path: Path
) -> None:
    store = _store(root, tmp_path)
    before = _snapshot(tmp_path)
    with pytest.raises(PatchRefused, match="symlink"):
        store.apply(SYMLINK_DIFF, VERIFICATION, None)
    assert not (root / "evil_link").exists()
    assert not (root / "evil_link").is_symlink()
    assert _snapshot(tmp_path) == before
    assert store.list() == []


def test_hunk_that_does_not_apply_is_refused_and_changes_nothing(
    root: Path, tmp_path: Path
) -> None:
    store = _store(root, tmp_path)
    before = _snapshot(tmp_path)
    with pytest.raises(PatchRefused, match="does not apply"):
        store.apply(BAD_HUNK_DIFF, VERIFICATION, None)
    assert _snapshot(tmp_path) == before
    assert store.list() == []


def test_empty_verification_result_is_refused(root: Path, tmp_path: Path) -> None:
    store = _store(root, tmp_path)
    before = _snapshot(tmp_path)
    with pytest.raises(PatchRefused, match="verification"):
        store.apply(
            DIFF,
            Verification(workspace_id="ws-1", command="pytest", result=""),
            None,
        )
    assert _snapshot(tmp_path) == before
    assert store.list() == []


def test_revert_restores_originals(root: Path, tmp_path: Path) -> None:
    store = _store(root, tmp_path)
    record = store.apply(DIFF, VERIFICATION, None)
    reverted = store.revert(record.id)
    assert (root / "mod.py").read_text(encoding="utf-8") == ORIGINAL
    assert reverted.state == "reverted"
    assert store.list()[0].state == "reverted"


def test_revert_removes_file_created_by_patch(root: Path, tmp_path: Path) -> None:
    store = _store(root, tmp_path)
    record = store.apply(NEW_FILE_DIFF, VERIFICATION, None)
    assert (root / "extra.py").is_file()
    reverted = store.revert(record.id)
    assert not (root / "extra.py").exists()
    assert reverted.state == "reverted"


def test_revert_restores_file_deleted_by_patch(root: Path, tmp_path: Path) -> None:
    (root / "extra.py").write_text("n1 = 1\nn2 = 2\n", encoding="utf-8")
    store = _store(root, tmp_path)
    record = store.apply(DELETE_DIFF, VERIFICATION, None)
    assert not (root / "extra.py").exists()
    assert record.files[0].sha256_after is None
    reverted = store.revert(record.id)
    assert (root / "extra.py").read_text(encoding="utf-8") == "n1 = 1\nn2 = 2\n"
    assert reverted.state == "reverted"


def test_revert_after_change_refuses_and_names_file(root: Path, tmp_path: Path) -> None:
    store = _store(root, tmp_path)
    record = store.apply(DIFF, VERIFICATION, None)
    (root / "mod.py").write_text(PATCHED + "# touched\n", encoding="utf-8")
    with pytest.raises(PatchRefused, match="mod.py"):
        store.revert(record.id)
    assert (root / "mod.py").read_text(encoding="utf-8") == PATCHED + "# touched\n"


def test_revert_unknown_id_is_refused(root: Path, tmp_path: Path) -> None:
    store = _store(root, tmp_path)
    with pytest.raises(PatchRefused, match="unknown patch"):
        store.revert("nope")


def test_refusals_carry_their_kind(root: Path, tmp_path: Path) -> None:
    """The routes and the tools map their shapes on the kind, not the words (review A, Minor 3)."""
    store = _store(root, tmp_path)
    record = store.apply(DIFF, VERIFICATION, None)

    with pytest.raises(PatchRefused) as known:
        store.revert("nope")
    assert known.value.kind == "not_found"

    (root / "mod.py").write_text(PATCHED + "# touched\n", encoding="utf-8")
    with pytest.raises(PatchRefused) as drifted:
        store.revert(record.id)
    assert drifted.value.kind == "conflict"
    assert drifted.value.changed == ("mod.py",)

    (root / "mod.py").write_text(PATCHED, encoding="utf-8")
    assert store.revert(record.id).state == "reverted"
    with pytest.raises(PatchRefused) as stale:
        store.revert(record.id)
    assert stale.value.kind == "not_live"


def test_read_only_package_root_is_refused_and_changes_nothing(tmp_path: Path) -> None:
    root = tmp_path / "pkg"
    _write_pkg(root)
    store = _store(root, tmp_path)
    os.chmod(root, 0o555)
    try:
        with pytest.raises(PatchRefused, match="read-only"):
            store.apply(DIFF, VERIFICATION, None)
    finally:
        os.chmod(root, 0o755)
    assert (root / "mod.py").read_text(encoding="utf-8") == ORIGINAL
    assert store.list() == []


def test_unreadable_manifest_is_skipped_and_logged(
    root: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bad_dir = tmp_path / "store" / "bad-id"
    bad_dir.mkdir(parents=True)
    (bad_dir / "manifest.json").write_text("{not json", encoding="utf-8")
    store = _store(root, tmp_path)
    with caplog.at_level("WARNING", logger="primer.diagnostics.patches"):
        assert store.list() == []
    assert any("unreadable manifest" in record.message for record in caplog.records)


def test_two_threads_applying_same_diff_end_with_one_applied(
    root: Path, tmp_path: Path
) -> None:
    store = _store(root, tmp_path)
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, object]] = []

    def worker() -> None:
        barrier.wait()
        try:
            outcomes.append(("applied", store.apply(DIFF, VERIFICATION, None)))
        except PatchRefused as exc:
            outcomes.append(("refused", exc.reason))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(kind for kind, _ in outcomes) == ["applied", "refused"]
    assert (root / "mod.py").read_text(encoding="utf-8") == PATCHED
    records = store.list()
    assert len(records) == 1
    assert records[0].state == "live"


NEW_SUBPACKAGE_DIFF = """diff --git a/newsub/mod.py b/newsub/mod.py
new file mode 100644
index 0000000..1111111
--- /dev/null
+++ b/newsub/mod.py
@@ -0,0 +1,2 @@
+n1 = 1
+n2 = 2
"""


def test_new_file_in_missing_directory_applies_and_revert_removes_dirs(
    root: Path, tmp_path: Path
) -> None:
    store = _store(root, tmp_path)
    record = store.apply(NEW_SUBPACKAGE_DIFF, VERIFICATION, None)
    assert (root / "newsub" / "mod.py").read_text(encoding="utf-8") == "n1 = 1\nn2 = 2\n"
    assert record.files[0].sha256_before is None
    reverted = store.revert(record.id)
    assert reverted.state == "reverted"
    assert not (root / "newsub" / "mod.py").exists()
    assert not (root / "newsub").exists()


def test_remove_empty_parents_outside_root_removes_nothing(
    root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside-empty"
    outside.mkdir()
    store = _store(root, tmp_path)
    store._remove_empty_parents(outside)
    assert outside.exists()


def test_mark_stale_flips_live_records_of_another_version(root: Path, tmp_path: Path) -> None:
    store = _store(root, tmp_path)
    record = store.apply(DIFF, VERIFICATION, None)
    assert store.mark_stale("9.9.9") == 1
    assert store.list()[0].state == "stale"
    assert store.mark_stale(record.version) == 0
