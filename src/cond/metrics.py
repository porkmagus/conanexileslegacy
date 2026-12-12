"""Read-only metrics: one sampler, one immutable snapshot, one optional endpoint.

Design rules
------------
* The sampler is the only thing that touches the filesystem, ``/proc`` or
  ``/sys``. A scrape renders the last snapshot; it never does I/O of its own and
  never queries the game.
* A value that cannot be established is **omitted**, never reported as zero.
  ``players=0`` therefore always means "zero players", not "no answer yet".
* Counters that only exist for the lifetime of the process are named ``_total``
  and documented as reset-on-restart. Rates are computed from monotonic deltas
  between samples inside one process, never from wall-clock subtraction.
* The endpoint is disabled by default, bound to loopback by default, serves only
  ``GET /metrics`` and cannot change any state.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import MappingProxyType
from typing import Any

from . import __version__
from .envcfg import MetricsSettings, ResourceSettings
from .log import Logger
from .paths import Paths

SAMPLE_VERSION = 1
STATES = (
    "bootstrapping",
    "installing",
    "preparing-mods",
    "starting",
    "ready",
    "degraded",
    "updating",
    "stopping",
    "stopped",
    "failed",
)
DISK_VOLUMES = ("data", "wine", "backups")


def _freeze(values: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(values))


@dataclass(frozen=True)
class Snapshot:
    """One consistent view of the runtime. Never mutated after construction."""

    sampled_at: float
    sampled_mono: float
    version: str = __version__
    state: str | None = None
    state_message: str | None = None
    state_age: float | None = None
    build: str | None = None
    uptime: float | None = None
    ready: bool | None = None
    a2s_up: bool | None = None
    a2s_age: float | None = None
    a2s_latency: float | None = None
    players: int | None = None
    max_players: int | None = None
    player_age: float | None = None
    crashes: int | None = None
    next_restart: float | None = None
    maintenance_state: str | None = None
    maintenance_due: float | None = None
    mods_active: int | None = None
    mods_pending: int | None = None
    backup_last_at: float | None = None
    backup_last_ok: bool | None = None
    backup_last_bytes: int | None = None
    backup_last_duration: float | None = None
    backup_count: int | None = None
    backup_bytes: int | None = None
    remote: Mapping[str, Any] = field(default_factory=dict)
    disks: Mapping[str, Mapping[str, int]] = field(default_factory=dict)
    process: Mapping[str, Any] = field(default_factory=dict)
    cgroup: Mapping[str, Any] = field(default_factory=dict)
    pressure: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": SAMPLE_VERSION,
            "sampled_at": self.sampled_at,
            "version": self.version,
            "state": self.state,
            "state_message": self.state_message,
            "state_age": self.state_age,
            "build": self.build,
            "uptime": self.uptime,
            "ready": self.ready,
            "a2s_up": self.a2s_up,
            "a2s_age": self.a2s_age,
            "a2s_latency": self.a2s_latency,
            "players": self.players,
            "max_players": self.max_players,
            "player_age": self.player_age,
            "crashes": self.crashes,
            "next_restart": self.next_restart,
            "maintenance_state": self.maintenance_state,
            "maintenance_due": self.maintenance_due,
            "mods_active": self.mods_active,
            "mods_pending": self.mods_pending,
            "backup_last_at": self.backup_last_at,
            "backup_last_ok": self.backup_last_ok,
            "backup_last_bytes": self.backup_last_bytes,
            "backup_last_duration": self.backup_last_duration,
            "backup_count": self.backup_count,
            "backup_bytes": self.backup_bytes,
            "remote": dict(self.remote),
            "disks": {name: dict(values) for name, values in self.disks.items()},
            "process": dict(self.process),
            "cgroup": dict(self.cgroup),
            "pressure": {name: dict(values) for name, values in self.pressure.items()},
            "warnings": list(self.warnings),
        }

    def fresh_for(self, seconds: float) -> bool:
        return (time.time() - self.sampled_at) <= seconds


# --------------------------------------------------------------------------
# collection
# --------------------------------------------------------------------------
def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        import json

        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _disk(path: Path) -> dict[str, int] | None:
    try:
        usage = os.statvfs(path) if hasattr(os, "statvfs") else None
    except OSError:
        usage = None
    if usage is not None:
        total = usage.f_blocks * usage.f_frsize
        free = usage.f_bavail * usage.f_frsize
        return {"total": int(total), "free": int(free), "used": int(total - free)}
    try:
        import shutil

        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return {"total": int(usage.total), "free": int(usage.free), "used": int(usage.used)}


def read_process(proc: Path | None = None) -> dict[str, Any]:
    """CPU seconds, RSS and fd count for this process, or None where absent."""
    proc = proc or Path("/proc")
    result: dict[str, Any] = {"cpu_seconds": None, "rss_bytes": None, "open_fds": None, "threads": None}
    try:
        stat = (proc / "self" / "stat").read_text(encoding="utf-8")
    except OSError:
        return result
    # The comm field may contain spaces and parentheses: split after the last ')'.
    try:
        fields = stat[stat.rindex(")") + 2 :].split()
        ticks = float(fields[11]) + float(fields[12])
        result["cpu_seconds"] = ticks / float(os.sysconf("SC_CLK_TCK"))
        result["threads"] = int(fields[17])
    except (ValueError, IndexError, OSError):
        pass
    try:
        statm = (proc / "self" / "statm").read_text(encoding="utf-8").split()
        result["rss_bytes"] = int(statm[1]) * int(os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError, IndexError):
        pass
    with contextlib.suppress(OSError):
        result["open_fds"] = len(list((proc / "self" / "fd").iterdir()))
    return result


def read_pressure(proc: Path | None = None) -> dict[str, dict[str, float]]:
    proc = proc or Path("/proc")
    result: dict[str, dict[str, float]] = {}
    for resource in ("cpu", "memory", "io"):
        try:
            text = (proc / "pressure" / resource).read_text(encoding="utf-8")
        except OSError:
            continue
        values: dict[str, float] = {}
        for line in text.splitlines():
            parts = line.split()
            if not parts or parts[0] != "some":
                continue
            for item in parts[1:]:
                key, _, raw = item.partition("=")
                try:
                    values[key] = float(raw)
                except ValueError:
                    continue
        if values:
            result[resource] = values
    return result


def _parse_cpu_stat(text: str, *, keys: Mapping[str, str]) -> dict[str, float]:
    values: dict[str, float] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        key = keys.get(parts[0])
        if key is None:
            continue
        try:
            values[key] = float(parts[1])
        except ValueError:
            continue
    return values


def read_cgroup(root: Path | None = None) -> dict[str, Any]:
    """Memory/CPU/OOM limits and usage from cgroup v2 or v1, or None."""
    root = root or Path("/sys/fs/cgroup")
    result: dict[str, Any] = {
        "version": None,
        "memory_used_bytes": None,
        "memory_limit_bytes": None,
        "cpu_usage_seconds": None,
        "cpu_throttled_seconds": None,
        "cpu_throttled_periods": None,
        "cpu_periods": None,
        "oom_kills": None,
    }
    v2 = (root / "cgroup.controllers").is_file()
    result["version"] = "2" if v2 else ("1" if (root / "memory").is_dir() else None)
    try:
        if v2:
            used = _int_or_none((root / "memory.current").read_text(encoding="utf-8").strip())
            limit_raw = (root / "memory.max").read_text(encoding="utf-8").strip()
            result["memory_used_bytes"] = used
            result["memory_limit_bytes"] = None if limit_raw == "max" else _int_or_none(limit_raw)
            cpu = _parse_cpu_stat(
                (root / "cpu.stat").read_text(encoding="utf-8"),
                keys={
                    "usage_usec": "usage_usec",
                    "throttled_usec": "throttled_usec",
                    "nr_periods": "nr_periods",
                    "nr_throttled": "nr_throttled",
                },
            )
            result["cpu_usage_seconds"] = _us(cpu.get("usage_usec"))
            result["cpu_throttled_seconds"] = _us(cpu.get("throttled_usec"))
            result["cpu_throttled_periods"] = cpu.get("nr_throttled")
            result["cpu_periods"] = cpu.get("nr_periods")
            events = (root / "memory.events").read_text(encoding="utf-8")
            for line in events.splitlines():
                if line.startswith("oom_kill "):
                    result["oom_kills"] = _int_or_none(line.split()[1])
        else:
            memory = root / "memory"
            limit_raw = (memory / "memory.limit_in_bytes").read_text(encoding="utf-8").strip()
            limit = _int_or_none(limit_raw)
            # cgroup v1 uses a sentinel close to 2^63 for "unlimited".
            result["memory_limit_bytes"] = None if limit is None or limit >= 2**60 else limit
            result["memory_used_bytes"] = _int_or_none(
                (memory / "memory.usage_in_bytes").read_text(encoding="utf-8").strip()
            )
            cpu = _parse_cpu_stat(
                (root / "cpu" / "cpu.stat").read_text(encoding="utf-8"),
                keys={
                    "nr_periods": "nr_periods",
                    "nr_throttled": "nr_throttled",
                    "throttled_time": "throttled_time",
                },
            )
            result["cpu_throttled_seconds"] = _ns(cpu.get("throttled_time"))
            result["cpu_throttled_periods"] = cpu.get("nr_throttled")
            result["cpu_periods"] = cpu.get("nr_periods")
            with contextlib.suppress(OSError, ValueError):
                result["cpu_usage_seconds"] = _ns(
                    float((root / "cpuacct" / "cpuacct.usage").read_text(encoding="utf-8").strip())
                )
            with contextlib.suppress(OSError, ValueError):
                for line in (memory / "oom_control").read_text(encoding="utf-8").splitlines():
                    if line.startswith("oom_kill "):
                        result["oom_kills"] = _int_or_none(line.split()[1])
    except OSError:
        return result
    return result


def _int_or_none(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _us(value: float | None) -> float | None:
    return None if value is None else round(value / 1_000_000.0, 3)


def _ns(value: float | None) -> float | None:
    return None if value is None else round(value / 1_000_000_000.0, 6)


def _parse_local_iso(value: Any) -> float | None:
    if not value:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def collect(
    paths: Paths,
    *,
    state: Mapping[str, Any] | None = None,
    remote: Mapping[str, Any] | None = None,
    now: float | None = None,
    proc: Path | None = None,
    cgroup_root: Path | None = None,
) -> Snapshot:
    """Take one bounded sample. Never raises for missing data."""
    wall = time.time() if now is None else now
    mono = time.monotonic()
    if state is None:
        state = _read_json(paths.state_file) or {}

    state_value = str(state.get("state")) if state.get("state") else None
    updated_at = state.get("updated_at")
    state_age = None
    if isinstance(updated_at, (int, float)):
        state_age = max(0.0, wall - float(updated_at))
    started_at = state.get("started_at")
    uptime = None
    if isinstance(started_at, (int, float)) and started_at > 0:
        uptime = max(0.0, wall - float(started_at))
    checked_at = state.get("health_checked_at")
    a2s_age = None
    player_age = None
    if isinstance(checked_at, (int, float)):
        a2s_age = max(0.0, wall - float(checked_at))
        player_age = a2s_age
    players = state.get("players")
    if not isinstance(players, int):
        players = None
    max_players = state.get("max_players")
    if not isinstance(max_players, int):
        max_players = None
    latency = state.get("health_latency")
    if not isinstance(latency, (int, float)):
        latency = None
    health_ok = state.get("health_ok")
    ready = None
    if state_value is not None:
        ready = state_value == "ready" and bool(health_ok) and a2s_age is not None and a2s_age <= 90
    plan = state.get("maintenance") if isinstance(state.get("maintenance"), dict) else None
    mods_state = state.get("mods_state") if isinstance(state.get("mods_state"), dict) else None
    mods_active = None
    mods_pending = None
    if isinstance(mods_state, dict):
        ids = mods_state.get("ids")
        if isinstance(ids, list):
            mods_active = len(ids)
        plan = mods_state.get("plan")
        if isinstance(plan, dict) and plan.get("has_changes") is not None:
            mods_pending = sum(
                len(plan.get(key) or [])
                for key in ("added", "removed", "changed", "reordered")
                if isinstance(plan.get(key), list)
            )

    backups = _backup_summary(paths, state)

    disks: dict[str, Mapping[str, int]] = {}
    for name, path in (("data", paths.root), ("wine", paths.wine), ("backups", paths.backups)):
        usage = _disk(path)
        if usage is not None:
            disks[name] = _freeze(usage)

    cgroup = read_cgroup(cgroup_root)
    process = read_process(proc)
    pressure = read_pressure(proc)

    return Snapshot(
        sampled_at=wall,
        sampled_mono=mono,
        state=state_value,
        state_message=str(state.get("message") or "") or None,
        state_age=state_age,
        build=str(state.get("build")) if state.get("build") else None,
        uptime=uptime,
        ready=ready,
        a2s_up=bool(health_ok) if checked_at is not None else None,
        a2s_age=a2s_age,
        a2s_latency=float(latency) if latency is not None else None,
        players=players,
        max_players=max_players,
        player_age=player_age,
        crashes=state.get("crashes") if isinstance(state.get("crashes"), int) else None,
        next_restart=state.get("next_restart") if isinstance(state.get("next_restart"), (int, float)) else None,
        maintenance_state=str(plan.get("state")) if plan and plan.get("state") else None,
        maintenance_due=float(plan["due_at"]) if plan and isinstance(plan.get("due_at"), (int, float)) else None,
        mods_active=mods_active,
        mods_pending=mods_pending,
        backup_last_at=backups.get("last_at"),
        backup_last_ok=backups.get("last_ok"),
        backup_last_bytes=backups.get("last_bytes"),
        backup_last_duration=backups.get("last_duration"),
        backup_count=backups.get("count"),
        backup_bytes=backups.get("bytes"),
        remote=_freeze(remote or {}),
        disks=_freeze(disks),
        process=_freeze(process),
        cgroup=_freeze(cgroup),
        pressure=_freeze({name: _freeze(values) for name, values in pressure.items()}),
    )


def _backup_summary(paths: Paths, state: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Cheap directory listing (no hashing, no recursion).

    ``state`` is the already-read runtime state; passing it in keeps one scrape
    to a single state-file read. Callers that have none may omit it.
    """
    from .backup import ARCHIVE_RE

    summary: dict[str, Any] = {"count": 0, "bytes": 0, "last_at": None, "last_ok": None, "last_bytes": None, "last_duration": None}
    try:
        entries = [entry for entry in paths.backups.iterdir() if entry.is_file() and ARCHIVE_RE.match(entry.name)]
    except OSError:
        return summary
    total = 0
    newest: tuple[float, Path] | None = None
    for entry in entries:
        try:
            stat = entry.stat()
        except OSError:
            continue
        total += stat.st_size
        if newest is None or stat.st_mtime > newest[0]:
            newest = (stat.st_mtime, entry)
    summary["count"] = len(entries)
    summary["bytes"] = total
    if newest is not None:
        summary["last_at"] = newest[0]
        summary["last_bytes"] = newest[1].stat().st_size
        summary["last_ok"] = True
    if state is None:
        state = _read_json(paths.state_file) or {}
    if isinstance(state.get("last_backup_at"), (int, float)):
        summary["last_at"] = float(state["last_backup_at"])
        if state.get("last_backup_ok") is not None:
            summary["last_ok"] = bool(state["last_backup_ok"])
        summary["last_bytes"] = state.get("last_backup_bytes")
        duration = state.get("last_backup_duration")
        summary["last_duration"] = float(duration) if isinstance(duration, (int, float)) else None
    return summary


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------
def render(snapshot: Snapshot) -> bytes:
    """Prometheus text exposition. Only known values are emitted."""
    from prometheus_client import CollectorRegistry, generate_latest
    from prometheus_client.core import GaugeMetricFamily

    registry = CollectorRegistry()
    registry.register(_Collector(snapshot, GaugeMetricFamily))
    return generate_latest(registry)


class _Collector:
    def __init__(self, snapshot: Snapshot, family: Any) -> None:
        self.snapshot = snapshot
        self.Gauge = family

    def _gauge(self, name: str, doc: str, value: Any) -> Any | None:
        if value is None:
            return None
        family = self.Gauge(name, doc)
        family.add_metric([], float(value))
        return family

    def collect(self):
        s = self.snapshot
        yield self._gauge("conand_up", "1 when a fresh runtime state file exists.", 1 if s.state_age is not None and s.state_age <= 120 else 0)
        if s.state is not None:
            family = self.Gauge("conand_state", "1 for the current runtime state (bounded label set).", labels=["state"])
            for name in STATES:
                family.add_metric([name], 1.0 if name == s.state else 0.0)
            yield family
        for name, doc, value in (
            ("conand_ready", "1 when the server is ready and its last A2S check is fresh.", s.ready),
            ("conand_uptime_seconds", "Seconds since the runtime started.", s.uptime),
            ("conand_state_file_age_seconds", "Age of the runtime state file.", s.state_age),
            ("conand_a2s_up", "1 when the last A2S query succeeded.", s.a2s_up),
            ("conand_a2s_latency_seconds", "Latency of the last A2S query.", s.a2s_latency),
            ("conand_a2s_checked_age_seconds", "Age of the last A2S query.", s.a2s_age),
            ("conand_players", "Players reported by the last A2S query (omitted when unknown).", s.players),
            ("conand_players_max", "Max players reported by the last A2S query.", s.max_players),
            ("conand_player_data_age_seconds", "Age of the player count.", s.player_age),
            ("conand_recent_crashes", "Crashes inside the crash-brake window.", s.crashes),
            ("conand_next_restart_timestamp_seconds", "Next scheduled restart, Unix seconds.", s.next_restart),
            ("conand_maintenance_due_timestamp_seconds", "When the pending maintenance plan is due, Unix seconds.", s.maintenance_due),
            ("conand_mods_active", "Active .pak files in the running mod generation.", s.mods_active),
            ("conand_mods_pending_changes", "Mod changes detected but not yet applied.", s.mods_pending),
            ("conand_backup_last_success_timestamp_seconds", "Unix time of the newest local archive.", s.backup_last_at),
            ("conand_backup_last_duration_seconds", "Duration of the last backup operation.", s.backup_last_duration),
            ("conand_backup_last_bytes", "Size of the newest local archive.", s.backup_last_bytes),
            ("conand_backup_count", "Local archives on the backups volume.", s.backup_count),
            ("conand_backup_bytes", "Bytes used by local archives.", s.backup_bytes),
        ):
            family = self._gauge(name, doc, value)
            if family is not None:
                yield family
        if s.backup_last_at is not None:
            age = max(0.0, time.time() - s.backup_last_at)
            family = self._gauge("conand_backup_age_seconds", "Age of the newest local archive.", age)
            if family is not None:
                yield family
        if s.backup_last_ok is not None:
            family = self._gauge("conand_backup_last_ok", "1 when the last backup operation succeeded.", 1 if s.backup_last_ok else 0)
            if family is not None:
                yield family
        if s.build:
            family = self.Gauge("conand_build_info", "Build identity (bounded labels).", labels=["build", "version"])
            family.add_metric([s.build, s.version], 1.0)
            yield family
        if s.maintenance_state:
            # labels=[] must not be passed positionally: the third positional
            # argument is the VALUE, and a list there kills the whole scrape.
            family = self.Gauge("conand_maintenance_active", "1 when a maintenance plan is active.")
            family.add_metric([], 0.0 if s.maintenance_state in ("done", "skipped", "failed", "cancelled") else 1.0)
            yield family
        if s.disks:
            free = self.Gauge("conand_disk_free_bytes", "Free bytes on a managed volume.", labels=["volume"])
            total = self.Gauge("conand_disk_total_bytes", "Total bytes on a managed volume.", labels=["volume"])
            for name in sorted(s.disks):
                values = s.disks[name]
                if "free" in values:
                    free.add_metric([name], float(values["free"]))
                if "total" in values:
                    total.add_metric([name], float(values["total"]))
            yield free
            yield total
        if s.remote:
            for name, doc, key in (
                ("conand_remote_queue_depth", "Queued and running remote uploads.", "depth"),
                ("conand_remote_failed", "Uploads that exhausted their retries and need `remote sync`.", "failed"),
                ("conand_remote_oldest_pending_age_seconds", "Age of the oldest unfinished upload.", "oldest_pending_age"),
                ("conand_remote_last_success_timestamp_seconds", "Unix time of the last verified upload.", "last_success_at"),
            ):
                family = self._gauge(name, doc, s.remote.get(key))
                if family is not None:
                    yield family
        for name, doc, key in (
            ("conand_process_cpu_seconds_total", "CPU time used by the runtime process.", "cpu_seconds"),
            ("conand_process_resident_memory_bytes", "Resident memory of the runtime process.", "rss_bytes"),
            ("conand_process_open_fds", "Open file descriptors of the runtime process.", "open_fds"),
            ("conand_process_threads", "Threads in the runtime process.", "threads"),
        ):
            family = self._gauge(name, doc, s.process.get(key))
            if family is not None:
                yield family
        for name, doc, key in (
            ("conand_cgroup_memory_usage_bytes", "Memory charged to the container cgroup.", "memory_used_bytes"),
            ("conand_cgroup_memory_limit_bytes", "Memory limit of the container cgroup.", "memory_limit_bytes"),
            ("conand_cgroup_cpu_seconds_total", "CPU time charged to the container cgroup.", "cpu_usage_seconds"),
            ("conand_cgroup_cpu_throttled_seconds_total", "CPU throttling time for the container cgroup.", "cpu_throttled_seconds"),
            ("conand_cgroup_cpu_throttled_periods_total", "Throttled CPU periods for the container cgroup.", "cpu_throttled_periods"),
            ("conand_cgroup_cpu_periods_total", "CPU periods observed for the container cgroup.", "cpu_periods"),
            ("conand_cgroup_oom_kills_total", "OOM kills recorded for the container cgroup.", "oom_kills"),
        ):
            family = self._gauge(name, doc, s.cgroup.get(key))
            if family is not None:
                yield family
        if s.cgroup.get("version"):
            family = self.Gauge("conand_cgroup_info", "cgroup version in use.", labels=["version"])
            family.add_metric([str(s.cgroup["version"])], 1.0)
            yield family
        if s.pressure:
            avg = self.Gauge("conand_pressure_some_avg10", "PSI 'some' average over 10s, percent.", labels=["resource"])
            total = self.Gauge("conand_pressure_some_seconds_total", "PSI 'some' total stall time, seconds.", labels=["resource"])
            for resource in sorted(s.pressure):
                values = s.pressure[resource]
                if "avg10" in values:
                    avg.add_metric([resource], float(values["avg10"]))
                if "total" in values:
                    total.add_metric([resource], float(values["total"]))
            yield avg
            yield total
        timestamp = self._gauge("conand_metrics_sample_timestamp_seconds", "Unix time of the sample this scrape rendered.", s.sampled_at)
        if timestamp is not None:
            yield timestamp
        age = self._gauge("conand_metrics_sample_age_seconds", "Age of the sample this scrape rendered.", max(0.0, time.time() - s.sampled_at))
        if age is not None:
            yield age
        if s.warnings:
            family = self.Gauge("conand_resource_warning", "1 for an active resource warning.", labels=["kind"])
            for kind in s.warnings:
                family.add_metric([kind], 1.0)
            yield family


# --------------------------------------------------------------------------
# server
# --------------------------------------------------------------------------
class MetricsServer:
    """A tiny read-only HTTP server for ``GET /metrics``."""

    def __init__(
        self,
        bind: str,
        port: int,
        renderer: Callable[[], bytes],
        log: Logger,
    ) -> None:
        self.bind = bind
        self.port = port
        self.renderer = renderer
        self.log = log
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def bound_port(self) -> int | None:
        if self._server is None:
            return None
        return int(self._server.server_address[1])

    def start(self) -> bool:
        if self.running:
            return True
        renderer = self.renderer
        log = self.log

        class Handler(BaseHTTPRequestHandler):
            server_version = "conand-metrics/1"
            sys_version = ""
            timeout = 5

            def do_GET(self) -> None:
                if self.path != "/metrics":
                    self.send_error(404)
                    return
                try:
                    payload = renderer()
                except Exception as error:  # pragma: no cover - renderer is local
                    log.error("metrics rendering failed", reason=repr(error))
                    self.send_error(500)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)

            def do_HEAD(self) -> None:
                self.send_response(405)
                self.send_header("Allow", "GET")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                log.debug("metrics request", line=format % args)

        try:
            server = ThreadingHTTPServer((self.bind, self.port), Handler)
        except OSError as error:
            self.log.error(
                "cannot start the metrics endpoint; the game is unaffected",
                bind=self.bind,
                port=self.port,
                reason=str(error),
            )
            return False
        server.daemon_threads = True
        server.request_queue_size = 8
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, name="metrics-http", daemon=True)
        self._thread.start()
        self.log.info("metrics endpoint listening", bind=self.bind, port=self.port, path="/metrics")
        return True

    def stop(self) -> None:
        server, thread = self._server, self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(5)
        self.log.info("metrics endpoint stopped")


# --------------------------------------------------------------------------
# resource warnings
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class ResourceEvent:
    kind: str
    active: bool
    value: float | None
    threshold: float
    message: str


class ResourceMonitor:
    """Thresholds with hysteresis and a cooldown. It never acts on the host."""

    HYSTERESIS = 5.0

    def __init__(
        self,
        settings: ResourceSettings,
        log: Logger,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.log = log
        self.clock = clock
        self._active: dict[str, bool] = {}
        self._last_emit: dict[str, float] = {}

    def evaluate(self, snapshot: Snapshot) -> list[ResourceEvent]:
        events: list[ResourceEvent] = []
        now = self.clock()
        checks: list[tuple[str, float | None, float | None, bool]] = []

        disk_percent = None
        usage = snapshot.disks.get("backups")
        if usage and usage.get("total"):
            disk_percent = 100.0 * float(usage["free"]) / float(usage["total"])
        checks.append(("disk", disk_percent, self.settings.disk_warn_percent, True))

        memory_percent = None
        used = snapshot.cgroup.get("memory_used_bytes")
        limit = snapshot.cgroup.get("memory_limit_bytes")
        if isinstance(used, int) and isinstance(limit, int) and limit > 0:
            memory_percent = 100.0 * used / limit
        checks.append(("memory", memory_percent, self.settings.memory_warn_percent, False))

        throttle_percent = None
        periods = snapshot.cgroup.get("cpu_periods")
        throttled_periods = snapshot.cgroup.get("cpu_throttled_periods")
        if isinstance(throttled_periods, (int, float)) and isinstance(periods, (int, float)) and periods:
            throttle_percent = 100.0 * throttled_periods / periods
        checks.append(("throttling", throttle_percent, self.settings.throttle_warn_percent, False))

        for kind, value, threshold, low_is_bad in checks:
            if threshold is None or value is None:
                continue
            active = self._active.get(kind, False)
            if low_is_bad:
                trip = value <= threshold
                clear = value > threshold + self.HYSTERESIS
            else:
                trip = value >= threshold
                clear = value < threshold - self.HYSTERESIS
            if not active and trip:
                self._active[kind] = True
                self._last_emit[kind] = now
                events.append(self._event(kind, True, value, threshold))
            elif active and clear:
                self._active[kind] = False
                self._last_emit[kind] = now
                events.append(self._event(kind, False, value, threshold))
            elif active and now - self._last_emit.get(kind, 0) >= self.settings.alert_cooldown:
                self._last_emit[kind] = now
                events.append(self._event(kind, True, value, threshold))
        return events

    def active(self) -> tuple[str, ...]:
        return tuple(sorted(kind for kind, active in self._active.items() if active))

    def _event(self, kind: str, active: bool, value: float, threshold: float) -> ResourceEvent:
        if kind == "disk":
            text = (
                f"free disk on /backups is {value:.1f}% (threshold {threshold:.1f}%)"
                if active
                else f"free disk on /backups recovered to {value:.1f}%"
            )
        elif kind == "memory":
            text = (
                f"container memory use is {value:.1f}% of its limit (threshold {threshold:.1f}%)"
                if active
                else f"container memory use recovered to {value:.1f}%"
            )
        else:
            text = (
                f"CPU throttling is {value:.1f}% of periods (threshold {threshold:.1f}%)"
                if active
                else f"CPU throttling recovered to {value:.1f}%"
            )
        if active:
            self.log.warn("resource warning: " + text, kind=kind, value=round(value, 1), threshold=threshold)
        else:
            self.log.info("resource warning cleared: " + text, kind=kind, value=round(value, 1))
        return ResourceEvent(kind=kind, active=active, value=round(value, 1), threshold=threshold, message=text)


# --------------------------------------------------------------------------
# service
# --------------------------------------------------------------------------
class MetricsService:
    """The daemon-side sampler thread and its optional endpoint."""

    def __init__(
        self,
        settings: MetricsSettings,
        resources: ResourceSettings,
        paths: Paths,
        log: Logger,
        *,
        state_provider: Callable[[], Mapping[str, Any]] | None = None,
        remote_provider: Callable[[], Mapping[str, Any]] | None = None,
        on_event: Callable[[ResourceEvent], None] | None = None,
        proc: Path | None = None,
        cgroup_root: Path | None = None,
    ) -> None:
        self.settings = settings
        self.paths = paths
        self.log = log
        self.state_provider = state_provider
        self.remote_provider = remote_provider
        self.on_event = on_event or (lambda event: None)
        self.proc = proc
        self.cgroup_root = cgroup_root
        self.monitor = ResourceMonitor(resources, log) if resources.any_warning else None
        self._lock = threading.Lock()
        self._snapshot: Snapshot | None = None
        self._server: MetricsServer | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.errors = 0

    def build(self) -> Snapshot:
        state = None
        if self.state_provider is not None:
            state = dict(self.state_provider())
        remote = self.remote_provider() if self.remote_provider is not None else None
        snapshot = collect(
            self.paths,
            state=state,
            remote=remote,
            proc=self.proc,
            cgroup_root=self.cgroup_root,
        )
        if self.monitor is not None:
            events = self.monitor.evaluate(snapshot)
            for event in events:
                self.on_event(event)
            snapshot = replace(snapshot, warnings=self.monitor.active())
        return snapshot

    def snapshot(self) -> Snapshot | None:
        with self._lock:
            return self._snapshot

    def render(self) -> bytes:
        snapshot = self.snapshot() or self.build()
        return render(snapshot)

    def sample(self) -> Snapshot:
        try:
            snapshot = self.build()
        except Exception as error:  # pragma: no cover - collection is defensive
            self.errors += 1
            self.log.error("metrics sampling failed", reason=repr(error))
            raise
        with self._lock:
            self._snapshot = snapshot
        return snapshot

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="metrics-sampler", daemon=True)
        self._thread.start()
        if self.settings.enabled:
            self._server = MetricsServer(self.settings.bind, self.settings.port, self.render, self.log)
            if not self._server.start():
                self._server = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.sample()
            except Exception:
                self.errors += 1
            self._stop.wait(float(self.settings.interval))

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(5)
        if self._server is not None:
            self._server.stop()
            self._server = None
