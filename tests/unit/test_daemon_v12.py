"""Daemon integration for the v1.2 subsystems: brake, uploads, metrics, drain."""

from __future__ import annotations

import json
import time

from conftest import create_install, install_fake_game
from test_daemon import Querier, build_daemon, start, stop, wait_for

from cond import daemon as daemon_module
from cond.daemon import Daemon, State, read_state
from cond.envcfg import MetricsSettings
from cond.paths import Paths


class FakeUploader:
    def __init__(self) -> None:
        self.started = False
        self.stopped: list[float] = []
        self.enqueued: list = []

    def start(self) -> None:
        self.started = True

    def stop(self, drain: float = 20.0) -> None:
        self.stopped.append(drain)

    def enqueue(self, info):
        self.enqueued.append(info)
        return object()

    def status(self) -> dict:
        return {"depth": len(self.enqueued), "enabled": True}


def test_crash_brake_survives_an_external_restart(paths: Paths, make_settings, log, fake_steam, monkeypatch):
    create_install(paths, "100")
    install_fake_game(paths.root.parent, monkeypatch, paths.saved_dir / "game.db", mode="crash")
    monkeypatch.setattr(daemon_module, "BACKOFF_BASE", 0.01)
    monkeypatch.setattr(daemon_module, "BACKOFF_MAX", 0.02)
    settings = make_settings(crash_brake_max_crashes=2)

    first = build_daemon(paths, settings, log, fake_steam)
    thread = start(first)
    wait_for(paths, lambda value: value.state == State.DEGRADED.value and "crash loop" in value.message)
    stop(first, thread)
    assert paths.crash_state.is_file()

    # An external restarter starts a new process. It must not launch the game,
    # and it must stay reachable so an operator can clear the brake without
    # recreating the container again.
    second = Daemon(settings, paths, log, steam=fake_steam, querier=Querier())
    restart_thread = start(second)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and second.state.state != State.DEGRADED.value:
        time.sleep(0.02)
    assert second.state.state == State.DEGRADED.value
    assert second.child is None
    state = read_state(paths)
    assert state is not None and state.brake is not None and state.brake["locked"] is True
    assert "crash-loop brake is engaged" in log.stream.getvalue()
    # The persisted lock is still there: the restart did not reset it.
    assert json.loads(paths.crash_state.read_text(encoding="utf-8"))["locked"] is True
    stop(second, restart_thread)

    # An operator resets it explicitly; the next start is allowed again.
    second.brake.reset("test")
    third = build_daemon(paths, settings, log, fake_steam)
    thread = start(third)
    wait_for(paths, lambda value: value.crashes >= 1, timeout=15)
    stop(third, thread)


def test_daemon_queues_the_shutdown_backup_for_remote(paths: Paths, make_settings, log, fake_steam, monkeypatch):
    create_install(paths, "100")
    install_fake_game(paths.root.parent, monkeypatch, paths.saved_dir / "game.db")
    paths.saved_dir.mkdir(parents=True, exist_ok=True)
    paths.saved_dir.joinpath("game.db").write_bytes(b"world")

    uploader = FakeUploader()
    settings = make_settings(backup_enabled=True)
    daemon = Daemon(settings, paths, log, steam=fake_steam, querier=Querier(), remote_uploader=uploader)
    daemon.tick_seconds = 0.02
    thread = start(daemon)
    wait_for(paths, lambda value: value.state == State.READY.value)
    stop(daemon, thread, paths=paths)

    assert uploader.started is True
    assert uploader.stopped == [daemon_module.REMOTE_DRAIN_SECONDS]
    assert uploader.enqueued, "the shutdown backup was not queued"
    reasons = [info.reason for info in uploader.enqueued]
    assert "shutdown" in reasons
    info = next(item for item in uploader.enqueued if item.reason == "shutdown")
    assert info.backup_id
    final = read_state(paths)
    assert final is not None and final.last_backup_ok is True
    assert final.remote is not None and final.remote["depth"] == len(uploader.enqueued)


def test_disabled_features_allocate_nothing(paths: Paths, make_settings, log, fake_steam):
    daemon = build_daemon(paths, make_settings(), log, fake_steam)
    assert daemon.remote_uploader is None
    assert daemon.remote_queue is None
    assert daemon.metrics_service is None
    assert daemon.backups.protect_provider is None


def test_metrics_service_is_built_only_when_enabled(paths: Paths, make_settings, log, fake_steam):
    daemon = build_daemon(
        paths,
        make_settings(metrics=MetricsSettings(enabled=True, bind="127.0.0.1", port=0)),
        log,
        fake_steam,
    )
    assert daemon.metrics_service is not None
    daemon.metrics_service.start()
    try:
        snapshot = daemon.metrics_service.sample()
        assert snapshot.sampled_at > 0
    finally:
        daemon.metrics_service.stop()


def test_remote_protection_is_wired_to_retention(paths: Paths, make_settings, log, fake_steam, monkeypatch):
    from cond.envcfg import RemoteSettings
    from cond.remotequeue import RemoteUploader as RealUploader

    settings = make_settings(
        remote=RemoteSettings(
            enabled=True,
            endpoint="https://s3.example.test",
            bucket="backups",
            prefix="servers/alpha",
        )
    )
    daemon = Daemon(settings, paths, log, steam=fake_steam, querier=Querier())
    assert isinstance(daemon.remote_uploader, RealUploader)
    assert daemon.backups.protect_provider is not None
