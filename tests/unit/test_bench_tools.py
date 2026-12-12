"""Benchmark report schema, verdict logic and deterministic work counts.

Everything here is synthetic: no timing benchmarks and no real workloads run.
The work-count tests assert exact algorithmic bounds (hashes, staging copies,
directory walks, queue operations) through counting spies, so accidental
O(n^2) or redundant-work regressions fail deterministically in CI.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import shutil
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"tools_{name}", ROOT / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bench_args(**overrides: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "trials": 3,
        "size_mb": 1,
        "items": 2,
        "entropy": "mixed",
        "compression_level": 9,
        "label": "candidate",
        "cache_state": "unknown",
        "phase": ["backup"],
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _build_report(bench, *, samples: list[float] | None = None, **report_args: object):
    samples = [1.0, 2.0, 3.0] if samples is None else samples
    return bench.build_report(
        results=[{"phase": "backup-create", "unit": "seconds", "samples_raw": samples}],
        started_at=1_700_000_000.0,
        argv=["--phase", "backup"],
        args=_bench_args(**report_args),
        phases=["backup"],
    )


# --------------------------------------------------------------------------
# summary statistics and percentile policy
# --------------------------------------------------------------------------

def test_summary_stats_reports_median_and_dispersion() -> None:
    bench = _load("bench")
    entry = bench.summary_stats("backup-create", "value", [1.0, 2.0, 3.0], unit="seconds")
    assert entry["repetitions"] == 3
    assert entry["median"] == 2.0
    assert entry["min"] == 1.0 and entry["max"] == 3.0
    assert entry["stdev"] == 1.0
    assert entry["samples_raw"] == [1.0, 2.0, 3.0]
    assert entry["command"] == "BackupManager.create(reason='manual')"
    assert "p95" not in entry and "p99" not in entry


def test_summary_stats_empty_and_single_sample_semantics() -> None:
    bench = _load("bench")
    empty = bench.summary_stats("p", "value", [], unit="seconds")
    assert empty["repetitions"] == 0
    assert empty["median"] is None and empty["stdev"] is None
    single = bench.summary_stats("p", "value", [2.0], unit="seconds")
    assert single["median"] == 2.0
    assert single["stdev"] is None  # unknown below 2 samples, never 0


def test_percentiles_are_emitted_only_when_justified() -> None:
    bench = _load("bench")
    nineteen = bench.summary_stats("p", "value", [float(i) for i in range(19)], unit="s")
    assert "p95" not in nineteen and "p99" not in nineteen
    twenty = bench.summary_stats("p", "value", [float(i) for i in range(20)], unit="s")
    assert "p95" in twenty and "p99" not in twenty
    assert twenty["p95"] == pytest.approx(18.05)
    ninety_nine = bench.summary_stats("p", "value", [float(i) for i in range(99)], unit="s")
    assert "p95" in ninety_nine and "p99" not in ninety_nine
    hundred = bench.summary_stats("p", "value", [float(i) for i in range(100)], unit="s")
    assert "p95" in hundred and "p99" in hundred
    assert hundred["p99"] == pytest.approx(98.01)


# --------------------------------------------------------------------------
# verdict logic
# --------------------------------------------------------------------------

def _side(median: float, *, repetitions: int = 5) -> dict[str, object]:
    bench = _load("bench")
    return bench.summary_stats("backup-create", "value", [median] * repetitions, unit="seconds")


def test_verdict_better_same_worse() -> None:
    bench = _load("bench")
    baseline = {"summary": [_side(2.0)]}
    assert bench.verdict_for(baseline, {"summary": [_side(1.0)]})["verdict"] == "better"
    assert bench.verdict_for(baseline, {"summary": [_side(2.01)]})["verdict"] == "same"
    assert bench.verdict_for(baseline, {"summary": [_side(3.0)]})["verdict"] == "worse"


def test_verdict_insufficient_data_without_baseline_or_samples() -> None:
    bench = _load("bench")
    assert bench.verdict_for(None, {"summary": [_side(1.0)]})["verdict"] == "insufficient-data"
    two = _side(1.0, repetitions=2)
    rows = bench.verdict_for({"summary": [_side(2.0, repetitions=2)]}, {"summary": [two]})
    assert rows["verdict"] == "insufficient-data"
    assert rows["phases"][0]["reason"] is not None


def test_verdict_insufficient_data_when_series_absent_in_baseline() -> None:
    bench = _load("bench")
    comparison = bench.verdict_for({"summary": []}, {"summary": [_side(1.0)]})
    assert comparison["verdict"] == "insufficient-data"
    assert comparison["phases"][0]["reason"] == "series absent in baseline"


def test_overall_verdict_is_worst_phase() -> None:
    bench = _load("bench")
    baseline = {"summary": [_side(2.0), bench.summary_stats("restore", "value", [2.0] * 5, unit="s")]}
    candidate = {"summary": [_side(3.0), bench.summary_stats("restore", "value", [1.0] * 5, unit="s")]}
    assert bench.verdict_for(baseline, candidate)["verdict"] == "worse"


def test_verdict_uses_named_baseline() -> None:
    bench = _load("bench")
    comparison = bench.verdict_for({"summary": [_side(2.0)]}, {"summary": [_side(1.0)]}, baseline_name="v1.3.0")
    assert comparison["baseline"]["name"] == "v1.3.0"


# --------------------------------------------------------------------------
# schema emitter and self-check
# --------------------------------------------------------------------------

def test_build_report_shapes_and_self_check() -> None:
    bench = _load("bench")
    report = _build_report(bench)
    assert bench.validate_report(report) == []
    assert report["report_schema"] == bench.REPORT_SCHEMA
    assert report["cache_state"] == "unknown"
    assert report["workload"]["kind"] == "synthetic"
    assert report["workload"]["player_load"] == 0
    assert report["workload"]["tick_settings"] is None
    assert len(report["trials"]) == 3
    assert {trial["trial"] for trial in report["trials"]} == {0, 1, 2}
    assert all("command" in trial for trial in report["trials"])
    assert report["comparison"]["verdict"] == "insufficient-data"
    for key in ("cpu_model", "cpu_cores", "kernel", "memory_bytes", "filesystem", "container_runtime"):
        assert key in report["host"]
    assert set(report["provenance"]) == {"repo_commit", "repo_dirty", "image_ref", "image_digest"}


def test_schema_file_matches_the_validator_contract() -> None:
    bench = _load("bench")
    schema = json.loads((ROOT / "tools" / "bench-schema.json").read_text(encoding="utf-8"))
    assert set(schema["required"]) == set(bench.REPORT_REQUIRED)
    assert schema["properties"]["report_schema"]["const"] == bench.REPORT_SCHEMA
    assert schema["properties"]["comparison"]["properties"]["verdict"]["enum"] == list(bench.VERDICTS)
    assert schema["properties"]["cache_state"]["enum"] == list(bench.CACHE_STATES)
    summary_required = set(schema["properties"]["summary"]["items"]["required"])
    assert {"phase", "series", "repetitions", "median", "stdev", "samples_raw", "command"} <= summary_required


def test_validate_report_rejects_mutations() -> None:
    bench = _load("bench")

    missing = _build_report(bench)
    del missing["workload"]["mod_bytes"]
    assert any("workload missing mod_bytes" in problem for problem in bench.validate_report(missing))

    illegal_pctl = _build_report(bench)
    illegal_pctl["summary"][0]["p95"] = 2.0  # 3 samples cannot justify p95
    assert any("p95" in problem for problem in bench.validate_report(illegal_pctl))

    undecided = _build_report(bench)
    undecided["comparison"] = {
        "baseline": None,
        "verdict": "better",
        "phases": [],
        "notes": [],
    }
    assert any("named baseline" in problem for problem in bench.validate_report(undecided))

    mismatched = _build_report(bench)
    mismatched["trials"].pop()
    assert any("trials count" in problem for problem in bench.validate_report(mismatched))

    bad_cache = _build_report(bench, cache_state="hot")
    assert any("cache_state" in problem for problem in bench.validate_report(bad_cache))

    stdev_lie = _build_report(bench)
    stdev_lie["summary"][0]["stdev"] = None
    assert any("stdev" in problem for problem in bench.validate_report(stdev_lie))


def test_p95_present_is_accepted_when_repetitions_justify() -> None:
    bench = _load("bench")
    report = _build_report(bench, samples=[float(i) for i in range(20)])
    assert bench.validate_report(report) == []
    assert "p95" in report["summary"][0] and "p99" not in report["summary"][0]


# --------------------------------------------------------------------------
# CLI compatibility (phases stubbed: no real work, no timing)
# --------------------------------------------------------------------------

def _stub_phases(bench, monkeypatch: pytest.MonkeyPatch) -> None:
    def phase_backup(base: Path, **kwargs: object) -> dict[str, object]:
        return {
            "phase": "backup-create",
            "unit": "seconds",
            "world_mb": 1,
            "entropy": "mixed",
            "compression_level": 9,
            "archive_bytes": 10,
            "samples": 3,
            "median": 2.0,
            "min": 1.0,
            "max": 3.0,
            "samples_raw": [1.0, 2.0, 3.0],
        }

    monkeypatch.setattr(bench, "phase_backup", phase_backup)


def test_main_preserves_legacy_json_and_adds_report(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bench = _load("bench")
    _stub_phases(bench, monkeypatch)
    out = tmp_path / "bench.json"
    code = bench.main(["--phase", "backup", "--json-out", str(out), "--cache-state", "cold", "--label", "candidate"])
    assert code == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    # legacy top-level shape unchanged
    assert doc["schema"] == 1
    for key in ("generated_at", "duration_seconds", "environment", "phases", "scope"):
        assert key in doc
    assert doc["phases"][0]["phase"] == "backup-create"
    report = doc["report"]
    assert report["cache_state"] == "cold"
    assert report["label"] == "candidate"
    assert bench.validate_report(report) == []
    assert report["comparison"]["verdict"] == "insufficient-data"


def test_main_baseline_comparison_and_validate_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bench = _load("bench")
    _stub_phases(bench, monkeypatch)
    baseline = {
        "report_id": "baseline-1",
        "label": "v1.3.0",
        "generated_at": "2026-01-01T00:00:00Z",
        "summary": [
            {
                "phase": "backup-create",
                "series": "value",
                "unit": "seconds",
                "direction": "lower-is-better",
                "repetitions": 5,
                "median": 4.0,
                "min": 4.0,
                "max": 4.0,
                "stdev": 0.0,
                "samples_raw": [4.0] * 5,
                "command": "BackupManager.create(reason='manual')",
            }
        ],
    }
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps({"report": baseline}), encoding="utf-8")
    out = tmp_path / "bench.json"
    code = bench.main(
        ["--phase", "backup", "--json-out", str(out), "--baseline", str(baseline_path), "--baseline-name", "v1.3.0"]
    )
    assert code == 0
    report = json.loads(out.read_text(encoding="utf-8"))["report"]
    assert report["comparison"]["verdict"] == "better"
    assert report["comparison"]["baseline"]["name"] == "v1.3.0"
    assert bench.validate_report(report) == []

    assert bench.main(["--validate-report", str(out)]) == 0
    broken = tmp_path / "broken.json"
    broken.write_text(json.dumps({"report": {"report_schema": 1}}), encoding="utf-8")
    assert bench.main(["--validate-report", str(broken)]) == 1


# --------------------------------------------------------------------------
# synthetic work-count regression checks (deterministic, no timing)
# --------------------------------------------------------------------------

def _counting(monkeypatch: pytest.MonkeyPatch, target: object, name: str, calls: list) -> object:
    real = getattr(target, name)

    def spy(*args: object, **kwargs: object):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, spy)
    return real


def test_noop_mod_sync_hashes_once_per_pak_and_copies_nothing(paths, log, make_settings, fake_steam, monkeypatch) -> None:
    from cond import mods as mods_module
    from cond.envcfg import ModSelection
    from cond.mods import ModManager

    fake_steam.workshop_files = {111: ["a.pak", "b.pak"], 222: ["c.pak"]}
    manager = ModManager(
        make_settings(mods=ModSelection(managed=True, ids=(111, 222))),
        paths,
        fake_steam,
        log,
    )
    selection = ModSelection(managed=True, ids=(111, 222))

    # Work-count contract after the workshop-integrity pass: sync hashing runs
    # through _hash_stable and staged bytes are placed by _copy_with_digest
    # (digest computed during the copy). os.link and shutil.copyfile must never
    # appear: a mutable staging inode must not enter a generation (hardlink
    # ban), and a copy without digest proof is not allowed either.
    hashes: list = []
    links: list = []
    copies: list = []
    _counting(monkeypatch, mods_module, "_hash_stable", hashes)
    _counting(monkeypatch, mods_module, "_copy_with_digest", copies)
    _counting(monkeypatch, os, "link", links)
    _counting(monkeypatch, shutil, "copyfile", links)

    first = manager.sync_with_plan(selection)
    assert first.state == "activated"
    assert first.plan is not None and first.plan.has_changes
    assert len(hashes) == 3  # scan hashes each staged pak exactly once
    assert len(copies) == 3  # one digest-computed staging copy per pak
    assert links == []  # no hardlink and no unproven copy, ever

    hashes.clear()
    copies.clear()
    second = manager.sync_with_plan(selection)
    assert second.plan is not None and not second.plan.has_changes
    # A verified no-op pays 2 hashes per pak (scan + hash proof of the existing
    # target) and copies zero bytes: reuse is proven by content, never metadata.
    assert len(hashes) == 6
    assert copies == []
    assert links == []
    assert len(fake_steam.workshop_calls) == 2  # one download per sync


def test_mods_diagnostics_hashes_only_with_verify(paths, log, make_settings, fake_steam, monkeypatch) -> None:
    from cond import mods as mods_module
    from cond.envcfg import ModSelection
    from cond.mods import ModManager

    fake_steam.workshop_files = {111: ["a.pak", "b.pak"], 222: ["c.pak"]}
    manager = ModManager(
        make_settings(mods=ModSelection(managed=True, ids=(111, 222))),
        paths,
        fake_steam,
        log,
    )
    manager.sync_with_plan(ModSelection(managed=True, ids=(111, 222)))

    hashes: list = []
    _counting(monkeypatch, mods_module, "sha256_file", hashes)
    manager.diagnostics(verify_hashes=False)
    assert hashes == []
    manager.diagnostics(verify_hashes=True)
    assert len(hashes) == 3  # one hash per active pak, never more


def test_scan_staging_walks_each_item_dir_exactly_once(paths, log, make_settings, fake_steam, monkeypatch) -> None:
    from cond.envcfg import ModSelection
    from cond.mods import ModManager

    manager = ModManager(
        make_settings(mods=ModSelection(managed=True, ids=(111, 222, 333))),
        paths,
        fake_steam,
        log,
    )
    staging = paths.staging_dir / "stage-probe"
    content = staging / "steamapps" / "workshop" / "content" / "440900"
    for mod_id, names in ((111, ["a.pak", "b.pak"]), (222, ["c.pak"])):
        for name in names:
            target = content / str(mod_id) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"pak-bytes")

    walks: list = []
    _counting(monkeypatch, os, "scandir", walks)
    items, missing = manager.scan_staging((111, 222, 333), staging)
    assert tuple(item.mod_id for item in items) == (111, 222)
    assert missing == (333,)
    # One traversal per existing item dir (the scan walks with os.scandir, never
    # a recursive glob); the missing id costs no traversal at all.
    walked_dirs = {Path(call[0]).name for call in walks}
    assert len(walks) == 2
    assert walked_dirs == {"111", "222"}


def test_one_metrics_scrape_lists_the_backup_dir_once(paths, tmp_path, monkeypatch) -> None:
    from cond import metrics

    def populate(start: int, count: int) -> None:
        for index in range(start, start + count):
            name = f"conanexiles-20260101T00{index:04d}Z-manual.tar.gz"
            (paths.backups / name).write_bytes(b"x" * 8)

    listings: list = []
    walks: list = []
    stats: list = []
    _counting(monkeypatch, pathlib.Path, "iterdir", listings)
    _counting(monkeypatch, pathlib.Path, "rglob", walks)
    _counting(monkeypatch, pathlib.Path, "glob", walks)
    _counting(monkeypatch, pathlib.Path, "stat", stats)

    populate(0, 5)
    metrics.collect(paths, proc=tmp_path / "no-proc", cgroup_root=tmp_path / "no-cgroup")
    first_stats = len(stats)
    populate(5, 15)
    metrics.collect(paths, proc=tmp_path / "no-proc", cgroup_root=tmp_path / "no-cgroup")

    assert sum(1 for call in listings if call and call[0] == paths.backups) == 2  # one listing per scrape
    assert walks == []  # a scrape never recurses through glob/rglob
    # Bounded, linear growth: 15 extra archives may cost at most 3 stats each.
    # An accidental per-entry re-walk would be quadratic (~15 * 20 stats).
    assert 0 <= len(stats) - first_stats <= 15 * 3


def test_background_worker_runs_each_job_exactly_once(log) -> None:
    from cond.jobs import BackgroundWorker

    worker = BackgroundWorker(log)
    worker.start()
    runs: list = []
    try:
        for index in range(4):
            assert worker.submit("bench", lambda index=index: runs.append(index))
            assert worker.wait_idle(2.0)
        results = worker.poll()
        assert runs == [0, 1, 2, 3]
        assert [result.ok for result in results] == [True, True, True, True]
        assert worker.poll() == []  # results are delivered exactly once
        state = worker.stats()
        assert state["completed"] == 4 and state["failed"] == 0 and state["pending"] == 0
    finally:
        assert worker.stop(2.0)


def test_background_worker_is_single_flight(log) -> None:
    from cond.jobs import BackgroundWorker

    worker = BackgroundWorker(log)
    gate = threading.Event()
    started = threading.Event()

    def slow() -> None:
        started.set()
        gate.wait(2.0)

    worker.start()
    try:
        assert worker.submit("slow", slow)
        assert started.wait(2.0)
        assert worker.submit("second", lambda: None) is False  # one job at a time
    finally:
        gate.set()
        worker.wait_idle(2.0)
        assert worker.stop(2.0)


def test_mod_lock_compare_never_hashes(paths, monkeypatch) -> None:
    from cond import modlock as modlock_module
    from cond import mods as mods_module
    from cond.modlock import compare, lock_from_generation
    from cond.mods import Generation, ModFile

    files = []
    for mod_id, name in ((111, "a.pak"), (222, "b.pak")):
        files.append(ModFile(mod_id=mod_id, relative_path=name, sha256=f"{mod_id:064x}", size=10))
    generation = Generation(
        generation_id="probe1234567",
        directory=paths.gens_dir / "probe1234567",
        files=tuple(files),
        ids=(111, 222),
    )

    hashes: list = []
    _counting(monkeypatch, mods_module, "sha256_file", hashes)
    _counting(monkeypatch, modlock_module, "sha256_file", hashes)
    lock = lock_from_generation(generation, build="test")
    comparison = compare(lock, generation)
    assert comparison.matches
    assert hashes == []  # a no-op lock check is pure dict comparison, zero hashing


def test_workload_definition_records_mod_bytes_from_the_generator() -> None:
    bench = _load("bench")
    workload = bench.workload_definition(_bench_args(items=2), ["backup"])
    assert workload["mod_bytes"] == (len("pak-100000") + len("pak-100001")) * 1024
    assert workload["world_snapshot_id"].startswith("synthetic-")
    assert workload["world_snapshot_id"] == bench.world_snapshot_id(1, "mixed")


def test_report_records_the_exact_command_line() -> None:
    bench = _load("bench")
    report = bench.build_report(
        results=[],
        started_at=1_700_000_000.0,
        argv=["--phase", "backup"],
        args=_bench_args(),
        phases=["backup"],
    )
    assert report["tool"]["command"] == ["tools/bench.py", "--phase", "backup"]
