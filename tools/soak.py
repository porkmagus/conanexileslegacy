#!/usr/bin/env python3
"""Long-duration soak sampler for an authorised, disposable stack.

The harness never starts, stops or reconfigures anything. It polls an existing
stack and appends one JSON line per sample, so a 24 h or 72 h run can be
inspected afterwards and summarised without trusting memory.

    tools/soak.py --duration-hours 24 --interval 60 --out soak.jsonl
    tools/soak.py --summarise soak.jsonl
    tools/soak.py --summarise soak.jsonl --plan soak-plan.json --report-out soak-report.json

Default poll command: ``docker compose exec -T conan conand status --json``.
Run it from the directory that owns the compose file, or override
``--status-cmd``. Readiness is the runtime's own A2S health, not process
liveness.

Planned-maintenance windows are declared up front in a plan JSON (``--plan``)
and reported as two ready fractions: including and excluding those windows.
Restart/backup/teardown outcomes are recorded as event records
(``--record-event``) and summarised with crash counts, peak/trend memory and
the observed duration. ``--teardown-cmd`` tears the stack down at the end and a
failed teardown fails the run (exit 2).

For a 24 h minimum / 72 h preferred owner runbook against the disposable
acceptance stack, ``--emit-runbook DIR`` writes an executable soak-runbook.sh
plus a soak-plan.json to edit before the run.

Exit codes: 0 ok; 1 below --require-ready; 2 broken teardown; 3 invalid plan or
input (note: argparse itself also uses 2 for usage errors).
"""

from __future__ import annotations

import argparse
import datetime
import itertools
import json
import shlex
import statistics
import subprocess
import sys
import time
from pathlib import Path

SCHEMA = 1
REPORT_SCHEMA = 2
DEFAULT_STATUS = "docker compose exec -T conan conand status --json"

EXIT_OK = 0
EXIT_NOT_READY = 1
EXIT_BROKEN_TEARDOWN = 2
EXIT_BAD_INPUT = 3

CYCLE_KINDS = ("restart", "backup")

PLAN_TEMPLATE = """\
{
  "schema": 1,
  "min_duration_hours": 24,
  "preferred_duration_hours": 72,
  "planned_maintenance": [
    {
      "start": "2099-01-01T03:00:00Z",
      "end": "2099-01-01T04:00:00Z",
      "reason": "planned restart-cycle window; edit to the real timestamps before the run"
    }
  ],
  "cycles": [
    {"kind": "backup", "every_hours": 12},
    {"kind": "restart", "every_hours": 24}
  ]
}
"""

RUNBOOK_TEMPLATE = """\
#!/usr/bin/env bash
# Owner runbook: 24 h minimum / 72 h preferred soak of the disposable
# acceptance stack (docs/development/acceptance/compose.yml).
#
# Planned-maintenance windows, the minimum duration and the restart/backup
# cycles are declared up front in soak-plan.json. Edit that file BEFORE the
# run: the sampler refuses to start below the declared minimum and reports
# readiness both including and excluding the declared windows.
#
# Usage:
#   REPO=/path/to/conanexileslegacy ADMIN_PASSWORD=... SOAK_DURATION_HOURS=72 \\
#     ./soak-runbook.sh
#
# Never point this at production volumes, and never run it on a host you have
# not been authorised to disrupt. It uses the acceptance project name, its own
# volumes and non-default ports only.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${REPO:?Set REPO to a checkout of porkmagus/conanexileslegacy}"
ACCEPTANCE="$REPO/docs/development/acceptance"
COMPOSE=(docker compose -f compose.yml)
SOAK="${SOAK:-$REPO/tools/soak.py}"
PLAN="${PLAN:-$HERE/soak-plan.json}"
OUT="${OUT:-$HERE/soak.jsonl}"
REPORT="${REPORT:-$HERE/soak-report.json}"
DURATION_HOURS="${SOAK_DURATION_HOURS:-72}"
BACKUP_EVERY_HOURS="${BACKUP_EVERY_HOURS:-12}"
RESTART_EVERY_HOURS="${RESTART_EVERY_HOURS:-24}"
MIN_HOURS=24

if [ "$DURATION_HOURS" -lt "$MIN_HOURS" ]; then
  echo "soak: refusing a run shorter than the declared ${MIN_HOURS} h minimum" >&2
  exit 3
fi

cd "$ACCEPTANCE"

echo "soak: starting the disposable acceptance stack"
ADMIN_PASSWORD="${ADMIN_PASSWORD:?Set ADMIN_PASSWORD for the acceptance stack}" \\
  "${COMPOSE[@]}" up -d

echo "soak: waiting for health"
for _ in $(seq 1 120); do
  if "${COMPOSE[@]}" exec -T conan conand healthcheck >/dev/null 2>&1; then
    break
  fi
  sleep 30
done

# Scheduled cycles; every outcome is recorded as an event record so the soak
# report can show restart/backup results.
(
  while true; do
    sleep "$((BACKUP_EVERY_HOURS * 3600))"
    if "${COMPOSE[@]}" exec -T conan conand backup --reason soak; then
      python3 "$SOAK" --out "$OUT" --record-event backup --event-result ok
    else
      python3 "$SOAK" --out "$OUT" --record-event backup --event-result failed
    fi
  done
) &
CYCLE_PID=$!
(
  while true; do
    sleep "$((RESTART_EVERY_HOURS * 3600))"
    if "${COMPOSE[@]}" exec -T conan conand maintenance request --reason "soak cycle"; then
      python3 "$SOAK" --out "$OUT" --record-event restart --event-result ok
    else
      python3 "$SOAK" --out "$OUT" --record-event restart --event-result failed
    fi
  done
) &
RESTART_PID=$!

set +e
python3 "$SOAK" \\
  --duration-hours "$DURATION_HOURS" \\
  --interval 60 \\
  --plan "$PLAN" \\
  --out "$OUT" \\
  --report-out "$REPORT" \\
  --teardown-cmd "docker compose -f compose.yml down" \\
  --require-ready 0.95
STATUS=$?
set -e

kill "$CYCLE_PID" "$RESTART_PID" 2>/dev/null || true
echo "soak: run finished with status $STATUS; report at $REPORT"
exit "$STATUS"
"""


# --------------------------------------------------------------------------
# time and record helpers
# --------------------------------------------------------------------------

def iso_utc(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def parse_time(value: object) -> float | None:
    """Parse an ISO-8601 timestamp (Z or offset) to epoch seconds."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return parsed.timestamp()


def is_event(record: dict[str, object]) -> bool:
    return isinstance(record.get("event"), str)


def event_record(kind: str, result: str, *, detail: str | None = None, exit_code: int | None = None) -> dict[str, object]:
    return {
        "schema": SCHEMA,
        "at": iso_utc(time.time()),
        "event": kind,
        "result": result,
        "detail": detail,
        "exit_code": exit_code,
    }


def load_plan(path: Path) -> dict[str, object]:
    """Read and validate a soak plan. Raises ValueError on a bad plan."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"cannot read plan {path}: {error}") from None
    if not isinstance(data, dict):
        raise ValueError("plan must be a JSON object")
    windows: list[dict[str, object]] = []
    raw_windows = data.get("planned_maintenance") or []
    if not isinstance(raw_windows, list):
        raise ValueError("planned_maintenance must be a list")
    for index, window in enumerate(raw_windows):
        if not isinstance(window, dict):
            raise ValueError(f"planned_maintenance[{index}] must be an object")
        start = parse_time(window.get("start"))
        end = parse_time(window.get("end"))
        if start is None or end is None:
            raise ValueError(f"planned_maintenance[{index}] needs ISO-8601 start and end")
        if end < start:
            raise ValueError(f"planned_maintenance[{index}] ends before it starts")
        windows.append(
            {
                "start": window.get("start"),
                "end": window.get("end"),
                "start_epoch": start,
                "end_epoch": end,
                "reason": str(window.get("reason") or ""),
            }
        )
    minimum = data.get("min_duration_hours", 24)
    preferred = data.get("preferred_duration_hours", 72)
    if not isinstance(minimum, (int, float)) or minimum <= 0:
        raise ValueError("min_duration_hours must be a positive number")
    if not isinstance(preferred, (int, float)) or preferred <= 0:
        raise ValueError("preferred_duration_hours must be a positive number")
    cycles = data.get("cycles") or []
    if not isinstance(cycles, list):
        raise ValueError("cycles must be a list")
    return {
        "min_duration_hours": float(minimum),
        "preferred_duration_hours": float(preferred),
        "planned_maintenance": windows,
        "cycles": cycles,
    }


def _window_bounds(window: dict[str, object]) -> tuple[float | None, float | None]:
    start = window.get("start_epoch")
    end = window.get("end_epoch")
    if not isinstance(start, (int, float)):
        start = parse_time(window.get("start"))
    if not isinstance(end, (int, float)):
        end = parse_time(window.get("end"))
    return start, end


def in_window(epoch: float, windows: list[dict[str, object]]) -> bool:
    for window in windows:
        start, end = _window_bounds(window)
        if start is not None and end is not None and start <= epoch <= end:
            return True
    return False


def _extract_rss(record: dict[str, object]) -> int | None:
    """Pull a process RSS in bytes out of a sample record, if it carries one."""
    for container in (record.get("status"), record.get("sample")):
        if not isinstance(container, dict):
            continue
        for key in ("rss_bytes", "memory_rss_bytes"):
            value = container.get(key)
            if isinstance(value, int):
                return value
        for nest_key in ("process", "memory"):
            nested = container.get(nest_key)
            if isinstance(nested, dict):
                for key in ("rss_bytes", "memory_rss_bytes"):
                    value = nested.get(key)
                    if isinstance(value, int):
                        return value
    return None


# --------------------------------------------------------------------------
# sampling (unchanged behaviour)
# --------------------------------------------------------------------------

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


# --------------------------------------------------------------------------
# summarising
# --------------------------------------------------------------------------

def _crash_summary(values: list[int], events: list[dict[str, object]]) -> dict[str, object]:
    increases = sum(max(0, after - before) for before, after in itertools.pairwise(values))
    return {
        "total": values[-1] if values else None,
        "increases": increases,
        "event_records": sum(1 for event in events if event.get("event") == "crash"),
        "samples_with_counter": len(values),
    }


def _memory_summary(points: list[tuple[float, int]]) -> dict[str, object]:
    if not points:
        return {"peak_rss_bytes": None, "last_rss_bytes": None, "trend_bytes_per_hour": None, "samples": 0}
    trend: float | None = None
    if len(points) >= 2 and len({at for at, _ in points}) >= 2:
        xs = [(at - points[0][0]) / 3600.0 for at, _ in points]
        ys = [float(rss) for _, rss in points]
        mean_x = sum(xs) / len(xs)
        mean_y = sum(ys) / len(ys)
        denominator = sum((x - mean_x) ** 2 for x in xs)
        if denominator > 0:
            trend = round(
                sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / denominator,
                1,
            )
    return {
        "peak_rss_bytes": max(rss for _, rss in points),
        "last_rss_bytes": points[-1][1],
        "trend_bytes_per_hour": trend,
        "samples": len(points),
    }


def _cycle_summary(events: list[dict[str, object]]) -> dict[str, object]:
    buckets: dict[str, dict[str, int]] = {
        "restart": {"attempted": 0, "ok": 0, "failed": 0},
        "backup": {"attempted": 0, "ok": 0, "failed": 0},
        "other": {"attempted": 0, "ok": 0, "failed": 0},
    }
    rows: list[dict[str, object]] = []
    for event in events:
        kind = str(event.get("event"))
        rows.append(
            {
                "at": event.get("at"),
                "kind": kind,
                "result": event.get("result"),
                "detail": event.get("detail"),
                "exit_code": event.get("exit_code"),
            }
        )
        if kind in ("teardown", "run-start", "run-end"):
            continue  # bookkeeping, reported separately; never a cycle
        bucket = buckets[kind] if kind in CYCLE_KINDS else buckets["other"]
        bucket["attempted"] += 1
        result = event.get("result")
        if result == "ok":
            bucket["ok"] += 1
        elif result == "failed":
            bucket["failed"] += 1
    return {
        "restart": buckets["restart"],
        "backup": buckets["backup"],
        "other": buckets["other"],
        "events": rows,
    }


def _duration_summary(records: list[dict[str, object]]) -> dict[str, object]:
    epochs = [at for at in (parse_time(record.get("at")) for record in records) if at is not None]
    if not epochs:
        return {"first_at": None, "last_at": None, "observed_seconds": None}
    return {
        "first_at": iso_utc(min(epochs)),
        "last_at": iso_utc(max(epochs)),
        "observed_seconds": round(max(epochs) - min(epochs), 1),
    }


def _teardown_summary(events: list[dict[str, object]]) -> dict[str, object] | None:
    teardowns = [event for event in events if event.get("event") == "teardown"]
    if not teardowns:
        return None
    last = teardowns[-1]
    return {
        "result": last.get("result"),
        "exit_code": last.get("exit_code"),
        "at": last.get("at"),
        "detail": last.get("detail"),
    }


def summarize(records: list[dict[str, object]], plan: dict[str, object] | None = None) -> dict[str, object]:
    """Aggregate sampled records. Legacy keys are unchanged; the rest is additive.

    Event records (anything carrying a string ``event`` key) never count as
    samples. Ready fractions are reported both including and excluding the
    planned-maintenance windows declared in ``plan``; with no plan the two are
    identical.
    """
    windows = list((plan or {}).get("planned_maintenance") or [])
    samples = [record for record in records if not is_event(record)]
    events = [record for record in records if is_event(record)]
    states: dict[str, int] = {}
    players: list[int] = []
    errors = 0
    ready = 0
    ready_out = 0
    total_out = 0
    in_planned = 0
    crash_values: list[int] = []
    rss_points: list[tuple[float, int]] = []
    for record in samples:
        at = parse_time(record.get("at"))
        planned = at is not None and in_window(at, windows)
        if planned:
            in_planned += 1
        else:
            total_out += 1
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
            if not planned:
                ready_out += 1
        value = status.get("players")
        if isinstance(value, int):
            players.append(value)
        crashes = status.get("crashes")
        if isinstance(crashes, int):
            crash_values.append(crashes)
        rss = _extract_rss(record)
        if rss is not None and at is not None:
            rss_points.append((at, rss))
    total = len(samples)
    ready_fraction = round(ready / total, 4) if total else 0.0
    return {
        # legacy shape (unchanged keys)
        "samples": total,
        "errors": errors,
        "states": states,
        "ready_fraction": ready_fraction,
        "players": {
            "median": statistics.median(players) if players else None,
            "max": max(players) if players else None,
            "min": min(players) if players else None,
        },
        # additive
        "ready_fraction_including_planned_downtime": ready_fraction,
        "ready_fraction_excluding_planned_downtime": (
            round(ready_out / total_out, 4) if total_out else None
        ),
        "planned_downtime": {
            "windows": len(windows),
            "samples_in_windows": in_planned,
            "samples_outside_windows": total_out,
        },
        "crashes": _crash_summary(crash_values, events),
        "memory": _memory_summary(rss_points),
        "cycles": _cycle_summary(events),
        "duration": _duration_summary(samples + events),
        "teardown": _teardown_summary(events),
        "event_records": len(events),
    }


def build_report(
    records: list[dict[str, object]],
    plan: dict[str, object] | None = None,
    *,
    planned_seconds: float | None = None,
    teardown: dict[str, object] | None = None,
    unreadable_lines: int = 0,
    command: list[str] | None = None,
) -> dict[str, object]:
    """Machine-readable soak report (REPORT_SCHEMA)."""
    plan = plan or {}
    summary = summarize(records, plan)
    observed = summary["duration"]["observed_seconds"]

    def meets(hours: object) -> bool | None:
        if not isinstance(hours, (int, float)) or observed is None:
            return None
        return observed >= float(hours) * 3600

    if teardown is None:
        teardown = summary.get("teardown")
    return {
        "schema": REPORT_SCHEMA,
        "generated_at": iso_utc(time.time()),
        "command": list(command) if command else None,
        "plan": {
            "min_duration_hours": plan.get("min_duration_hours"),
            "preferred_duration_hours": plan.get("preferred_duration_hours"),
            "planned_maintenance": [
                {"start": window.get("start"), "end": window.get("end"), "reason": window.get("reason")}
                for window in plan.get("planned_maintenance") or []
            ],
            "cycles": plan.get("cycles") or [],
        },
        "run": {
            "planned_seconds": planned_seconds,
            "observed_seconds": observed,
            "meets_minimum": meets(plan.get("min_duration_hours")),
            "meets_preferred": meets(plan.get("preferred_duration_hours")),
        },
        "summary": summary,
        "records": {
            "samples": summary["samples"],
            "events": summary["event_records"],
            "unreadable_lines": unreadable_lines,
        },
        "teardown": teardown,
        "scope": "readiness and resource sampling of one disposable stack; no client, no game logic",
    }


def _load(path: Path) -> tuple[list[dict[str, object]], int]:
    """Load JSONL records. A torn line (interrupted run) is counted, not fatal."""
    records: list[dict[str, object]] = []
    unreadable = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            unreadable += 1
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records, unreadable


def emit_runbook(directory: Path) -> dict[str, Path]:
    """Write the executable owner runbook and the plan template it consumes."""
    directory.mkdir(parents=True, exist_ok=True)
    plan_path = directory / "soak-plan.json"
    runbook_path = directory / "soak-runbook.sh"
    plan_path.write_text(PLAN_TEMPLATE, encoding="utf-8")
    runbook_path.write_text(RUNBOOK_TEMPLATE, encoding="utf-8")
    runbook_path.chmod(0o755)
    return {"plan": plan_path, "runbook": runbook_path}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _write_report(path: Path, report: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _exit_code(summary: dict[str, object], teardown: dict[str, object] | None, require_ready: float | None) -> int:
    if isinstance(teardown, dict) and teardown.get("result") == "failed":
        return EXIT_BROKEN_TEARDOWN
    if require_ready is not None and summary["ready_fraction"] < require_ready:
        return EXIT_NOT_READY
    return EXIT_OK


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
    parser.add_argument(
        "--plan",
        type=Path,
        help="soak plan JSON: planned-maintenance windows and durations, declared up front",
    )
    parser.add_argument("--report-out", type=Path, help="write the machine-readable soak report JSON here")
    parser.add_argument(
        "--teardown-cmd",
        default=None,
        help="command that tears the stack down at the end; a non-zero exit fails the run (exit 2)",
    )
    parser.add_argument(
        "--record-event",
        metavar="KIND",
        help="append one event record (restart/backup/teardown/...) to --out and exit",
    )
    parser.add_argument("--event-result", choices=["ok", "failed"], default="ok")
    parser.add_argument("--event-detail", default=None, help="free-text detail for --record-event")
    parser.add_argument(
        "--emit-runbook",
        type=Path,
        metavar="DIR",
        help="write the executable owner runbook and plan template, then exit",
    )
    args = parser.parse_args(argv)
    command = ["tools/soak.py", *(argv if argv is not None else sys.argv[1:])]

    plan: dict[str, object] | None = None
    if args.plan is not None:
        try:
            plan = load_plan(args.plan)
        except ValueError as error:
            sys.stderr.write(f"soak: {error}\n")
            return EXIT_BAD_INPUT

    if args.emit_runbook is not None:
        written = emit_runbook(args.emit_runbook)
        for kind, path in written.items():
            print(f"{kind}: {path}")
        return EXIT_OK

    if args.record_event is not None:
        record = event_record(args.record_event, args.event_result, detail=args.event_detail)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("a", encoding="utf-8") as sink:
            sink.write(json.dumps(record, sort_keys=True) + "\n")
        print(json.dumps(record, indent=2))
        return EXIT_OK

    if args.summarise:
        records, unreadable = _load(args.summarise)
        report = build_report(
            records,
            plan,
            teardown=None,
            unreadable_lines=unreadable,
            command=command,
        )
        if args.report_out is not None:
            _write_report(args.report_out, report)
        summary = report["summary"]
        print(json.dumps(summary, indent=2))
        return _exit_code(summary, report.get("teardown"), args.require_ready)

    if plan is not None and args.duration_hours < float(plan["min_duration_hours"]):
        sys.stderr.write(
            f"soak: --duration-hours {args.duration_hours} is below the plan's "
            f"minimum of {plan['min_duration_hours']} h\n"
        )
        return EXIT_BAD_INPUT

    deadline = time.monotonic() + args.duration_hours * 3600
    args.out.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with args.out.open("a", encoding="utf-8") as sink:
        sink.write(json.dumps(event_record("run-start", "ok", detail=f"duration_hours={args.duration_hours}"), sort_keys=True) + "\n")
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
    teardown: dict[str, object] | None = None
    if args.teardown_cmd is not None:
        exit_code: int | None = None
        detail: str | None = None
        try:
            completed = subprocess.run(
                shlex.split(args.teardown_cmd),
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )
            exit_code = completed.returncode
            if completed.returncode != 0:
                detail = completed.stderr.strip()[:200] or f"exit {completed.returncode}"
        except (OSError, subprocess.SubprocessError) as error:
            detail = f"{type(error).__name__}: {error}"
        result = "ok" if exit_code == 0 else "failed"
        teardown = event_record("teardown", result, detail=detail, exit_code=exit_code)
        with args.out.open("a", encoding="utf-8") as sink:
            sink.write(json.dumps(teardown, sort_keys=True) + "\n")
    records, unreadable = _load(args.out)
    report = build_report(
        records,
        plan,
        planned_seconds=args.duration_hours * 3600,
        teardown=teardown,
        unreadable_lines=unreadable,
        command=command,
    )
    if args.report_out is not None:
        _write_report(args.report_out, report)
    summary = report["summary"]
    print(json.dumps(summary, indent=2))
    return _exit_code(summary, teardown, args.require_ready)


if __name__ == "__main__":
    raise SystemExit(main())
