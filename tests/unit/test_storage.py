"""Storage reporting and the conservative cleanup rules."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from cond.errors import StorageError
from cond.fsutil import file_lock
from cond.storage import STAGING_GRACE_SECONDS, WORK_GRACE_SECONDS, cleanup, status


def age(path: Path, seconds: float) -> None:
    stamp = time.time() - seconds
    import os

    os.utime(path, (stamp, stamp))


def write(path: Path, size: int = 10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


@pytest.fixture
def tree(paths, make_settings, log):
    settings = make_settings(backup_enabled=True, backup_retention=7)
    archive = write(paths.backups / "conanexiles-20260101T120000Z-scheduled.tar.gz", 100)
    write(paths.backups / "conanexiles-20260101T120000Z-scheduled.tar.gz.sha256", 80)

    old_staging = paths.staging_dir / "check-old"
    write(old_staging / "item.pak", 40)
    age(old_staging, STAGING_GRACE_SECONDS + 60)
    recent_staging = paths.staging_dir / "check-new"
    write(recent_staging / "item.pak", 40)

    # Four generations: newest two are kept; g1 is old but referenced.
    for name, seconds in (("g1", 8000), ("g2", 7000), ("g3", 1000), ("g4", 500)):
        generation = paths.gens_dir / name / "111"
        write(generation / "mod.pak", 30)
        age(paths.gens_dir / name, seconds)
    paths.mods_dir.mkdir(parents=True, exist_ok=True)
    paths.modlist.write_text(f"Z:{paths.gens_dir / 'g1' / '111' / 'mod.pak'}\n", encoding="utf-8")

    old_work = paths.backups / ".work-dead"
    write(old_work / "payload", 50)
    age(old_work, WORK_GRACE_SECONDS + 60)
    recent_tmp = paths.backups / ".tmp-live"
    write(recent_tmp, 20)

    return settings, archive


def test_status_measures_without_deleting(paths, tree, log):
    settings, archive = tree
    payload = status(settings, paths, log)
    assert payload["backups"]["archives"] == 1
    assert payload["backups"]["bytes"] == 100
    assert payload["staging"]["entries"] == 2
    assert payload["generations"]["count"] == 4
    assert payload["generations"]["active"] == ["g1"]
    assert payload["orphans"]["count"] == 1
    assert archive.exists()


def test_cleanup_is_a_dry_run_by_default(paths, tree, log):
    settings, archive = tree
    payload = cleanup(settings, paths, log)
    assert payload["dry_run"] is True
    assert payload["removed"] == []
    kinds = {entry["kind"] for entry in payload["candidates"]}
    assert kinds == {"mod-staging", "mod-generation", "backup-work"}
    names = {Path(entry["path"]).name for entry in payload["candidates"]}
    assert names == {"check-old", "g2", ".work-dead"}
    assert archive.exists()


def test_cleanup_never_touches_worlds_archives_or_active_generations(paths, tree, log):
    settings, archive = tree
    payload = cleanup(settings, paths, log, apply=True)
    removed = {Path(entry["path"]).name for entry in payload["removed"]}
    assert removed == {"check-old", "g2", ".work-dead"}
    assert archive.exists()
    assert (paths.gens_dir / "g1").is_dir()  # referenced by modlist
    assert (paths.gens_dir / "g3").is_dir()  # inside the keep window
    assert (paths.gens_dir / "g4").is_dir()
    assert (paths.staging_dir / "check-new").is_dir()


def test_cleanup_refuses_while_the_server_owns_the_volume(paths, tree, log):
    settings, _archive = tree
    started, release = threading.Event(), threading.Event()

    def hold() -> None:
        with file_lock(paths.locks_dir / "lifecycle.lock", timeout=5):
            started.set()
            release.wait(5)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert started.wait(5)
    try:
        with pytest.raises(StorageError, match="running"):
            cleanup(settings, paths, log, apply=True)
    finally:
        release.set()
        thread.join(5)


def test_cleanup_refuses_during_a_backup(paths, tree, log):
    settings, _archive = tree
    with file_lock(paths.locks_dir / "backup.lock", timeout=5), pytest.raises(
        StorageError, match="backup or restore"
    ):
        cleanup(settings, paths, log, apply=True)


def test_status_on_an_empty_tree_is_zero_not_an_error(paths, make_settings, log):
    payload = status(make_settings(), paths, log)
    assert payload["backups"]["archives"] == 0
    assert payload["staging"]["entries"] == 0
    assert payload["generations"]["count"] == 0
