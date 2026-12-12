"""Daemon integration of the background worker: scheduling and result handling."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

from cond.daemon import BACKUP, MODS_CHECK, REASON_GAME_UPDATE, REASON_MODS, STEAM_CHECK, Daemon, ModCheckResult, State
from cond.envcfg import ModSelection
from cond.jobs import JobResult
from cond.mods import PreparedMods


def _daemon(make_settings, paths, fake_steam, log, **overrides) -> Daemon:
    settings = make_settings(**overrides)
    return Daemon(settings, paths, log, steam=fake_steam, run_forever=False)


def test_scheduled_backup_does_not_block_the_caller(make_settings, paths, fake_steam, log, monkeypatch) -> None:
    daemon = _daemon(make_settings, paths, fake_steam, log, backup_enabled=True)
    daemon.state.state = State.READY.value
    started = threading.Event()
    release = threading.Event()

    def slow(reason: str):
        started.set()
        release.wait(2.0)
        return None

    monkeypatch.setattr(daemon, "_create_backup", slow)
    daemon.worker.start()
    try:
        began = time.monotonic()
        assert daemon._maybe_start_backup(daemon.timing.now_delay(), force=True) is True
        assert time.monotonic() - began < 0.2, "scheduling a backup must not compress inline"
        assert started.wait(1.0)
        assert daemon.worker.busy is True
        assert daemon._maybe_start_backup(daemon.timing.now_delay(), force=True) is False
    finally:
        release.set()
        daemon.worker.wait_idle(2.0)
        daemon.worker.stop(2.0)


def test_backup_result_is_notified(make_settings, paths, fake_steam, log, monkeypatch) -> None:
    daemon = _daemon(make_settings, paths, fake_steam, log)
    events: list[tuple] = []
    monkeypatch.setattr(daemon, "_notify", lambda *args, **kwargs: events.append((args, kwargs)))

    info = SimpleNamespace(path=Path("conanexiles-x-scheduled.tar.gz"), size=10, files=2, sha256="a" * 64)
    daemon._apply_backup(JobResult(BACKUP, True, value=info))
    assert events and events[0][0][0] == "backup-created"

    daemon._apply_backup(JobResult(BACKUP, False, error="disk full"))
    assert events[-1][0][0] == "backup-failed"


def test_steam_check_requests_maintenance_only_for_a_newer_build(make_settings, paths, fake_steam, log, monkeypatch) -> None:
    daemon = _daemon(make_settings, paths, fake_steam, log)
    plans: list[tuple] = []
    monkeypatch.setattr(daemon, "_request_maintenance", lambda reasons, **kwargs: plans.append((reasons, kwargs)))
    monkeypatch.setattr(daemon.steam, "installed_build", lambda: "100")

    daemon._apply_steam_check(JobResult(STEAM_CHECK, True, value=SimpleNamespace(available_build="100")))
    assert plans == []

    daemon._apply_steam_check(JobResult(STEAM_CHECK, True, value=SimpleNamespace(available_build="101")))
    assert plans and plans[0][0] == [REASON_GAME_UPDATE]


def test_steam_check_failure_does_not_raise(make_settings, paths, fake_steam, log, monkeypatch) -> None:
    daemon = _daemon(make_settings, paths, fake_steam, log)
    resumed: list[str] = []
    monkeypatch.setattr(daemon, "_resume_if_stopped", lambda why: resumed.append(why))
    daemon._apply_steam_check(JobResult(STEAM_CHECK, False, error="steam unreachable"))
    assert resumed


def test_changed_manual_mods_stage_a_prepared_candidate(make_settings, paths, fake_steam, log, monkeypatch, tmp_path) -> None:
    daemon = _daemon(make_settings, paths, fake_steam, log)
    staging = tmp_path / "prepared"
    staging.mkdir()
    prepared = PreparedMods(
        staging=staging,
        ids=(111,),
        fingerprint="abc",
        items=(),
        skipped=(),
        build="100",
        created_at=time.time(),
    )
    plans: list[tuple] = []
    monkeypatch.setattr(daemon, "_request_maintenance", lambda reasons, **kwargs: plans.append((reasons, kwargs)))

    daemon._apply_mod_check(JobResult(MODS_CHECK, True, value=ModCheckResult("manual", True, prepared=prepared)))

    assert daemon.prepared_mods is prepared
    assert plans and plans[0][0] == [REASON_MODS]


def test_unchanged_mods_do_nothing(make_settings, paths, fake_steam, log, monkeypatch) -> None:
    daemon = _daemon(make_settings, paths, fake_steam, log)
    plans: list[tuple] = []
    monkeypatch.setattr(daemon, "_request_maintenance", lambda reasons, **kwargs: plans.append((reasons, kwargs)))
    daemon._apply_mod_check(JobResult(MODS_CHECK, True, value=ModCheckResult("manual", False)))
    assert plans == []
    assert daemon.prepared_mods is None


def test_prepared_candidate_is_activated_without_downloading(make_settings, paths, fake_steam, log, monkeypatch, tmp_path) -> None:
    settings = make_settings(mods=ModSelection(managed=True, ids=(111,)))
    daemon = Daemon(settings, paths, log, steam=fake_steam, run_forever=False)
    staging = tmp_path / "prepared"
    staging.mkdir()
    prepared = PreparedMods(
        staging=staging,
        ids=(111,),
        fingerprint="abc",
        items=(),
        skipped=(),
        build="100",
        created_at=time.time(),
    )
    daemon.prepared_mods = prepared
    calls: list[str] = []
    monkeypatch.setattr(daemon.mod_manager, "sync_prepared", lambda selection, candidate: calls.append("prepared") or SimpleNamespace(generation="gen"))
    monkeypatch.setattr(daemon.mod_manager, "sync_with_plan", lambda selection: (_ for _ in ()).throw(AssertionError("must not download")))
    monkeypatch.setattr(daemon, "_mods_applied", lambda result: calls.append("applied"))

    assert daemon._prepare_mods() == "gen"
    assert calls == ["prepared", "applied"]
    assert not staging.exists(), "the staging copy is removed after activation"


def test_prepared_candidate_is_rejected_when_the_build_changed(make_settings, paths, fake_steam, log, tmp_path) -> None:
    daemon = _daemon(make_settings, paths, fake_steam, log)
    staging = tmp_path / "prepared"
    staging.mkdir()
    prepared = PreparedMods(staging=staging, ids=(111,), fingerprint="abc", items=(), skipped=(), build="100", created_at=time.time())
    selection = ModSelection(managed=True, ids=(111,))

    assert daemon._prepared_rejection(prepared, selection, "100") is None
    assert daemon._prepared_rejection(prepared, selection, "101") == "the selection or game build changed"
    assert daemon._prepared_rejection(prepared, ModSelection(managed=True, ids=(222,)), "100") is not None

    stale = PreparedMods(staging=staging, ids=(111,), fingerprint="abc", items=(), skipped=(), build="100", created_at=1.0)
    assert "old" in (daemon._prepared_rejection(stale, selection, "100") or "")


def test_mod_check_can_run_on_the_update_cadence(make_settings, paths, fake_steam, log) -> None:
    settings = make_settings(
        mods=ModSelection(managed=True, ids=(111,)),
        mods_update_check=True,
        mods_check_interval=0,
        update_interval=1800,
    )
    daemon = Daemon(settings, paths, log, steam=fake_steam, run_forever=False)
    daemon.worker.start()
    try:
        assert daemon._maybe_start_mod_check(daemon.timing.now_delay()) is True
        assert daemon.next_mod_check > 0
        # A collection without an explicit interval keeps the old behaviour.
        collection_daemon = Daemon(
            make_settings(
                mods=ModSelection(managed=True, ids=(111,), source="collection", collection_id=1),
                mods_update_check=True,
                mods_check_interval=0,
            ),
            paths,
            log,
            steam=fake_steam,
            run_forever=False,
        )
        assert collection_daemon._maybe_start_mod_check(0.0) is False
    finally:
        daemon.worker.wait_idle(2.0)
        daemon.worker.stop(2.0)


def test_maintenance_waits_for_a_running_backup(make_settings, paths, fake_steam, log) -> None:
    daemon = _daemon(make_settings, paths, fake_steam, log)
    daemon.worker._current = BACKUP  # simulate an in-flight scheduled backup
    called: list[float] = []
    daemon.plan = SimpleNamespace(mark_executing=lambda now: called.append(now))

    daemon._execute_plan(1000.0, "test")

    assert called == [], "maintenance must not start while the backup writer is active"
    assert daemon._backup_deferred_since == 1000.0


def _prepared(staging: Path) -> PreparedMods:
    staging.mkdir(parents=True, exist_ok=True)
    return PreparedMods(
        staging=staging,
        ids=(111,),
        fingerprint="abc",
        items=(),
        skipped=(),
        build="100",
        created_at=time.time(),
    )


def test_dropped_results_release_their_staging(make_settings, paths, fake_steam, log, tmp_path) -> None:
    daemon = _daemon(make_settings, paths, fake_steam, log)
    staging = tmp_path / "prepared-drop"
    result = JobResult(MODS_CHECK, True, value=ModCheckResult("manual", True, prepared=_prepared(staging)))

    on_drop = daemon.worker._on_drop
    assert on_drop is not None, "the daemon must hook result eviction"
    on_drop(result)
    assert not staging.exists(), "an evicted candidate must not leak its staging copy"


def test_results_pending_at_shutdown_release_their_staging(make_settings, paths, fake_steam, log, tmp_path) -> None:
    daemon = _daemon(make_settings, paths, fake_steam, log)
    staging = tmp_path / "prepared-pending"
    prepared = _prepared(staging)
    daemon.worker.start()
    try:
        assert daemon.worker.submit(MODS_CHECK, lambda: ModCheckResult("manual", True, prepared=prepared)) is True
        assert daemon.worker.wait_idle(2.0) is True
    finally:
        daemon._cleanup()
    assert not staging.exists(), "a result nobody applied must still release its staging copy"
    assert daemon.worker.poll() == [], "the pending result is drained exactly once"


def test_a_busy_worker_delays_but_never_drops_a_scheduled_backup(
    make_settings, paths, fake_steam, log, monkeypatch
) -> None:
    daemon = _daemon(make_settings, paths, fake_steam, log, backup_enabled=True)
    daemon.state.state = State.READY.value
    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(daemon, "_create_backup", lambda reason: None)
    daemon.worker.start()
    try:
        assert daemon.worker.submit(STEAM_CHECK, lambda: (started.set(), release.wait(2.0), "meta")[2]) is True
        assert started.wait(1.0)
        assert daemon._maybe_start_backup(daemon.timing.now_delay()) is False
        assert daemon.next_backup == 0.0, "a refused submit must not push the due time forward"
        release.set()
        assert daemon.worker.wait_idle(2.0) is True
        assert daemon._maybe_start_backup(daemon.timing.now_delay()) is True, "the next tick retries the backup"
    finally:
        release.set()
        daemon.worker.wait_idle(2.0)
        daemon.worker.stop(2.0)
