"""doctor: structured, read-only checks with honest statuses."""

from __future__ import annotations

import json
import platform
import sqlite3
import time
from pathlib import Path

from conftest import create_install

from cond.doctor import FAIL, NA, PASS, UNKNOWN, WARN, Report, _check_image, run
from cond.paths import Paths


def world(paths: Paths) -> Path:
    paths.saved_dir.mkdir(parents=True, exist_ok=True)
    database = paths.saved_dir / "game.db"
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE world (id INTEGER PRIMARY KEY, value TEXT)")
    connection.execute("INSERT INTO world (value) VALUES ('data')")
    connection.commit()
    connection.close()
    return database


def by_id(report):
    return {check.id: check for check in report.checks}


def test_image_provenance_reports_the_build_base(tmp_path: Path) -> None:
    report = Report()

    _check_image(report, tmp_path / "absent.json")
    assert report.checks[-1].status == NA

    image = tmp_path / "conand-image.json"
    image.write_text(
        json.dumps(
            {
                "base_name": "ubuntu:26.04",
                "base_digest": "sha256:" + "a" * 64,
                "version": "1.3.0",
                "revision": "abc123def4567890",
            }
        ),
        encoding="utf-8",
    )
    _check_image(report, image)
    check = report.checks[-1]
    assert check.status == PASS
    assert "ubuntu:26.04" in check.detail
    assert "1.3.0" in check.detail
    assert "abc123def456" in check.detail

    image.write_text("{not json", encoding="utf-8")
    _check_image(report, image)
    assert report.checks[-1].status == UNKNOWN


def test_architecture_is_enforced(paths, make_settings, log, monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    report = run(make_settings(), paths, log)
    assert by_id(report)["architecture"].status == PASS
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    report = run(make_settings(), paths, log)
    assert by_id(report)["architecture"].status == FAIL
    assert report.exit_code == 1


def test_missing_paths_fail(paths, make_settings, log, monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    paths.backups.rmdir()
    report = run(make_settings(), paths, log)
    assert by_id(report)["paths"].status == FAIL


def test_verified_install_passes_and_marker_mismatch_fails(paths, make_settings, log, monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    create_install(paths, "100")
    assert by_id(run(make_settings(), paths, log))["install"].status == PASS
    paths.marker.write_text("99\n", encoding="utf-8")
    assert by_id(run(make_settings(), paths, log))["install"].status == FAIL


def test_mods_check_names_missing_paks(paths, make_settings, log, monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    paths.mods_dir.mkdir(parents=True)
    pak = paths.root / ".conand" / "mods" / "gens" / "abc" / "111" / "mod.pak"
    pak.parent.mkdir(parents=True)
    pak.write_bytes(b"pak")
    paths.modlist.write_text(f"Z:{pak}\nZ:{paths.root}/.conand/mods/gens/abc/222/missing.pak\n", encoding="utf-8")
    check = by_id(run(make_settings(), paths, log))["mods"]
    assert check.status == FAIL and "missing" in check.detail


def test_backup_verification_uses_the_real_archive(paths, make_settings, log, monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    world(paths)
    settings = make_settings(backup_enabled=True)
    from cond.backup import BackupManager

    manager = BackupManager(settings, paths, log)
    manager.create(reason="manual")
    assert by_id(run(settings, paths, log))["backups"].status == PASS
    archive = manager.archives()[0]
    archive.write_bytes(archive.read_bytes() + b"x")
    assert by_id(run(settings, paths, log))["backups"].status == FAIL


def test_remote_disabled_is_not_a_problem(paths, make_settings, log, monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    report = run(make_settings(), paths, log)
    assert by_id(report)["remote"].status == NA
    assert by_id(report)["encryption"].status == NA
    assert by_id(report)["metrics"].status == NA


def test_offline_doctor_does_not_touch_the_network(paths, make_settings, log, monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    import cond.doctor as doctor

    def forbidden(*args, **kwargs):
        raise AssertionError("network probe attempted offline")

    monkeypatch.setattr(doctor, "a2s_query", forbidden)
    report = run(make_settings(), paths, log, online=False)
    assert by_id(report)["a2s"].status in {"unknown", "warn", "pass"}


def test_a2s_sample_is_freshness_aware(paths, make_settings, log, monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    payload = {
        "state": "ready",
        "health_ok": True,
        "health_checked_at": time.time(),
        "players": 1,
        "max_players": 20,
        "updated_at": time.time(),
        "query_port": 27015,
    }
    paths.state_file.write_text(json.dumps(payload), encoding="utf-8")
    assert by_id(run(make_settings(), paths, log))["a2s"].status == PASS
    payload["health_checked_at"] = time.time() - 600
    paths.state_file.write_text(json.dumps(payload), encoding="utf-8")
    assert by_id(run(make_settings(), paths, log))["a2s"].status == WARN


def test_crash_brake_is_reported_and_reset(paths, make_settings, log, monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    from cond import daemon as daemon_module
    from cond.crashbrake import CrashBrake

    brake = CrashBrake(
        paths.crash_state,
        log,
        window=daemon_module.CRASH_WINDOW,
        max_crashes=daemon_module.MAX_CRASHES,
    )
    for _ in range(daemon_module.MAX_CRASHES):
        brake.record()
    assert by_id(run(make_settings(), paths, log))["crash-brake"].status == FAIL
    brake.reset()
    assert by_id(run(make_settings(), paths, log))["crash-brake"].status == PASS


def test_doctor_writes_nothing(paths, make_settings, log, monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    world(paths)
    create_install(paths, "100")
    paths.state_file.write_text(json.dumps({"state": "ready", "updated_at": time.time()}), encoding="utf-8")

    def snapshot() -> dict[str, tuple[int, int]]:
        return {
            str(path.relative_to(paths.root.parent)): (path.stat().st_size, path.stat().st_mtime_ns)
            for path in sorted(paths.root.parent.rglob("*"))
            if path.is_file()
        }

    before = snapshot()
    run(make_settings(), paths, log)
    assert snapshot() == before


def test_report_is_json_serialisable(paths, make_settings, log, monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    payload = run(make_settings(), paths, log).as_dict()
    json.dumps(payload)
    assert payload["schema"] == 1
    assert set(payload["summary"]) == {"pass", "warn", "fail", "unknown", "n/a"}
