"""Tests for runtime/primer_runtime/poll.py: the poller that follows no links.

What the poller has to do:
    create, change, delete and rename are seen;
    a link to a folder it may not read does not end the watch;
    vanishing files are ignored;
    time in nanoseconds plus size is compared;
    a folder deleted and made again is seen;
    the pause is 0.3 s or five times the last walk, whichever is longer;
    a stop that is asked for lands within a second.

The 20,000-file tree is made ONCE (module-scoped fixture) and the walk is timed
against it: one walk must use less than a fifth of one core.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from watchfiles import Change

from primer_runtime import poll, watch
from primer_runtime.poll import (
    MIN_PAUSE_S,
    PAUSE_FACTOR,
    PollWatcher,
    _diff,
    _pause_after,
    _walk,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _record_walks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[float, float]]:
    """Every walk from here on, as (start, end)."""
    walks: list[tuple[float, float]] = []
    real = poll._walk

    def timed(dirs: list[str]) -> dict[str, tuple[int, int]]:
        started = time.monotonic()
        found = real(dirs)
        walks.append((started, time.monotonic()))
        return found

    monkeypatch.setattr(poll, "_walk", timed)
    return walks


def _wait_for(watcher: PollWatcher, want: set[tuple[Change, str]], stop: threading.Event,
              timeout: float = 5.0) -> set[tuple[Change, str]]:
    """Drive ``watcher.watch`` until *want* is a subset of what was seen, or the timeout hits."""
    seen: set[tuple[Change, str]] = set()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not stop.is_set():
        raw = watcher.watch(0, 50, 500, stop)
        if isinstance(raw, set):
            seen |= raw
            if want <= seen:
                return seen
    return seen


def _drain(watcher: PollWatcher, stop: threading.Event, timeout: float = 2.0) -> set[tuple[Change, str]]:
    """Collect everything the watcher reports until the deadline, for negative assertions."""
    seen: set[tuple[Change, str]] = set()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        raw = watcher.watch(0, 50, 200, stop)
        if isinstance(raw, set):
            seen |= raw
    return seen


# ---------------------------------------------------------------------------
# create, change, delete, rename
# ---------------------------------------------------------------------------


def test_create_change_delete_and_rename_are_seen(tmp_path: Path) -> None:
    watcher = PollWatcher([str(tmp_path)])
    stop = threading.Event()

    (tmp_path / "new.txt").write_text("hello")
    seen = _wait_for(watcher, {(Change.added, str(tmp_path / "new.txt"))}, stop)
    assert (Change.added, str(tmp_path / "new.txt")) in seen

    (tmp_path / "new.txt").write_text("hello, world")  # bigger: size moved
    seen = _wait_for(watcher, {(Change.modified, str(tmp_path / "new.txt"))}, stop)
    assert (Change.modified, str(tmp_path / "new.txt")) in seen

    (tmp_path / "new.txt").unlink()
    seen = _wait_for(watcher, {(Change.deleted, str(tmp_path / "new.txt"))}, stop)
    assert (Change.deleted, str(tmp_path / "new.txt")) in seen

    (tmp_path / "a.txt").write_text("rename me")
    _wait_for(watcher, {(Change.added, str(tmp_path / "a.txt"))}, stop)
    (tmp_path / "a.txt").rename(tmp_path / "b.txt")  # watchfiles reads a rename as added + deleted
    seen = _wait_for(watcher, {(Change.added, str(tmp_path / "b.txt")),
                               (Change.deleted, str(tmp_path / "a.txt"))}, stop)
    assert (Change.added, str(tmp_path / "b.txt")) in seen
    assert (Change.deleted, str(tmp_path / "a.txt")) in seen


# ---------------------------------------------------------------------------
# a link to a folder it may not read does not end the watch
# ---------------------------------------------------------------------------


def test_link_to_an_unreadable_folder_does_not_end_the_watch(tmp_path: Path) -> None:
    inside = tmp_path / "inside"
    inside.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    hidden = outside / "hidden.txt"
    hidden.write_text("behind the link")
    outside.chmod(0o000)  # the folder may not be read or listed
    link = tmp_path / "link"
    link.symlink_to(outside, target_is_directory=True)
    try:
        watcher = PollWatcher([str(tmp_path)])
        stop = threading.Event()
        (tmp_path / "file.txt").write_text("watch me")
        seen = _wait_for(watcher, {(Change.added, str(tmp_path / "file.txt"))}, stop, timeout=3.0)
        # The watch is alive and keeps reporting after the link: the walk went on.
        (tmp_path / "file.txt").unlink()
        seen = _wait_for(watcher, {(Change.deleted, str(tmp_path / "file.txt"))}, stop, timeout=3.0)
        assert (Change.deleted, str(tmp_path / "file.txt")) in seen
    finally:
        outside.chmod(0o755)


def test_links_are_never_walked_into(tmp_path: Path) -> None:
    # A link to a folder with a file inside: the poller records the link, never the file behind it.
    target = tmp_path / "target"
    target.mkdir()
    (target / "hidden.txt").write_text("x")
    (tmp_path / "link").symlink_to(target, target_is_directory=True)
    snapshot = _walk([str(tmp_path)])
    assert str(tmp_path / "link") in snapshot  # the link itself is an entry
    assert str(tmp_path / "link" / "hidden.txt") not in snapshot  # never followed
    assert not any(p.startswith(str(tmp_path / "link") + os.sep) for p in snapshot)


class _Listing:
    """What ``os.scandir`` returns, with entries of the test's choosing."""

    def __init__(self, entries: list) -> None:
        self.entries = entries

    def __enter__(self) -> "_Listing":
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def __iter__(self):
        return iter(self.entries)


class _Entry:
    """A real entry, with one of its answers changed."""

    def __init__(self, entry: os.DirEntry, *, gone: bool = False, junction: bool = False) -> None:
        self.path, self.name = entry.path, entry.name
        self._entry, self._gone, self._junction = entry, gone, junction

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        if self._gone:
            raise FileNotFoundError(self.path)
        return self._entry.stat(follow_symlinks=follow_symlinks)

    def is_junction(self) -> bool:
        return self._junction


def _listing_with(monkeypatch: pytest.MonkeyPatch, name: str, **changed: bool) -> None:
    real = os.scandir

    def listing(path: str) -> _Listing:
        with real(path) as found:
            return _Listing([_Entry(entry, **changed) if entry.name == name else entry for entry in found])

    monkeypatch.setattr(os, "scandir", listing)


def test_a_junction_is_not_walked_into(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A junction is a link to a folder on Windows, and lstat does not say so.
    (tmp_path / "door").mkdir()
    (tmp_path / "door" / "behind.txt").write_text("x")
    _listing_with(monkeypatch, "door", junction=True)

    assert set(_walk([str(tmp_path)])) == {str(tmp_path / "door")}


@pytest.mark.skipif(sys.platform != "win32", reason="junctions")
def test_a_real_junction_is_not_walked_into(tmp_path: Path) -> None:
    outside, root = tmp_path / "outside", tmp_path / "ws"
    outside.mkdir()
    root.mkdir()
    (outside / "behind.txt").write_text("x")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "door"), str(outside)], check=True, capture_output=True)

    assert set(_walk([str(root)])) == {str(root / "door")}
    assert _walk([str(root / "door")]) == {}  # nor when the watched folder itself is one


def test_a_folder_that_cannot_be_listed_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "shut").mkdir()
    (tmp_path / "open.txt").write_text("x")
    real = os.scandir

    def listing(path: str):
        if path == str(tmp_path / "shut"):
            raise PermissionError(path)
        return real(path)

    monkeypatch.setattr(os, "scandir", listing)

    assert set(_walk([str(tmp_path)])) == {str(tmp_path / "shut"), str(tmp_path / "open.txt")}


def test_an_entry_gone_before_it_is_looked_at_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "kept.txt").write_text("x")
    (tmp_path / "gone.txt").write_text("x")
    _listing_with(monkeypatch, "gone.txt", gone=True)

    assert set(_walk([str(tmp_path)])) == {str(tmp_path / "kept.txt")}


# ---------------------------------------------------------------------------
# when it is used
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("value", "polls"), [("1", True), ("true", True), ("", False), ("false", False)])
def test_forced_polling_uses_this_poller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str, polls: bool,
) -> None:
    monkeypatch.setenv("WATCHFILES_FORCE_POLLING", value)

    with watch._build_watcher([str(tmp_path)]) as built:
        assert isinstance(built, PollWatcher) is polls


def test_a_watched_folder_that_became_a_link_is_not_walked(tmp_path: Path) -> None:
    folder, other = tmp_path / "watched", tmp_path / "other"
    other.mkdir()
    (other / "there.txt").write_text("x")
    folder.symlink_to(other, target_is_directory=True)  # where a folder stood when the watch began

    assert _walk([str(folder)]) == {}


# ---------------------------------------------------------------------------
# vanishing files are ignored
# ---------------------------------------------------------------------------


def test_a_file_that_vanishes_mid_walk_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "gone.txt").write_text("x")
    watcher = PollWatcher([str(tmp_path)])
    stop = threading.Event()
    # Remove it between two walks: the diff sees a plain delete and never crashes on the vanished file.
    (tmp_path / "gone.txt").unlink()
    seen = _wait_for(watcher, {(Change.deleted, str(tmp_path / "gone.txt"))}, stop)
    assert (Change.deleted, str(tmp_path / "gone.txt")) in seen


def test_walk_skips_a_vanished_directory(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "f.txt").write_text("x")
    watcher = PollWatcher([str(tmp_path)])
    stop = threading.Event()
    (tmp_path / "real.txt").write_text("real")
    seen = _wait_for(watcher, {(Change.added, str(tmp_path / "real.txt"))}, stop)
    assert (Change.added, str(tmp_path / "real.txt")) in seen
    # The directory is removed while the walk is running: the next walk skips it, the watch lives.
    import shutil
    shutil.rmtree(victim)
    seen = _wait_for(watcher, {(Change.deleted, str(victim / "f.txt"))}, stop)
    assert (Change.deleted, str(victim / "f.txt")) in seen
    (tmp_path / "after.txt").write_text("still here")
    seen = _wait_for(watcher, {(Change.added, str(tmp_path / "after.txt"))}, stop)
    assert (Change.added, str(tmp_path / "after.txt")) in seen


# ---------------------------------------------------------------------------
# time in nanoseconds plus size is compared
# ---------------------------------------------------------------------------


def test_same_size_same_time_is_not_a_change(tmp_path: Path) -> None:
    f = tmp_path / "f.txt"
    f.write_text("aaaa")
    watcher = PollWatcher([str(tmp_path)])
    stop = threading.Event()
    st = f.stat()
    # Same size, same mtime: rewriting the bytes is NOT a change (time and size both held).
    f.write_text("bbbb")
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
    seen = _drain(watcher, stop, timeout=1.0)
    assert seen == set(), f"a same-size same-time rewrite must not be reported: {seen}"


def test_a_size_change_alone_is_a_change(tmp_path: Path) -> None:
    f = tmp_path / "f.txt"
    f.write_text("aaaa")
    watcher = PollWatcher([str(tmp_path)])
    stop = threading.Event()
    st = f.stat()
    f.write_text("bb")  # different size
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))  # same time
    seen = _wait_for(watcher, {(Change.modified, str(f))}, stop)
    assert (Change.modified, str(f)) in seen


def test_a_time_change_alone_is_a_change(tmp_path: Path) -> None:
    f = tmp_path / "f.txt"
    f.write_text("aaaa")
    watcher = PollWatcher([str(tmp_path)])
    stop = threading.Event()
    st = f.stat()
    f.write_text("bbbb")  # same size
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))  # one millisecond later, same size
    seen = _wait_for(watcher, {(Change.modified, str(f))}, stop)
    assert (Change.modified, str(f)) in seen


# ---------------------------------------------------------------------------
# a folder deleted and made again is seen
# ---------------------------------------------------------------------------


def test_a_folder_deleted_and_made_again_is_seen(tmp_path: Path) -> None:
    import shutil
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "f.txt").write_text("x")
    watcher = PollWatcher([str(tmp_path)])
    stop = threading.Event()
    shutil.rmtree(folder)
    seen = _wait_for(watcher, {(Change.deleted, str(folder / "f.txt"))}, stop)
    assert (Change.deleted, str(folder / "f.txt")) in seen
    folder.mkdir()
    (folder / "g.txt").write_text("y")
    seen = _wait_for(watcher, {(Change.added, str(folder / "g.txt"))}, stop)
    assert (Change.added, str(folder / "g.txt")) in seen


# ---------------------------------------------------------------------------
# the pause is 0.3 s or five times the last walk, whichever is longer
# ---------------------------------------------------------------------------


def test_pause_is_the_longer_of_min_and_factor_times_walk() -> None:
    assert _pause_after(0.0) == MIN_PAUSE_S
    assert _pause_after(0.01) == MIN_PAUSE_S
    assert _pause_after(0.1) == pytest.approx(PAUSE_FACTOR * 0.1)
    assert _pause_after(1.0) == pytest.approx(PAUSE_FACTOR * 1.0)
    assert PAUSE_FACTOR == 5.0
    assert MIN_PAUSE_S == 0.3


def test_the_pause_between_walks_is_at_least_the_minimum(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    watcher = PollWatcher([str(tmp_path)])
    walks = _record_walks(monkeypatch)
    assert watcher.watch(0, 50, 1_000, threading.Event()) == "timeout"
    gaps = [later - end for (_, end), (later, _) in zip(walks, walks[1:])]
    assert gaps and min(gaps) >= MIN_PAUSE_S * 0.9, f"the pause was shorter than the minimum: {gaps}"


def test_a_file_that_keeps_growing_does_not_keep_the_walks_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = tmp_path / "log"
    log.write_text("")
    watcher = PollWatcher([str(tmp_path)])
    walks = _record_walks(monkeypatch)
    done = threading.Event()

    def grow() -> None:
        while not done.is_set():
            with log.open("a") as out:  # closed each time: Windows lists a file's new size only then
                out.write("line\n")
            time.sleep(0.01)

    writer = threading.Thread(target=grow, daemon=True)
    writer.start()
    batches: list[set[tuple[Change, str]]] = []
    started = time.monotonic()
    try:
        while time.monotonic() - started < 2.0:
            raw = watcher.watch(0, 50, 500, threading.Event())
            if isinstance(raw, set):
                batches.append(raw)
                if len(batches) == 1:
                    (tmp_path / "late.txt").write_text("x")  # made during a pause: the next walk must report it
    finally:
        done.set()
        writer.join(timeout=5)
    took = time.monotonic() - started

    assert len(walks) <= 4 * took + 1, f"{len(walks)} walks in {took:.1f} s"
    assert any((Change.modified, str(log)) in batch for batch in batches)
    assert any((Change.added, str(tmp_path / "late.txt")) in batch for batch in batches)


@pytest.mark.parametrize("ending", ["stop", "timeout"])
def test_the_pause_after_a_change_ends_at_the_stop_and_at_the_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str,
) -> None:
    watcher = PollWatcher([str(tmp_path)])
    monkeypatch.setattr(poll, "MIN_PAUSE_S", 4.0)  # the pause that follows the next walk, the one with a change
    (tmp_path / "new.txt").write_text("x")
    stop = threading.Event()
    assert isinstance(watcher.watch(0, 50, 10_000, stop), set)

    if ending == "stop":
        threading.Timer(0.2, stop.set).start()
    started = time.monotonic()
    raw = watcher.watch(0, 50, 30_000 if ending == "stop" else 500, stop)
    took = time.monotonic() - started

    assert raw == ending
    assert took < 2.0, f"the {ending} took {took:.1f} s, with a 4 s pause pending"


# ---------------------------------------------------------------------------
# the watched folder itself
# ---------------------------------------------------------------------------


def test_deleting_an_empty_watched_folder_is_reported(tmp_path: Path) -> None:
    folder = tmp_path / "empty"
    folder.mkdir()
    watcher = PollWatcher([str(folder)])
    stop = threading.Event()

    folder.rmdir()
    assert _wait_for(watcher, {(Change.deleted, str(folder))}, stop, timeout=3.0) == {(Change.deleted, str(folder))}
    folder.mkdir()
    assert (Change.added, str(folder)) in _wait_for(watcher, {(Change.added, str(folder))}, stop, timeout=3.0)


# ---------------------------------------------------------------------------
# a stop that is asked for lands within a second
# ---------------------------------------------------------------------------


def test_a_stop_lands_within_a_second(tmp_path: Path) -> None:
    watcher = PollWatcher([str(tmp_path)])
    stop = threading.Event()

    def ask_stop() -> None:
        time.sleep(0.2)
        stop.set()

    threading.Thread(target=ask_stop, daemon=True).start()
    t0 = time.monotonic()
    raw = watcher.watch(0, 50, 30_000, stop)
    elapsed = time.monotonic() - t0
    assert raw == "stop"
    assert elapsed < 1.0, f"the stop took {elapsed}s, more than a second"


# ---------------------------------------------------------------------------
# the watch() loop shape: batches arrive until the stop is set
# ---------------------------------------------------------------------------


def test_watch_yields_batches_until_stop(tmp_path: Path) -> None:
    stop = threading.Event()
    watcher = PollWatcher([str(tmp_path)])

    def feed() -> None:
        time.sleep(0.1)
        (tmp_path / "x.txt").write_text("x")
        time.sleep(0.4)
        stop.set()

    threading.Thread(target=feed, daemon=True).start()
    seen: set[tuple[Change, str]] = set()
    deadline = time.monotonic() + 5
    while not stop.is_set() and time.monotonic() < deadline:
        batch = watcher.watch(debounce_ms=0, step_ms=50, timeout_ms=1_000, stop_event=stop)
        if isinstance(batch, set):
            seen |= batch
    assert (Change.added, str(tmp_path / "x.txt")) in seen


# ---------------------------------------------------------------------------
# the 20,000-file tree, made once: one walk uses less than a fifth of one core
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def big_tree(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("big")
    # 20,000 files in 200 folders of 100: made once for the whole module.
    for d in range(200):
        folder = root / f"d{d:03d}"
        folder.mkdir()
        for i in range(100):
            (folder / f"f{i:03d}.txt").write_bytes(b"x" * 16)
    return root


def test_twenty_thousand_files_use_less_than_a_fifth_of_one_core(
    big_tree: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The processor share of a 20,000-file watch, measured as the duty cycle: time walking over total time.

    The pause after a walk is max(0.3 s, 5 x that walk), so the share is at most 1/6 when the 5x term dominates, and
    walk / (walk + 0.3 s) under the floor, below a fifth for any walk under 75 ms. The walks that are timed are the
    ones inside the cycles they are compared with, so a busy machine slows both together.
    """
    watcher = PollWatcher([str(big_tree)])  # the baseline walk in the constructor warms the cache
    stop = threading.Event()
    snapshot = _walk(watcher.dirs)
    assert len(snapshot) == 20_000 + 200, f"expected 20,200 entries, got {len(snapshot)}"

    walks = _record_walks(monkeypatch)
    cycles = 5
    while len(walks) <= cycles:
        watcher.watch(0, 50, 500, stop)

    walking = sum(end - start for start, end in walks[:cycles])
    total = walks[cycles][0] - walks[0][0]  # each cycle: one walk and the pause after it
    share = walking / total
    assert share < 0.2, f"a 20,000-file watch used {share:.0%} of a core ({walking:.2f}s walking in {total:.2f}s)"
