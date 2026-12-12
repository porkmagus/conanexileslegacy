#!/usr/bin/env python3
"""Synthetic benchmark harness for the runtime's own work.

This measures the parts that are reproducible on any machine: snapshotting a
world database into an archive, restoring it into fresh volumes, and taking and
comparing a mod lock. It deliberately does **not** measure frame rate, Wine
overhead or game load: those need an authorised linux/amd64 host with the real
depot and a client, and are recorded as native gates instead.

Results are JSON: every phase reports each sample plus median/min/max, together
with the machine and tool versions, so two runs can be compared honestly.

    tools/bench.py --trials 3 --size-mb 64 --json-out bench.json
"""

from __future__ import annotations

import argparse
import io
import json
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
        "submit_ms": stats(submit_ms),
        "poll_ms": stats(poll_ms),
        "job_seconds": stats(job_seconds),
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


def main(argv: list[str] | None = None) -> int:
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
    args = parser.parse_args(argv)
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
    payload = {
        "schema": SCHEMA,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "duration_seconds": round(time.time() - started, 2),
        "environment": environment(),
        "phases": results,
        "scope": "synthetic runtime work only; no game, Wine or client measurement",
    }
    body = json.dumps(payload, indent=2) + "\n"
    if args.json_out:
        args.json_out.write_text(body, encoding="utf-8")
    sys.stdout.write(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
