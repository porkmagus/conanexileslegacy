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


def _world(paths: Paths, size_mb: int) -> Path:
    paths.saved_dir.mkdir(parents=True, exist_ok=True)
    database = paths.saved_dir / "game.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE IF NOT EXISTS blob (id INTEGER PRIMARY KEY, payload BLOB)")
        row = b"x" * (1024 * 1024)
        for _index in range(size_mb):
            connection.execute("INSERT INTO blob (payload) VALUES (?)", (row,))
        connection.commit()
    finally:
        connection.close()
    return database


def _settings() -> Settings:
    return Settings(admin_password="bench-password-1", backup_enabled=False, backup_retention=50)


def stats(samples: list[float]) -> dict[str, float | int | None]:
    if not samples:
        return {"samples": 0, "median": None, "min": None, "max": None}
    return {
        "samples": len(samples),
        "median": round(statistics.median(samples), 4),
        "min": round(min(samples), 4),
        "max": round(max(samples), 4),
    }


def phase_backup(base: Path, *, trials: int, size_mb: int) -> dict[str, object]:
    paths = _paths(base, "backup-source")
    _world(paths, size_mb)
    manager = BackupManager(_settings(), paths, Logger_)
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
        choices=["backup", "restore", "modlock"],
        help="repeatable; default is all three",
    )
    parser.add_argument("--json-out", type=Path)
    args = parser.parse_args(argv)
    phases = args.phase or ["backup", "restore", "modlock"]
    started = time.time()
    with tempfile.TemporaryDirectory(prefix="conand-bench-") as temporary:
        base = Path(temporary)
        results = []
        if "backup" in phases:
            results.append(phase_backup(base, trials=args.trials, size_mb=args.size_mb))
        if "restore" in phases:
            results.append(phase_restore(base, trials=args.trials, size_mb=args.size_mb))
        if "modlock" in phases:
            results.append(phase_modlock(base, trials=max(3, args.trials), items=args.items))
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
