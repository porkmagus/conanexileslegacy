"""Soak tool: planned downtime, crashes, memory, cycles, teardown, runbook.

All tests are deterministic: synthetic JSONL records and small subprocess
fixtures only. No soak is ever run and no Docker is touched.
"""

from __future__ import annotations

import importlib.util
import json
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"tools_{name}", ROOT / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sample(at: str, state: str = "ready", **status_extra: object) -> dict[str, object]:
    status: dict[str, object] = {"state": state}
    status.update(status_extra)
    return {"schema": 1, "at": at, "status": status}


def _plan_file(tmp_path: Path, **overrides: object) -> Path:
    plan = {
        "schema": 1,
        "min_duration_hours": 24,
        "preferred_duration_hours": 72,
        "planned_maintenance": [
            {
                "start": "2026-01-01T03:00:00Z",
                "end": "2026-01-01T04:00:00Z",
                "reason": "restart cycle",
            }
        ],
        "cycles": [{"kind": "backup", "every_hours": 12}],
    }
    plan.update(overrides)
    path = tmp_path / "soak-plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# summary shape
# --------------------------------------------------------------------------

def test_summarise_keeps_the_legacy_shape() -> None:
    soak = _load("soak")
    records = [
        {"status": {"state": "ready", "players": 3}},
        {"status": {"state": "ready", "players": 5}},
        {"status": {"state": "starting"}},
        {"error": "boom"},
    ]
    summary = soak.summarize(records)
    assert summary["samples"] == 4
    assert summary["errors"] == 1
    assert summary["states"] == {"ready": 2, "starting": 1}
    assert summary["ready_fraction"] == 0.5
    assert summary["players"] == {"median": 4, "max": 5, "min": 3}
    # with no plan the two readiness views are identical
    assert summary["ready_fraction_including_planned_downtime"] == 0.5
    assert summary["ready_fraction_excluding_planned_downtime"] == 0.5


def test_event_records_never_count_as_samples() -> None:
    soak = _load("soak")
    records = [
        _sample("2026-01-01T00:00:00Z"),
        _sample("2026-01-01T00:01:00Z", "starting"),
        soak.event_record("run-start", "ok"),
        soak.event_record("restart", "ok"),
    ]
    summary = soak.summarize(records)
    assert summary["samples"] == 2
    assert summary["event_records"] == 2
    assert summary["states"] == {"ready": 1, "starting": 1}


def test_ready_fractions_split_planned_downtime(tmp_path: Path) -> None:
    soak = _load("soak")
    plan = soak.load_plan(_plan_file(tmp_path))
    records = [
        _sample("2026-01-01T00:00:00Z"),  # outside: ready
        _sample("2026-01-01T01:00:00Z"),  # outside: ready
        _sample("2026-01-01T03:30:00Z", "starting"),  # inside the window
        _sample("2026-01-01T03:45:00Z"),  # inside the window: ready
    ]
    summary = soak.summarize(records, plan)
    assert summary["ready_fraction_including_planned_downtime"] == 0.75
    assert summary["ready_fraction_excluding_planned_downtime"] == 1.0
    assert summary["planned_downtime"] == {
        "windows": 1,
        "samples_in_windows": 2,
        "samples_outside_windows": 2,
    }
    assert summary["ready_fraction"] == 0.75  # legacy key: everything, unsplit


def test_ready_fraction_excluding_ignores_planned_failures(tmp_path: Path) -> None:
    soak = _load("soak")
    plan = soak.load_plan(_plan_file(tmp_path))
    records = [
        _sample("2026-01-01T00:00:00Z"),
        _sample("2026-01-01T03:10:00Z", "stopped"),  # planned restart window
        _sample("2026-01-01T03:20:00Z", "starting"),  # planned restart window
    ]
    summary = soak.summarize(records, plan)
    assert summary["ready_fraction_including_planned_downtime"] == pytest.approx(0.3333)
    assert summary["ready_fraction_excluding_planned_downtime"] == 1.0


# --------------------------------------------------------------------------
# crashes, memory, cycles, duration
# --------------------------------------------------------------------------

def test_crash_counts_from_the_cumulative_counter() -> None:
    soak = _load("soak")
    records = [
        _sample("2026-01-01T00:00:00Z", crashes=0),
        _sample("2026-01-01T00:01:00Z", crashes=0),
        _sample("2026-01-01T00:02:00Z", crashes=1),
        _sample("2026-01-01T00:03:00Z", crashes=2),
        _sample("2026-01-01T00:04:00Z", crashes=5),
        soak.event_record("crash", "failed"),
    ]
    summary = soak.summarize(records)
    assert summary["crashes"] == {
        "total": 5,
        "increases": 5,
        "event_records": 1,
        "samples_with_counter": 5,
    }


def test_memory_peak_and_trend() -> None:
    soak = _load("soak")
    records = [
        _sample("2026-01-01T00:00:00Z", process={"rss_bytes": 100}),
        _sample("2026-01-01T01:00:00Z", process={"rss_bytes": 300}),
        _sample("2026-01-01T02:00:00Z", process={"rss_bytes": 500}),
    ]
    summary = soak.summarize(records)
    assert summary["memory"] == {
        "peak_rss_bytes": 500,
        "last_rss_bytes": 500,
        "trend_bytes_per_hour": 200.0,
        "samples": 3,
    }


def test_memory_sources_and_unknown_semantics() -> None:
    soak = _load("soak")
    records = [
        {"schema": 1, "at": "2026-01-01T00:00:00Z", "status": {"state": "ready"}, "sample": {"memory_rss_bytes": 42}},
        {"schema": 1, "at": "2026-01-01T00:01:00Z", "status": {"state": "ready"}},
    ]
    summary = soak.summarize(records)
    assert summary["memory"]["peak_rss_bytes"] == 42
    assert summary["memory"]["trend_bytes_per_hour"] is None  # one point: unknown, never 0
    assert summary["memory"]["samples"] == 1
    empty = soak.summarize([_sample("2026-01-01T00:00:00Z")])
    assert empty["memory"]["peak_rss_bytes"] is None


def test_cycle_and_teardown_results_from_events() -> None:
    soak = _load("soak")
    records = [
        _sample("2026-01-01T00:00:00Z"),
        soak.event_record("backup", "ok"),
        soak.event_record("backup", "failed"),
        soak.event_record("restart", "ok"),
        soak.event_record("teardown", "failed", detail="exit 7", exit_code=7),
    ]
    summary = soak.summarize(records)
    assert summary["cycles"]["backup"] == {"attempted": 2, "ok": 1, "failed": 1}
    assert summary["cycles"]["restart"] == {"attempted": 1, "ok": 1, "failed": 0}
    assert summary["cycles"]["other"] == {"attempted": 0, "ok": 0, "failed": 0}
    assert len(summary["cycles"]["events"]) == 4
    assert summary["teardown"] == {
        "result": "failed",
        "exit_code": 7,
        "at": summary["teardown"]["at"],
        "detail": "exit 7",
    }


def test_observed_duration_from_record_timestamps() -> None:
    soak = _load("soak")
    event = {**soak.event_record("restart", "ok"), "at": "2026-01-01T01:00:00Z"}
    records = [
        _sample("2026-01-01T00:00:00Z"),
        _sample("2026-01-01T02:00:00Z"),
        event,
    ]
    summary = soak.summarize(records)
    assert summary["duration"]["first_at"] == "2026-01-01T00:00:00Z"
    assert summary["duration"]["observed_seconds"] == 7200.0


# --------------------------------------------------------------------------
# report shape
# --------------------------------------------------------------------------

def test_report_shape_and_run_gate(tmp_path: Path) -> None:
    soak = _load("soak")
    plan = soak.load_plan(_plan_file(tmp_path))
    records = [
        _sample("2026-01-01T00:00:00Z"),
        _sample("2026-01-02T00:00:00Z"),  # exactly 24 h observed
    ]
    report = soak.build_report(records, plan, planned_seconds=72 * 3600, command=["tools/soak.py", "--plan"])
    assert report["schema"] == soak.REPORT_SCHEMA
    assert report["command"] == ["tools/soak.py", "--plan"]
    assert report["plan"]["min_duration_hours"] == 24.0
    assert report["plan"]["preferred_duration_hours"] == 72.0
    assert len(report["plan"]["planned_maintenance"]) == 1
    assert report["run"]["observed_seconds"] == 86400.0
    assert report["run"]["planned_seconds"] == 259200.0
    assert report["run"]["meets_minimum"] is True
    assert report["run"]["meets_preferred"] is False
    assert report["records"] == {"samples": 2, "events": 0, "unreadable_lines": 0}
    assert report["teardown"] is None
    assert report["summary"]["ready_fraction_including_planned_downtime"] == 1.0


# --------------------------------------------------------------------------
# CLI behaviour
# --------------------------------------------------------------------------

def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text("".join(json.dumps(record, sort_keys=True) + "\n" for record in records), encoding="utf-8")


def test_summarise_writes_report_and_exit_codes(tmp_path: Path) -> None:
    soak = _load("soak")
    jsonl = tmp_path / "soak.jsonl"
    _write_jsonl(
        jsonl,
        [
            _sample("2026-01-01T00:00:00Z"),
            _sample("2026-01-01T00:01:00Z", "starting"),
        ],
    )
    report_out = tmp_path / "soak-report.json"
    assert soak.main(["--summarise", str(jsonl), "--report-out", str(report_out)]) == 0
    report = json.loads(report_out.read_text(encoding="utf-8"))
    assert report["schema"] == soak.REPORT_SCHEMA
    assert report["records"]["samples"] == 2

    assert soak.main(["--summarise", str(jsonl), "--require-ready", "0.9"]) == 1

    # a broken teardown fails the run even when readiness passes
    _write_jsonl(jsonl, [soak.event_record("teardown", "failed", exit_code=7), _sample("2026-01-01T00:00:00Z")])
    assert soak.main(["--summarise", str(jsonl)]) == 2


def test_summarise_tolerates_a_torn_trailing_line(tmp_path: Path) -> None:
    soak = _load("soak")
    jsonl = tmp_path / "soak.jsonl"
    jsonl.write_text(
        json.dumps(_sample("2026-01-01T00:00:00Z"), sort_keys=True) + "\n" + '{"schema": 1, "at": "2026-01-',
        encoding="utf-8",
    )
    report_out = tmp_path / "soak-report.json"
    assert soak.main(["--summarise", str(jsonl), "--report-out", str(report_out)]) == 0
    report = json.loads(report_out.read_text(encoding="utf-8"))
    assert report["records"]["samples"] == 1
    assert report["records"]["unreadable_lines"] == 1


def test_plan_is_validated_and_min_duration_enforced(tmp_path: Path) -> None:
    soak = _load("soak")
    good = _plan_file(tmp_path)
    assert soak.main(["--plan", str(good), "--record-event", "backup", "--out", str(tmp_path / "e.jsonl")]) == 0

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"planned_maintenance": [{"start": "nonsense", "end": "2026-01-01T04:00:00Z"}]}))
    assert soak.main(["--plan", str(bad), "--summarise", str(tmp_path / "e.jsonl")]) == 3

    # live runs below the declared minimum are refused before any sampling
    assert soak.main(["--plan", str(good), "--duration-hours", "1", "--out", str(tmp_path / "x.jsonl")]) == 3


def test_record_event_appends_an_event_record(tmp_path: Path) -> None:
    soak = _load("soak")
    out = tmp_path / "soak.jsonl"
    code = soak.main(
        ["--out", str(out), "--record-event", "backup", "--event-result", "failed", "--event-detail", "disk full"]
    )
    assert code == 0
    records, unreadable = soak._load(out)
    assert unreadable == 0
    assert len(records) == 1
    assert records[0]["event"] == "backup"
    assert records[0]["result"] == "failed"
    assert records[0]["detail"] == "disk full"
    summary = soak.summarize(records)
    assert summary["cycles"]["backup"] == {"attempted": 1, "ok": 0, "failed": 1}


def test_live_run_records_run_start_and_teardown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    soak = _load("soak")
    # zero duration: the loop body never runs, so this exercises the bookkeeping
    # (run-start event, teardown, report) with no sampling and no clock patching
    monkeypatch.setattr(soak, "sample", lambda *args, **kwargs: _sample("2026-01-01T00:00:00Z"))
    out = tmp_path / "soak.jsonl"
    report_out = tmp_path / "soak-report.json"
    code = soak.main(
        [
            "--out",
            str(out),
            "--report-out",
            str(report_out),
            "--duration-hours",
            "0",
            "--teardown-cmd",
            f"{sys.executable} -c 'raise SystemExit(3)'",
        ]
    )
    assert code == 2  # broken teardown wins
    report = json.loads(report_out.read_text(encoding="utf-8"))
    assert report["teardown"]["result"] == "failed"
    assert report["teardown"]["exit_code"] == 3
    records, unreadable = soak._load(out)
    assert unreadable == 0
    kinds = [record.get("event") for record in records if soak.is_event(record)]
    assert kinds == ["run-start", "teardown"]


def test_live_run_teardown_success_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    soak = _load("soak")
    monkeypatch.setattr(soak, "sample", lambda *args, **kwargs: _sample("2026-01-01T00:00:00Z"))
    out = tmp_path / "soak.jsonl"
    report_out = tmp_path / "soak-report.json"
    code = soak.main(
        [
            "--out",
            str(out),
            "--report-out",
            str(report_out),
            "--duration-hours",
            "0",
            "--teardown-cmd",
            f"{sys.executable} -c 'raise SystemExit(0)'",
            "--require-ready",
            "0.0",
        ]
    )
    assert code == 0
    report = json.loads(report_out.read_text(encoding="utf-8"))
    assert report["teardown"]["result"] == "ok"
    assert report["teardown"]["exit_code"] == 0


def test_sample_parses_status_json(tmp_path: Path) -> None:
    soak = _load("soak")
    script = tmp_path / "status.py"
    script.write_text(
        "import json\nprint(json.dumps({'state': 'ready', 'players': 7, 'crashes': 0}))\n",
        encoding="utf-8",
    )
    record = soak.sample(f"{sys.executable} {script}", None, 10.0)
    assert record["status"] == {"state": "ready", "players": 7, "crashes": 0}
    failing = soak.sample(f"{sys.executable} -c 'raise SystemExit(2)'", None, 10.0)
    assert "error" in failing and "exited 2" in str(failing["error"])


# --------------------------------------------------------------------------
# owner runbook
# --------------------------------------------------------------------------

def test_emit_runbook_writes_an_executable_owner_runbook(tmp_path: Path) -> None:
    soak = _load("soak")
    written = soak.emit_runbook(tmp_path / "run")
    runbook = written["runbook"]
    plan_path = written["plan"]
    assert runbook.is_file() and plan_path.is_file()
    mode = runbook.stat().st_mode
    assert mode & stat.S_IXUSR  # executable by its owner
    body = runbook.read_text(encoding="utf-8")
    for needle in (
        "docs/development/acceptance",
        "compose.yml",
        "24",
        "72",
        "soak-plan.json",
        "--record-event",
        "--teardown-cmd",
        "docker compose",
        "down",
        "--report-out",
    ):
        assert needle in body
    assert "down -v" not in body  # volumes stay for post-mortem
    # the plan template is valid and declares the maintenance windows up front
    plan = soak.load_plan(plan_path)
    assert plan["min_duration_hours"] == 24.0
    assert plan["preferred_duration_hours"] == 72.0
    assert len(plan["planned_maintenance"]) == 1
    assert len(plan["cycles"]) == 2
    assert soak.main(["--emit-runbook", str(tmp_path / "again")]) == 0


def test_runbook_refuses_short_runs() -> None:
    soak = _load("soak")
    assert "SOAK_DURATION_HOURS" in soak.RUNBOOK_TEMPLATE
    assert '"$DURATION_HOURS" -lt "$MIN_HOURS"' in soak.RUNBOOK_TEMPLATE
    assert soak.PLAN_TEMPLATE.index("planned_maintenance") < soak.PLAN_TEMPLATE.index("cycles")


def test_unknown_values_are_null_not_zero(tmp_path: Path) -> None:
    soak = _load("soak")
    plan = soak.load_plan(_plan_file(tmp_path))
    summary = soak.summarize([_sample("2026-01-01T03:30:00Z", "starting")], plan)
    # every sample inside planned downtime: the excluding fraction is unknown
    assert summary["ready_fraction_excluding_planned_downtime"] is None
    assert summary["players"]["median"] is None
    assert summary["crashes"]["total"] is None
    assert summary["memory"]["trend_bytes_per_hour"] is None
