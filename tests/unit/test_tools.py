"""The measurement harnesses: statistics and summaries only, no real runs."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"tools_{name}", ROOT / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bench_stats_report_median_and_range() -> None:
    bench = _load("bench")
    assert bench.stats([]) == {"samples": 0, "median": None, "min": None, "max": None}
    result = bench.stats([1.0, 3.0, 2.0])
    assert result["samples"] == 3
    assert result["median"] == 2.0
    assert result["min"] == 1.0 and result["max"] == 3.0


def test_bench_environment_is_labelled_synthetic() -> None:
    bench = _load("bench")
    env = bench.environment()
    assert env["machine"] and env["python"]
    assert bench.SCHEMA == 1


def test_soak_summary_counts_readiness_and_players() -> None:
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
