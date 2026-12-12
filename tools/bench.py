#!/usr/bin/env python3
"""Synthetic benchmark harness for the runtime's own work.

This measures the parts that are reproducible on any machine: snapshotting a
world database into an archive, restoring it into fresh volumes, and taking and
comparing a mod lock. It deliberately does **not** measure frame rate, Wine
overhead or game load: those need an authorised linux/amd64 host with the real
depot and a client, and are recorded as native gates instead.

Results are JSON: every phase reports each sample plus median/min/max, together
with the machine and tool versions, so two runs can be compared honestly.

Since schema 1 of the *report* format (tools/bench-schema.json) the payload
also carries a machine-readable ``report`` object: per-trial raw records and a
summary with exact commands, repo commit + image digest, host metadata, the
workload definition, feature flags, cache state, median/dispersion (p95/p99
only when the repetition count justifies them) and a comparison verdict
(better/same/worse/insufficient-data) against a named baseline. The legacy
top-level shape is unchanged; ``report`` is additive. Unknown values are JSON
null and never a measurement of zero.

    tools/bench.py --trials 3 --size-mb 64 --json-out bench.json
    tools/bench.py --trials 20 --baseline old-bench.json --cache-state cold
    tools/bench.py --validate-report bench.json
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import platform
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cond.backup import BackupManager  # noqa: E402
from cond.envcfg import Settings  # noqa: E402
from cond.log import Logger  # noqa: E402
from cond.modlock import compare, lock_from_generation  # noqa: E402
from cond.mods import Generation, ModFile, generation_id_for, sha256_file  # noqa: E402
from cond.paths import Paths  # noqa: E402

SCHEMA = 1

# ---- report format (tools/bench-schema.json) --------------------------------
REPORT_SCHEMA = 1
P95_MIN_SAMPLES = 20
P99_MIN_SAMPLES = 100
MIN_COMPARABLE_SAMPLES = 3
VERDICT_MARGIN = 0.05
VERDICTS = ("better", "same", "worse", "insufficient-data")
CACHE_STATES = ("cold", "warm", "unknown")
REPORT_REQUIRED = (
    "report_schema",
    "report_id",
    "label",
    "generated_at",
    "duration_seconds",
    "tool",
    "provenance",
    "host",
    "workload",
    "feature_flags",
    "cache_state",
    "trials",
    "summary",
    "comparison",
    "scope",
)
# Only non-secret variables are ever recorded; never a full environment dump.
_ENV_ALLOWLIST = (
    "TZ",
    "CONAND_IMAGE_REF",
    "CONAND_IMAGE_DIGEST",
    "CONAND_ACCEPTANCE_IMAGE",
    "CONAND_ACCEPTANCE_LABEL",
    "GZIP",
    "OMP_NUM_THREADS",
)

Logger_ = Logger("error", stream=io.StringIO())


def _paths(base: Path, name: str) -> Paths:
    paths = Paths(
        root=base / name / "conanexiles",
        wine=base / name / "wine",
        backups=base / name / "backups",
        run=base / name / "run",
    )
    paths.ensure()
    (paths.wine).mkdir(parents=True, exist_ok=True)
    paths.backups.mkdir(parents=True, exist_ok=True)
    return paths


def _world(paths: Paths, size_mb: int, *, entropy: str = "compressible") -> Path:
    """Create a synthetic world.

    ``compressible`` repeats one blob (the original fixture); ``mixed`` mixes
    random and repetitive pages so gzip levels behave more like a real database
    instead of compressing everything to nothing.
    """
    paths.saved_dir.mkdir(parents=True, exist_ok=True)
    database = paths.saved_dir / "game.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE IF NOT EXISTS blob (id INTEGER PRIMARY KEY, payload BLOB)")
        repetitive = b"x" * (1024 * 1024)
        for index in range(size_mb):
            payload = os.urandom(1024 * 1024) if entropy == "mixed" and index % 2 else repetitive
            connection.execute("INSERT INTO blob (payload) VALUES (?)", (payload,))
        connection.commit()
    finally:
        connection.close()
    return database


def _settings(level: int = 9) -> Settings:
    return Settings(
        admin_password="bench-password-1",
        backup_enabled=False,
        backup_retention=50,
        backup_compression_level=level,
    )


def stats(samples: list[float]) -> dict[str, float | int | None]:
    if not samples:
        return {"samples": 0, "median": None, "min": None, "max": None}
    return {
        "samples": len(samples),
        "median": round(statistics.median(samples), 4),
        "min": round(min(samples), 4),
        "max": round(max(samples), 4),
    }


def phase_backup(base: Path, *, trials: int, size_mb: int, level: int = 9, entropy: str = "compressible") -> dict[str, object]:
    paths = _paths(base, "backup-source")
    _world(paths, size_mb, entropy=entropy)
    manager = BackupManager(_settings(level), paths, Logger_)
    samples: list[float] = []
    sizes: list[int] = []
    for _ in range(trials):
        started = time.perf_counter()
        info = manager.create(reason="manual")
        samples.append(time.perf_counter() - started)
        if info is not None:
            sizes.append(info.size)
    return {
        "phase": "backup-create",
        "unit": "seconds",
        "world_mb": size_mb,
        "entropy": entropy,
        "compression_level": level,
        "archive_bytes": round(statistics.median(sizes)) if sizes else None,
        **stats(samples),
        "samples_raw": [round(value, 4) for value in samples],
    }


def phase_restore(base: Path, *, trials: int, size_mb: int) -> dict[str, object]:
    source = _paths(base, "restore-source")
    _world(source, size_mb)
    manager = BackupManager(_settings(), source, Logger_)
    archive = manager.create(reason="manual")
    if archive is None:
        raise SystemExit("no archive was produced")
    samples: list[float] = []
    for _ in range(trials):
        target = _paths(base, f"restore-target-{time.time_ns()}")
        target_manager = BackupManager(_settings(), target, Logger_)
        started = time.perf_counter()
        target_manager.restore(archive.path)
        samples.append(time.perf_counter() - started)
    return {
        "phase": "restore",
        "unit": "seconds",
        "world_mb": size_mb,
        **stats(samples),
        "samples_raw": [round(value, 4) for value in samples],
    }


def phase_compression(base: Path, *, trials: int, size_mb: int, entropy: str = "mixed") -> dict[str, object]:
    """gzip level tradeoff on one unchanged world: CPU seconds versus bytes."""
    paths = _paths(base, "compression-source")
    _world(paths, size_mb, entropy=entropy)
    rows: list[dict[str, object]] = []
    for level in (1, 3, 6, 9):
        manager = BackupManager(_settings(level), paths, Logger_)
        samples: list[float] = []
        sizes: list[int] = []
        for _ in range(max(2, trials)):
            started = time.perf_counter()
            info = manager.create(reason="manual")
            samples.append(time.perf_counter() - started)
            if info is not None:
                sizes.append(info.size)
        rows.append(
            {
                "level": level,
                "median_seconds": round(statistics.median(samples), 4) if samples else None,
                "min_seconds": round(min(samples), 4) if samples else None,
                "max_seconds": round(max(samples), 4) if samples else None,
                "archive_bytes": round(statistics.median(sizes)) if sizes else None,
                "samples": len(samples),
                "samples_raw": [round(value, 4) for value in samples],
            }
        )
    reference = next((row["archive_bytes"] for row in rows if row["level"] == 9), None)
    for row in rows:
        if reference and row["archive_bytes"]:
            row["ratio_vs_level9"] = round(int(row["archive_bytes"]) / int(reference), 3)
    return {
        "phase": "backup-compression",
        "unit": "seconds",
        "world_mb": size_mb,
        "entropy": entropy,
        "levels": rows,
    }


def phase_worker(base: Path, *, trials: int) -> dict[str, object]:
    """Prove scheduling a slow job does not run it on the caller's thread."""
    import threading

    from cond.jobs import BackgroundWorker

    worker = BackgroundWorker(Logger_)
    worker.start()
    submit_ms: list[float] = []
    poll_ms: list[float] = []
    job_seconds: list[float] = []
    try:
        for _ in range(max(3, trials)):
            release = threading.Event()
            started = time.perf_counter()
            submitted = worker.submit("bench", lambda: time.sleep(0.25))
            submit_ms.append((time.perf_counter() - started) * 1000)
            if not submitted:
                continue
            poll_started = time.perf_counter()
            worker.poll()
            poll_ms.append((time.perf_counter() - poll_started) * 1000)
            release.set()
            worker.wait_idle(2.0)
            results = worker.poll()
            if results:
                job_seconds.append(results[-1].duration)
    finally:
        worker.stop(2.0)
    return {
        "phase": "worker-responsiveness",
        "unit": "milliseconds",
        "units": {"submit_ms": "milliseconds", "poll_ms": "milliseconds", "job_seconds": "seconds"},
        "submit_ms": stats(submit_ms),
        "poll_ms": stats(poll_ms),
        "job_seconds": stats(job_seconds),
        "samples_raw_submit_ms": [round(value, 4) for value in submit_ms],
        "samples_raw_poll_ms": [round(value, 4) for value in poll_ms],
        "samples_raw_job_seconds": [round(value, 4) for value in job_seconds],
        "note": "a 0.5 s job must not appear in submit or poll time",
    }


def phase_modlock(base: Path, *, trials: int, items: int) -> dict[str, object]:
    paths = _paths(base, "modlock")
    files: list[ModFile] = []
    directory = paths.gens_dir / "bench"
    for index in range(items):
        mod_id = 100000 + index
        relative = f"mod_{mod_id}.pak"
        target = directory / str(mod_id) / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"pak-{mod_id}".encode() * 1024)
        files.append(
            ModFile(
                mod_id=mod_id,
                relative_path=relative,
                sha256=sha256_file(target),
                size=target.stat().st_size,
            )
        )
    generation = Generation(
        generation_id=generation_id_for(tuple(files)),
        directory=directory,
        files=tuple(files),
        ids=tuple(item.mod_id for item in files),
    )
    samples: list[float] = []
    for _ in range(trials):
        started = time.perf_counter()
        lock = lock_from_generation(generation, build="bench")
        comparison = compare(lock, generation)
        if not comparison.matches:
            raise SystemExit("a self-comparison must match")
        samples.append(time.perf_counter() - started)
    return {
        "phase": "mod-lock-and-compare",
        "unit": "seconds",
        "paks": items,
        **stats(samples),
        "samples_raw": [round(value, 4) for value in samples],
    }


def environment() -> dict[str, object]:
    docker = None
    binary = shutil.which("docker")
    if binary:
        try:
            docker = subprocess.run(
                [binary, "version", "--format", "{{.Server.Version}}"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ).stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            docker = None
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "docker_server": docker,
        "kernel": platform.release(),
    }


# --------------------------------------------------------------------------
# machine-readable report (tools/bench-schema.json)
# --------------------------------------------------------------------------

def _command_output(argv: list[str]) -> str | None:
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def _cpu_model() -> str | None:
    if sys.platform == "darwin":
        return _command_output(["sysctl", "-n", "machdep.cpu.brand_string"]) or platform.processor() or None
    if sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip() or None
        except OSError:
            return None
    return platform.processor() or None


def _memory_bytes() -> int | None:
    if sys.platform == "darwin":
        raw = _command_output(["sysctl", "-n", "hw.memsize"])
        return int(raw) if raw and raw.isdigit() else None
    try:
        return int(os.sysconf("SC_PHYS_PAGES")) * int(os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError):
        return None


def _filesystem(path: Path) -> dict[str, object]:
    """Filesystem type and space for ``path``; null where the host hides it."""
    result: dict[str, object] = {"type": None, "total_bytes": None, "free_bytes": None}
    raw = _command_output(["df", "-T", "-P", str(path)])
    if raw:
        lines = [line for line in raw.splitlines() if line.strip()]
        if len(lines) >= 2:
            columns = lines[-1].split()
            if len(columns) >= 7:
                result["type"] = columns[1] if columns[1] != "-" else None
                try:
                    result["total_bytes"] = int(columns[2]) * 1024
                    result["free_bytes"] = int(columns[4]) * 1024
                except ValueError:
                    pass
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        usage = None
    if usage is not None:
        if not isinstance(result["total_bytes"], int):
            result["total_bytes"] = usage.total
        if not isinstance(result["free_bytes"], int):
            result["free_bytes"] = usage.free
    return result


def host_metadata(path: Path | None = None) -> dict[str, object]:
    """Host metadata for the report. Unknown values are null, never zero."""
    env = environment()
    runtime_version = env.get("docker_server")
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpu_model": _cpu_model(),
        "cpu_cores": os.cpu_count(),
        "kernel": platform.release(),
        "memory_bytes": _memory_bytes(),
        "filesystem": _filesystem(path or ROOT),
        "container_runtime": {
            "name": "docker" if runtime_version or shutil.which("docker") else None,
            "version": runtime_version,
        },
    }


def provenance() -> dict[str, object]:
    """Repo commit and image identity for the measured build. Null where unknown."""
    commit = _command_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"])
    status = _command_output(["git", "-C", str(ROOT), "status", "--porcelain"])
    dirty: bool | None = bool(status.strip()) if status is not None else None
    image_ref = os.environ.get("CONAND_IMAGE_REF") or os.environ.get("CONAND_ACCEPTANCE_IMAGE") or None
    image_digest = os.environ.get("CONAND_IMAGE_DIGEST") or None
    if image_digest is None:
        try:
            meta = json.loads(Path("/etc/conand-image.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
        if isinstance(meta, dict):
            for key in ("image_digest", "digest", "base_digest"):
                value = meta.get(key)
                if isinstance(value, str) and value:
                    image_digest = value
                    break
    return {
        "repo_commit": commit,
        "repo_dirty": dirty,
        "image_ref": image_ref,
        "image_digest": image_digest,
    }


def world_snapshot_id(size_mb: int, entropy: str) -> str:
    """Deterministic identity of a synthetic world from its generator parameters."""
    digest = hashlib.sha256(f"synthetic:{size_mb}:{entropy}".encode()).hexdigest()
    return f"synthetic-{digest[:12]}"


def workload_definition(args: argparse.Namespace, phases: list[str]) -> dict[str, object]:
    # The modlock phase writes ``items`` paks of ``len(f"pak-{mod_id}") * 1024``
    # bytes each; the workload record states exactly that.
    mod_bytes = sum(
        len(f"pak-{mod_id}") * 1024 for mod_id in range(100000, 100000 + max(0, args.items))
    )
    return {
        "kind": "synthetic",
        "world_snapshot_id": world_snapshot_id(args.size_mb, args.entropy),
        "world_bytes": args.size_mb * 1024 * 1024,
        "mod_count": args.items,
        "mod_bytes": mod_bytes,
        "player_load": 0,
        "tick_settings": None,
        "phases": list(phases),
        "parameters": {
            "trials": args.trials,
            "size_mb": args.size_mb,
            "items": args.items,
            "entropy": args.entropy,
            "compression_level": args.compression_level,
        },
    }


def feature_flags(args: argparse.Namespace, phases: list[str]) -> dict[str, object]:
    return {
        "cli": {
            "trials": args.trials,
            "size_mb": args.size_mb,
            "items": args.items,
            "entropy": args.entropy,
            "compression_level": args.compression_level,
            "phases": list(phases),
        },
        "env": {name: os.environ[name] for name in _ENV_ALLOWLIST if name in os.environ},
    }


def percentile(samples: list[float], quantile: float) -> float:
    """Linear-interpolated percentile of at least one sample."""
    if not samples:
        raise ValueError("percentile of no samples")
    ordered = sorted(samples)
    rank = (len(ordered) - 1) * quantile
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def phase_command(phase: str, series: str) -> str:
    table = {
        ("backup-create", "value"): "BackupManager.create(reason='manual')",
        ("restore", "value"): "BackupManager.restore(archive.path)",
        ("mod-lock-and-compare", "value"): "modlock.lock_from_generation(generation) + modlock.compare(lock, generation)",
        ("worker-responsiveness", "submit_ms"): "BackgroundWorker.submit(kind='bench', job)",
        ("worker-responsiveness", "poll_ms"): "BackgroundWorker.poll()",
        ("worker-responsiveness", "job_seconds"): "BackgroundWorker job: time.sleep(0.25)",
    }
    if (phase, series) in table:
        return table[(phase, series)]
    if phase == "backup-compression" and series.startswith("level"):
        return f"BackupManager.create(reason='manual') at gzip {series}"
    return phase


def phase_series(phase: dict[str, object]) -> list[tuple[str, str, list[float]]]:
    """Extract (series name, unit, raw samples) from a phase record."""
    name = str(phase.get("phase") or "")
    units = phase.get("units") if isinstance(phase.get("units"), dict) else {}
    default_unit = str(phase.get("unit") or "")
    series: list[tuple[str, str, list[float]]] = []

    def add(series_name: str, raw: object) -> None:
        if isinstance(raw, list):
            unit = str(units.get(series_name) or default_unit)
            series.append((series_name, unit, [float(value) for value in raw]))

    add("value", phase.get("samples_raw"))
    for key, value in phase.items():
        if key.startswith("samples_raw_") and isinstance(value, list):
            add(key[len("samples_raw_") :], value)
    levels = phase.get("levels")
    if isinstance(levels, list):
        for row in levels:
            if isinstance(row, dict):
                add(f"level{row.get('level')}", row.get("samples_raw"))
    if not series and name:
        series.append((name, default_unit, []))
    return series


def summary_stats(
    phase: str,
    series: str,
    samples: list[float],
    *,
    unit: str = "",
    direction: str = "lower-is-better",
) -> dict[str, object]:
    """Median/dispersion for one series. p95/p99 only when the sample count justifies them."""
    entry: dict[str, object] = {
        "phase": phase,
        "series": series,
        "unit": unit,
        "direction": direction,
        "repetitions": len(samples),
        "median": None,
        "min": None,
        "max": None,
        "stdev": None,
        "samples_raw": [round(value, 4) for value in samples],
        "command": phase_command(phase, series),
    }
    if samples:
        entry["median"] = round(statistics.median(samples), 4)
        entry["min"] = round(min(samples), 4)
        entry["max"] = round(max(samples), 4)
        if len(samples) >= 2:
            entry["stdev"] = round(statistics.stdev(samples), 4)
    if len(samples) >= P95_MIN_SAMPLES:
        entry["p95"] = round(percentile(samples, 0.95), 4)
    if len(samples) >= P99_MIN_SAMPLES:
        entry["p99"] = round(percentile(samples, 0.99), 4)
    return entry


def _series_key(entry: dict[str, object]) -> tuple[str, str]:
    return (str(entry.get("phase") or ""), str(entry.get("series") or ""))


def _dispersion(entry: dict[str, object]) -> float:
    """Relative standard error of the median: how uncertain the compared median is."""
    median = entry.get("median")
    stdev = entry.get("stdev")
    repetitions = int(entry.get("repetitions") or 0)
    if not isinstance(median, (int, float)) or not isinstance(stdev, (int, float)) or median == 0 or repetitions < 1:
        return 0.0
    return min(0.5, abs(float(stdev)) / (math.sqrt(repetitions) * abs(float(median))))


def compare_series(baseline_entry: dict[str, object], candidate_entry: dict[str, object]) -> dict[str, object]:
    """Verdict for one (phase, series) pair. Both directions supported."""
    phase, series = _series_key(candidate_entry)
    row: dict[str, object] = {
        "phase": phase,
        "series": series,
        "verdict": "insufficient-data",
        "baseline_median": baseline_entry.get("median"),
        "candidate_median": candidate_entry.get("median"),
        "relative_delta": None,
        "reason": None,
    }
    base_n = int(baseline_entry.get("repetitions") or 0)
    cand_n = int(candidate_entry.get("repetitions") or 0)
    if base_n < MIN_COMPARABLE_SAMPLES or cand_n < MIN_COMPARABLE_SAMPLES:
        row["reason"] = (
            f"needs >= {MIN_COMPARABLE_SAMPLES} samples on both sides (baseline {base_n}, candidate {cand_n})"
        )
        return row
    base_median = baseline_entry.get("median")
    candidate_median = candidate_entry.get("median")
    if not isinstance(base_median, (int, float)) or not isinstance(candidate_median, (int, float)) or base_median == 0:
        row["reason"] = "median missing or zero"
        return row
    delta = (float(candidate_median) - float(base_median)) / float(base_median)
    if str(candidate_entry.get("direction") or "lower-is-better") == "higher-is-better":
        delta = -delta
    margin = max(VERDICT_MARGIN, max(_dispersion(baseline_entry), _dispersion(candidate_entry)))
    row["relative_delta"] = round(delta, 4)
    row["reason"] = f"margin {round(margin, 4)}"
    if delta < -margin:
        row["verdict"] = "better"
    elif delta > margin:
        row["verdict"] = "worse"
    else:
        row["verdict"] = "same"
    return row


def verdict_for(
    baseline: dict[str, object] | None,
    candidate: dict[str, object],
    baseline_name: str | None = None,
) -> dict[str, object]:
    """Overall comparison verdict against a named baseline report."""
    if baseline is None:
        return {
            "baseline": None,
            "verdict": "insufficient-data",
            "phases": [],
            "notes": ["no baseline report supplied"],
        }
    base_map = {
        _series_key(entry): entry
        for entry in baseline.get("summary", [])
        if isinstance(entry, dict)
    }
    rows: list[dict[str, object]] = []
    for entry in candidate.get("summary", []):
        if not isinstance(entry, dict):
            continue
        key = _series_key(entry)
        counterpart = base_map.get(key)
        if counterpart is None:
            rows.append(
                {
                    "phase": key[0],
                    "series": key[1],
                    "verdict": "insufficient-data",
                    "baseline_median": None,
                    "candidate_median": entry.get("median"),
                    "relative_delta": None,
                    "reason": "series absent in baseline",
                }
            )
            continue
        rows.append(compare_series(counterpart, entry))
    decided = [row for row in rows if row["verdict"] in ("better", "same", "worse")]
    if not decided:
        overall = "insufficient-data"
    elif any(row["verdict"] == "worse" for row in decided):
        overall = "worse"
    elif any(row["verdict"] == "better" for row in decided):
        overall = "better"
    else:
        overall = "same"
    return {
        "baseline": {
            "name": baseline_name or baseline.get("label") or baseline.get("report_id"),
            "report_id": baseline.get("report_id"),
            "generated_at": baseline.get("generated_at"),
        },
        "verdict": overall,
        "phases": rows,
        "notes": [],
    }


def build_report(
    *,
    results: list[dict[str, object]],
    started_at: float,
    argv: list[str],
    args: argparse.Namespace,
    phases: list[str],
    baseline: dict[str, object] | None = None,
    baseline_name: str | None = None,
) -> dict[str, object]:
    """Assemble the tools/bench-schema.json report from raw phase records."""
    trials: list[dict[str, object]] = []
    summary: list[dict[str, object]] = []
    for phase in results:
        name = str(phase.get("phase") or "")
        for series_name, unit, samples in phase_series(phase):
            entry = summary_stats(name, series_name, samples, unit=unit)
            summary.append(entry)
            for index, value in enumerate(samples):
                trials.append(
                    {
                        "phase": name,
                        "series": series_name,
                        "trial": index,
                        "value": round(value, 4),
                        "unit": unit,
                        "command": entry["command"],
                    }
                )
    generated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started_at))
    identity = provenance()
    commit = identity.get("repo_commit")
    return {
        "report_schema": REPORT_SCHEMA,
        "report_id": f"{args.label}-{generated_at.replace('-', '').replace(':', '')}-{str(commit)[:12] if commit else 'no-commit'}",
        "label": args.label,
        "generated_at": generated_at,
        "duration_seconds": round(time.time() - started_at, 2),
        "tool": {
            "name": "tools/bench.py",
            "report_schema": REPORT_SCHEMA,
            "command": ["tools/bench.py", *argv],
        },
        "provenance": identity,
        "host": host_metadata(),
        "workload": workload_definition(args, phases),
        "feature_flags": feature_flags(args, phases),
        "cache_state": args.cache_state,
        "trials": trials,
        "summary": summary,
        "comparison": verdict_for(baseline, {"summary": summary}, baseline_name=baseline_name),
        "scope": "synthetic runtime work only; no game, Wine or client measurement",
    }


def validate_report(report: object) -> list[str]:
    """Tiny self-check for a report; returns problems, empty list means valid."""
    if not isinstance(report, dict):
        return ["report is not an object"]
    problems: list[str] = [f"missing required key: {key}" for key in REPORT_REQUIRED if key not in report]
    if problems:
        return problems
    if report.get("report_schema") != REPORT_SCHEMA:
        problems.append(f"report_schema must be {REPORT_SCHEMA}")
    if not isinstance(report.get("generated_at"), str) or not report["generated_at"]:
        problems.append("generated_at must be a non-empty string")
    tool = report.get("tool")
    if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
        problems.append("tool.name must be a string")
    elif not (
        isinstance(tool.get("command"), list) and all(isinstance(item, str) for item in tool["command"])
    ):
        problems.append("tool.command must be a list of strings")
    identity = report.get("provenance")
    if not isinstance(identity, dict):
        problems.append("provenance must be an object")
    else:
        for key in ("repo_commit", "repo_dirty", "image_ref", "image_digest"):
            if key not in identity:
                problems.append(f"provenance missing {key}")
    host = report.get("host")
    if not isinstance(host, dict):
        problems.append("host must be an object")
    else:
        for key in (
            "platform",
            "machine",
            "python",
            "cpu_model",
            "cpu_cores",
            "kernel",
            "memory_bytes",
            "filesystem",
            "container_runtime",
        ):
            if key not in host:
                problems.append(f"host missing {key}")
        filesystem = host.get("filesystem")
        if not isinstance(filesystem, dict) or not {
            "type",
            "total_bytes",
            "free_bytes",
        } <= set(filesystem):
            problems.append("host.filesystem must carry type/total_bytes/free_bytes")
        runtime = host.get("container_runtime")
        if not isinstance(runtime, dict) or not {"name", "version"} <= set(runtime):
            problems.append("host.container_runtime must carry name/version")
    workload = report.get("workload")
    if not isinstance(workload, dict):
        problems.append("workload must be an object")
    else:
        for key in (
            "kind",
            "world_snapshot_id",
            "world_bytes",
            "mod_count",
            "mod_bytes",
            "player_load",
            "tick_settings",
            "phases",
            "parameters",
        ):
            if key not in workload:
                problems.append(f"workload missing {key}")
        if workload.get("kind") != "synthetic":
            problems.append("workload.kind must be 'synthetic'")
    flags = report.get("feature_flags")
    if not isinstance(flags, dict) or not {"cli", "env"} <= set(flags):
        problems.append("feature_flags must carry cli/env")
    if report.get("cache_state") not in CACHE_STATES:
        problems.append(f"cache_state must be one of {CACHE_STATES}")
    trials = report.get("trials")
    if not isinstance(trials, list):
        problems.append("trials must be a list")
        trials = []
    for index, trial in enumerate(trials):
        if not isinstance(trial, dict) or not {
            "phase",
            "series",
            "trial",
            "value",
            "unit",
            "command",
        } <= set(trial):
            problems.append(f"trials[{index}] is missing required keys")
    summary = report.get("summary")
    if not isinstance(summary, list):
        problems.append("summary must be a list")
        summary = []
    repetitions_total = 0
    for index, entry in enumerate(summary):
        where = f"summary[{index}]"
        if not isinstance(entry, dict):
            problems.append(f"{where} must be an object")
            continue
        for key in (
            "phase",
            "series",
            "unit",
            "direction",
            "repetitions",
            "median",
            "min",
            "max",
            "stdev",
            "samples_raw",
            "command",
        ):
            if key not in entry:
                problems.append(f"{where} missing {key}")
        repetitions = entry.get("repetitions")
        raw = entry.get("samples_raw")
        if not isinstance(repetitions, int) or repetitions < 0:
            problems.append(f"{where} repetitions must be a non-negative integer")
            continue
        repetitions_total += repetitions
        if not isinstance(raw, list) or len(raw) != repetitions:
            problems.append(f"{where} samples_raw length must equal repetitions")
        if entry.get("direction") not in ("lower-is-better", "higher-is-better"):
            problems.append(f"{where} direction is invalid")
        median, low, high, stdev = (
            entry.get("median"),
            entry.get("min"),
            entry.get("max"),
            entry.get("stdev"),
        )
        if repetitions == 0 and (median is not None or low is not None or high is not None):
            problems.append(f"{where} must report null stats for zero samples")
        if (
            isinstance(median, (int, float))
            and isinstance(low, (int, float))
            and isinstance(high, (int, float))
            and not low <= median <= high
        ):
            problems.append(f"{where} median outside [min, max]")
        if (stdev is None) != (repetitions < 2):
            problems.append(f"{where} stdev must be null exactly below 2 repetitions")
        if "p95" in entry and repetitions < P95_MIN_SAMPLES:
            problems.append(f"{where} p95 present below {P95_MIN_SAMPLES} repetitions")
        if "p99" in entry and repetitions < P99_MIN_SAMPLES:
            problems.append(f"{where} p99 present below {P99_MIN_SAMPLES} repetitions")
    if len(trials) != repetitions_total:
        problems.append("trials count must equal the sum of summary repetitions")
    comparison = report.get("comparison")
    if not isinstance(comparison, dict) or not {"baseline", "verdict", "phases", "notes"} <= set(comparison):
        problems.append("comparison must carry baseline/verdict/phases/notes")
    else:
        verdict = comparison.get("verdict")
        if verdict not in VERDICTS:
            problems.append(f"comparison.verdict must be one of {VERDICTS}")
        baseline_entry = comparison.get("baseline")
        if verdict in ("better", "same", "worse"):
            if not isinstance(baseline_entry, dict) or not baseline_entry.get("name"):
                problems.append("a decided verdict needs a named baseline")
            decided = [
                row
                for row in comparison.get("phases", [])
                if isinstance(row, dict) and row.get("verdict") in ("better", "same", "worse")
            ]
            if not decided:
                problems.append("a decided verdict needs at least one decided phase")
        for index, row in enumerate(comparison.get("phases", [])):
            if not isinstance(row, dict) or row.get("verdict") not in VERDICTS:
                problems.append(f"comparison.phases[{index}] has an invalid verdict")
    return problems


def load_baseline(path: Path) -> dict[str, object]:
    """Read a baseline report: either a full bench payload or a bare report."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(doc, dict) and isinstance(doc.get("report"), dict):
        return doc["report"]
    if isinstance(doc, dict):
        return doc
    raise ValueError(f"{path} is not a benchmark report")


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:]) if argv is None else list(argv)
    parser = argparse.ArgumentParser(description="Synthetic runtime benchmarks")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--size-mb", type=int, default=64)
    parser.add_argument("--items", type=int, default=40, help="synthetic mod paks for the lock phase")
    parser.add_argument(
        "--phase",
        action="append",
        choices=["backup", "restore", "modlock", "compression", "worker"],
        help="repeatable; default is all phases",
    )
    parser.add_argument("--entropy", choices=["compressible", "mixed"], default="mixed")
    parser.add_argument("--compression-level", type=int, choices=range(1, 10), default=9)
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--baseline", type=Path, help="a previous bench JSON to compare against")
    parser.add_argument("--baseline-name", default=None, help="name for the baseline in the comparison")
    parser.add_argument("--cache-state", choices=list(CACHE_STATES), default="unknown")
    parser.add_argument("--label", default="candidate", help="label recorded in the report")
    parser.add_argument(
        "--validate-report",
        type=Path,
        metavar="JSON",
        help="validate a bench report against the schema self-check and exit (0 valid, 1 invalid)",
    )
    args = parser.parse_args(argv)
    if args.validate_report is not None:
        try:
            doc = json.loads(args.validate_report.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            sys.stderr.write(f"bench: cannot read report: {error}\n")
            return 1
        report = doc.get("report", doc) if isinstance(doc, dict) else doc
        problems = validate_report(report)
        for problem in problems:
            sys.stderr.write(f"bench: {problem}\n")
        return 1 if problems else 0
    phases = args.phase or ["backup", "restore", "modlock", "compression", "worker"]
    started = time.time()
    with tempfile.TemporaryDirectory(prefix="conand-bench-") as temporary:
        base = Path(temporary)
        results = []
        if "backup" in phases:
            results.append(
                phase_backup(
                    base,
                    trials=args.trials,
                    size_mb=args.size_mb,
                    level=args.compression_level,
                    entropy=args.entropy,
                )
            )
        if "restore" in phases:
            results.append(phase_restore(base, trials=args.trials, size_mb=args.size_mb))
        if "modlock" in phases:
            results.append(phase_modlock(base, trials=max(3, args.trials), items=args.items))
        if "compression" in phases:
            results.append(
                phase_compression(base, trials=max(2, args.trials), size_mb=args.size_mb, entropy=args.entropy)
            )
        if "worker" in phases:
            results.append(phase_worker(base, trials=max(3, args.trials)))
    baseline = load_baseline(args.baseline) if args.baseline is not None else None
    report = build_report(
        results=results,
        started_at=started,
        argv=raw_argv,
        args=args,
        phases=phases,
        baseline=baseline,
        baseline_name=args.baseline_name,
    )
    payload = {
        "schema": SCHEMA,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "duration_seconds": round(time.time() - started, 2),
        "environment": environment(),
        "phases": results,
        "scope": "synthetic runtime work only; no game, Wine or client measurement",
        "report": report,
    }
    body = json.dumps(payload, indent=2) + "\n"
    if args.json_out:
        args.json_out.write_text(body, encoding="utf-8")
    sys.stdout.write(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
