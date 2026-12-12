"""Metrics: bounded sampling, honest unknowns, cgroup v1/v2, warnings."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from cond.envcfg import MetricsSettings, ResourceSettings
from cond.metrics import (
    MetricsServer,
    MetricsService,
    ResourceMonitor,
    Snapshot,
    collect,
    read_cgroup,
    read_pressure,
    read_process,
    render,
)
from cond.paths import Paths


def state_file(paths: Paths, **values) -> None:
    base = {
        "state": "ready",
        "health_ok": True,
        "health_checked_at": time.time(),
        "players": 3,
        "max_players": 20,
        "updated_at": time.time(),
        "started_at": time.time() - 100,
    }
    base.update(values)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    paths.state_file.write_text(json.dumps(base), encoding="utf-8")


def parse(text: str) -> dict[str, list[tuple[dict[str, str], float]]]:
    """A deliberately simple exposition parser good enough for assertions."""
    import re

    result: dict[str, list[tuple[dict[str, str], float]]] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})? (\S+)$", line)
        if not match:
            raise AssertionError(f"unparseable exposition line: {line!r}")
        name, labels_raw, value = match.groups()
        labels: dict[str, str] = {}
        if labels_raw:
            for item in re.findall(r'(\w+)="([^"]*)"', labels_raw):
                labels[item[0]] = item[1]
        result.setdefault(name, []).append((labels, float(value)))
    return result


def test_snapshot_reports_known_values_and_omits_unknown(paths):
    state_file(paths)
    snapshot = collect(paths)
    metrics = parse(render(snapshot).decode())
    active = [labels["state"] for labels, value in metrics["conand_state"] if value == 1.0]
    assert active == ["ready"]
    assert metrics["conand_players"][0][1] == 3.0
    assert metrics["conand_players_max"][0][1] == 20.0
    assert metrics["conand_ready"][0][1] == 1.0
    assert "conand_ups" not in metrics


def test_unknown_player_count_is_omitted_not_zero(paths):
    state_file(paths, players=None, max_players=None, health_checked_at=None, health_ok=False)
    metrics = parse(render(collect(paths)).decode())
    assert "conand_players" not in metrics
    assert "conand_players_max" not in metrics
    assert "conand_a2s_up" not in metrics
    assert metrics["conand_ready"][0][1] == 0.0


def test_stale_state_is_not_reported_as_up(paths):
    state_file(paths, updated_at=time.time() - 600, health_checked_at=time.time() - 600)
    snapshot = collect(paths)
    metrics = parse(render(snapshot).decode())
    assert metrics["conand_up"][0][1] == 0.0
    assert metrics["conand_ready"][0][1] == 0.0
    assert metrics["conand_state_file_age_seconds"][0][1] > 500


def test_missing_state_file_does_not_crash(paths):
    snapshot = collect(paths)
    assert snapshot.state is None
    metrics = parse(render(snapshot).decode())
    assert metrics["conand_up"][0][1] == 0.0
    assert "conand_state" not in metrics


def test_backup_summary_uses_the_directory_and_state(paths):
    state_file(paths)
    archive = paths.backups / "conanexiles-20260101T120000Z-scheduled.tar.gz"
    archive.write_bytes(b"x" * 100)
    (paths.backups / "conanexiles-20260101T120000Z-scheduled.tar.gz.sha256").write_text("deadbeef  a\n")
    snapshot = collect(paths)
    metrics = parse(render(snapshot).decode())
    assert metrics["conand_backup_count"][0][1] == 1.0
    assert metrics["conand_backup_bytes"][0][1] == 100.0
    assert metrics["conand_backup_last_bytes"][0][1] == 100.0
    assert snapshot.backup_last_at is not None


def test_build_info_is_a_bounded_label(paths):
    state_file(paths, build="24269196")
    metrics = parse(render(collect(paths)).decode())
    label, value = metrics["conand_build_info"][0]
    assert label["build"] == "24269196"
    assert value == 1.0


def test_render_survives_an_active_maintenance_plan():
    # A scrape must never die while a maintenance plan exists: the whole
    # endpoint fails otherwise (GaugeMetricFamily value/labels pitfall).
    snapshot = Snapshot(sampled_at=time.time(), sampled_mono=0.0, state="ready", maintenance_state="scheduled")
    metrics = parse(render(snapshot).decode())
    assert metrics["conand_maintenance_active"][0][1] == 1.0
    for finished in ("done", "skipped", "failed", "cancelled"):
        ended = Snapshot(
            sampled_at=time.time(), sampled_mono=0.0, state="ready", maintenance_state=finished
        )
        metrics = parse(render(ended).decode())
        assert metrics["conand_maintenance_active"][0][1] == 0.0


def test_collect_reads_the_state_file_once_per_scrape(paths, monkeypatch):
    state_file(paths, last_backup_at=time.time() - 5, last_backup_ok=True)
    from cond import metrics as metrics_module

    reads: list[Path] = []
    real_read = metrics_module._read_json

    def counting_read(path):
        reads.append(path)
        return real_read(path)

    monkeypatch.setattr(metrics_module, "_read_json", counting_read)
    collect(paths)
    assert reads == [paths.state_file]


def test_remote_stats_are_exported(paths):
    state_file(paths)
    snapshot = collect(paths, remote={"depth": 2, "failed": 1, "oldest_pending_age": 42.0, "last_success_at": 100.0})
    metrics = parse(render(snapshot).decode())
    assert metrics["conand_remote_queue_depth"][0][1] == 2.0
    assert metrics["conand_remote_failed"][0][1] == 1.0
    assert metrics["conand_remote_oldest_pending_age_seconds"][0][1] == 42.0


def test_disk_volumes_are_bounded_labels(paths):
    metrics = parse(render(collect(paths)).decode())
    volumes = {labels["volume"] for labels, _ in metrics["conand_disk_free_bytes"]}
    assert volumes <= {"data", "wine", "backups"}
    assert volumes


def test_no_secret_or_high_cardinality_labels(paths):
    state_file(paths, server_name="Secret Server", admin_password="hunter2", message="player Alice joined from 10.0.0.5")
    text = render(collect(paths)).decode()
    assert "hunter2" not in text
    assert "Secret Server" not in text
    assert "Alice" not in text
    assert "10.0.0.5" not in text


# --------------------------------------------------------------------------
# /proc and cgroup parsing
# --------------------------------------------------------------------------
def make_proc(tmp_path: Path, cpu_ticks: int = 250, rss_pages: int = 100) -> Path:
    proc = tmp_path / "proc"
    (proc / "self" / "fd").mkdir(parents=True)
    (proc / "self" / "fd" / "0").write_text("")
    (proc / "self" / "fd" / "1").write_text("")
    comm = "(conand (test))"
    fields = [
        "S",
        "1",
        "1",
        "1",
        "0",
        "-1",
        "4194304",
        "0",
        "0",
        "0",
        "0",
        str(cpu_ticks),
        "0",
        "0",
        "0",
        "20",
        "0",
        "7",
        "0",
    ]
    (proc / "self" / "stat").write_text(f"123 {comm} " + " ".join(fields) + "\n")
    (proc / "self" / "statm").write_text(f"1000 {rss_pages} 100 1 0 0 0\n")
    (proc / "pressure").mkdir()
    (proc / "pressure" / "cpu").write_text("some avg10=1.50 avg60=0.20 avg300=0.10 total=1234\n")
    (proc / "pressure" / "memory").write_text("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
    return proc


def test_process_metrics_from_a_proc_tree(tmp_path):
    proc = make_proc(tmp_path)
    values = read_process(proc)
    assert values["cpu_seconds"] == pytest.approx(250 / os_sysconf(), rel=0.01)
    assert values["rss_bytes"] == 100 * os_sysconf("SC_PAGE_SIZE")
    assert values["open_fds"] == 2
    assert values["threads"] == 7


def os_sysconf(name: str = "SC_CLK_TCK") -> int:
    import os

    return int(os.sysconf(name))


def test_missing_procfs_reports_nothing(tmp_path):
    values = read_process(tmp_path / "absent")
    assert all(value is None for value in values.values())


def test_malformed_procfs_is_not_fabricated(tmp_path):
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "stat").write_text("garbage\n")
    values = read_process(proc)
    assert values["cpu_seconds"] is None
    assert values["rss_bytes"] is None


def test_pressure_parsing(tmp_path):
    proc = make_proc(tmp_path)
    pressure = read_pressure(proc)
    assert pressure["cpu"]["avg10"] == 1.5
    assert pressure["cpu"]["total"] == 1234.0
    assert "memory" in pressure


def test_cgroup_v2(tmp_path):
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "cgroup.controllers").write_text("cpu memory\n")
    (root / "memory.current").write_text("104857600\n")
    (root / "memory.max").write_text("536870912\n")
    (root / "memory.events").write_text("low 0\nhigh 0\nmax 3\noom 0\noom_kill 0\n")
    (root / "cpu.stat").write_text(
        "usage_usec 1234567\nuser_usec 1000000\nsystem_usec 234567\nnr_periods 100\nnr_throttled 7\nthrottled_usec 500000\n"
    )
    values = read_cgroup(root)
    assert values["version"] == "2"
    assert values["memory_used_bytes"] == 104857600
    assert values["memory_limit_bytes"] == 536870912
    assert values["cpu_usage_seconds"] == pytest.approx(1.235)
    assert values["cpu_throttled_seconds"] == pytest.approx(0.5)
    assert values["cpu_throttled_periods"] == 7
    assert values["oom_kills"] == 0


def test_cgroup_unlimited_memory_is_unknown_not_zero(tmp_path):
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "cgroup.controllers").write_text("memory\n")
    (root / "memory.current").write_text("1024\n")
    (root / "memory.max").write_text("max\n")
    (root / "cpu.stat").write_text("usage_usec 1\n")
    values = read_cgroup(root)
    assert values["memory_limit_bytes"] is None
    metrics_snapshot = Snapshot(sampled_at=time.time(), sampled_mono=0.0, cgroup=values)
    text = render(metrics_snapshot).decode()
    assert "conand_cgroup_memory_limit_bytes" not in text


def test_cgroup_v1(tmp_path):
    root = tmp_path / "cgroup"
    (root / "memory").mkdir(parents=True)
    (root / "cpu").mkdir()
    (root / "cpuacct").mkdir()
    (root / "memory" / "memory.limit_in_bytes").write_text(str(2**63 - 4096))
    (root / "memory" / "memory.usage_in_bytes").write_text("2048\n")
    (root / "memory" / "oom_control").write_text("oom_kill_disable 0\nunder_oom 0\noom_kill 2\n")
    (root / "cpu" / "cpu.stat").write_text("nr_periods 10\nnr_throttled 2\nthrottled_time 1500000000\n")
    (root / "cpuacct" / "cpuacct.usage").write_text("2000000000\n")
    values = read_cgroup(root)
    assert values["version"] == "1"
    assert values["memory_limit_bytes"] is None  # the v1 "unlimited" sentinel
    assert values["cpu_throttled_seconds"] == pytest.approx(1.5)
    assert values["cpu_usage_seconds"] == pytest.approx(2.0)
    assert values["oom_kills"] == 2


def test_missing_cgroup_is_unknown(tmp_path):
    values = read_cgroup(tmp_path / "absent")
    assert values["version"] is None
    assert all(value is None for key, value in values.items() if key != "version")


# --------------------------------------------------------------------------
# warnings
# --------------------------------------------------------------------------
def snapshot_with(disks=None, cgroup=None) -> Snapshot:
    return Snapshot(sampled_at=time.time(), sampled_mono=0.0, disks=disks or {}, cgroup=cgroup or {})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_disk_warning_uses_hysteresis(paths, log):
    clock = Clock()
    monitor = ResourceMonitor(ResourceSettings(disk_warn_percent=20.0, alert_cooldown=3600), log, clock=clock)
    disk = {"backups": {"total": 100, "free": 15, "used": 85}}
    events = monitor.evaluate(snapshot_with(disks=disk))
    assert events and events[0].active and events[0].kind == "disk"
    assert monitor.active() == ("disk",)

    disk["backups"]["free"] = 23  # above the threshold but inside the hysteresis band
    assert monitor.evaluate(snapshot_with(disks=disk)) == []
    disk["backups"]["free"] = 26
    recovered = monitor.evaluate(snapshot_with(disks=disk))
    assert recovered and recovered[0].active is False
    assert monitor.active() == ()


def test_memory_warning_and_cooldown(paths, log):
    clock = Clock()
    monitor = ResourceMonitor(ResourceSettings(memory_warn_percent=80.0, alert_cooldown=60), log, clock=clock)
    cgroup = {"memory_used_bytes": 90, "memory_limit_bytes": 100}
    assert monitor.evaluate(snapshot_with(cgroup=cgroup))[0].active is True
    clock.now += 30
    assert monitor.evaluate(snapshot_with(cgroup=cgroup)) == []
    clock.now += 40
    assert monitor.evaluate(snapshot_with(cgroup=cgroup))[0].active is True
    cgroup["memory_used_bytes"] = 79
    assert monitor.evaluate(snapshot_with(cgroup=cgroup)) == []
    cgroup["memory_used_bytes"] = 74
    assert monitor.evaluate(snapshot_with(cgroup=cgroup))[0].active is False


def test_throttle_warning_uses_period_ratio(paths, log):
    monitor = ResourceMonitor(ResourceSettings(throttle_warn_percent=10.0), log, clock=Clock())
    cgroup = {"cpu_throttled_periods": 50, "cpu_periods": 100}
    events = monitor.evaluate(snapshot_with(cgroup=cgroup))
    assert events and events[0].value == pytest.approx(50.0)
    assert events[0].active is True


def test_disabled_thresholds_never_warn(paths, log):
    monitor = ResourceMonitor(ResourceSettings(), log, clock=Clock())
    assert monitor.evaluate(snapshot_with(disks={"backups": {"total": 1, "free": 0, "used": 1}})) == []


# --------------------------------------------------------------------------
# service and endpoint
# --------------------------------------------------------------------------
def test_service_samples_and_exposes_warnings(paths, log):
    state_file(paths)
    events = []
    service = MetricsService(
        MetricsSettings(enabled=False, interval=5),
        ResourceSettings(disk_warn_percent=100.0),
        paths,
        log,
        on_event=events.append,
    )
    snapshot = service.sample()
    assert snapshot.state == "ready"
    assert service.snapshot() is snapshot
    assert events and events[0].kind == "disk"
    service.stop()


def test_endpoint_serves_only_metrics(paths, log):
    state_file(paths)
    service = MetricsService(MetricsSettings(enabled=True, bind="127.0.0.1", port=0), ResourceSettings(), paths, log)
    service.sample()
    server = MetricsServer("127.0.0.1", 0, service.render, log)
    assert server.start() is True
    port = server.bound_port
    assert port
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as response:
            body = response.read().decode()
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("text/plain")
            assert "conand_up" in body
        with pytest.raises(urllib.error.HTTPError) as missing:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/other", timeout=5)
        assert missing.value.code == 404
    finally:
        server.stop()
    assert server.running is False


def test_endpoint_bind_failure_is_not_fatal(paths, log):
    server = MetricsServer("203.0.113.1", 1, lambda: b"", log)
    assert server.start() is False
    assert "game is unaffected" in log.stream.getvalue()
