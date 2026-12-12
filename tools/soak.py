#!/usr/bin/env python3
"""Long-duration soak sampler for an authorised, disposable stack.

The harness never starts, stops or reconfigures anything. It polls an existing
stack and appends one JSON line per sample, so a 24 h or 72 h run can be
inspected afterwards and summarised without trusting memory.

    tools/soak.py --duration-hours 24 --interval 60 --out soak.jsonl
    tools/soak.py --summarise soak.jsonl

Default poll command: ``docker compose exec -T conan conand status --json``.
Run it from the directory that owns the compose file, or override
``--status-cmd``. Readiness is the runtime's own A2S health, not process
liveness.
"""

from __future__ import annotations

import argparse
import json
import shlex
import statistics
import subprocess
import sys
import time
from pathlib import Path

SCHEMA = 1
DEFAULT_STATUS = "docker compose exec -T conan conand status --json"


def sample(status_cmd: str, sample_cmd: str | None, timeout: float) -> dict[str, object]:
    record: dict[str, object] = {"schema": SCHEMA, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        completed = subprocess.run(
            shlex.split(status_cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        record["error"] = f"{type(error).__name__}: {error}"
        return record
    if completed.returncode != 0:
        record["error"] = f"status exited {completed.returncode}: {completed.stderr.strip()[:200]}"
        return record
    try:
        record["status"] = json.loads(completed.stdout)
    except ValueError:
        record["error"] = "status did not return JSON"
        return record
    if sample_cmd:
        try:
            extra = subprocess.run(
                shlex.split(sample_cmd),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if extra.returncode == 0 and extra.stdout.strip():
                record["sample"] = json.loads(extra.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            record["sample_error"] = f"{type(error).__name__}: {error}"
    return record


def summarize(records: list[dict[str, object]]) -> dict[str, object]:
    states: dict[str, int] = {}
    players: list[int] = []
    errors = 0
    ready = 0
    for record in records:
        if record.get("error"):
            errors += 1
            continue
        status = record.get("status") or {}
        if not isinstance(status, dict):
            errors += 1
            continue
        state = str(status.get("state") or "unknown")
        states[state] = states.get(state, 0) + 1
        if state == "ready":
            ready += 1
        value = status.get("players")
        if isinstance(value, int):
            players.append(value)
    total = len(records)
    return {
        "samples": total,
        "errors": errors,
        "states": states,
        "ready_fraction": round(ready / total, 4) if total else 0.0,
        "players": {
            "median": statistics.median(players) if players else None,
            "max": max(players) if players else None,
            "min": min(players) if players else None,
        },
    }


def _load(path: Path) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Soak sampler for a disposable Legacy stack")
    parser.add_argument("--status-cmd", default=DEFAULT_STATUS)
    parser.add_argument("--sample-cmd", help="optional command that prints one JSON object")
    parser.add_argument("--duration-hours", type=float, default=24.0)
    parser.add_argument("--interval", type=float, default=60.0)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--out", type=Path, default=Path("soak.jsonl"))
    parser.add_argument("--summarise", type=Path, metavar="JSONL", help="summarise an existing run and exit")
    parser.add_argument("--require-ready", type=float, default=None, help="exit 1 below this ready fraction")
    args = parser.parse_args(argv)

    if args.summarise:
        summary = summarize(_load(args.summarise))
        print(json.dumps(summary, indent=2))
        if args.require_ready is not None and summary["ready_fraction"] < args.require_ready:
            return 1
        return 0

    deadline = time.monotonic() + args.duration_hours * 3600
    args.out.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with args.out.open("a", encoding="utf-8") as sink:
        while time.monotonic() < deadline:
            record = sample(args.status_cmd, args.sample_cmd, args.timeout)
            sink.write(json.dumps(record, sort_keys=True) + "\n")
            sink.flush()
            count += 1
            sys.stderr.write(
                f"soak: {count} sample(s), state={(record.get('status') or {}).get('state') or record.get('error')}\n"
            )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(args.interval, remaining))
    summary = summarize(_load(args.out))
    print(json.dumps(summary, indent=2))
    if args.require_ready is not None and summary["ready_fraction"] < args.require_ready:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
