"""Classification of the game's own noisy log stream.

The fixture lines are the shapes the owner's real log produced: a repeated
``LogStreaming:Error`` for mod assets inside one namespace, an interleaved
second namespace, and — separately — a genuine fatal marker. Warnings must be
summarised without being hidden, and a fatal line must never be folded into the
warning summary.
"""

from __future__ import annotations

import io

from cond.log import Logger
from cond.logscan import GameLogClassifier

GCAM_LINES = [
    "LogStreaming:Error: Couldn't find file for package /Game/Mods/GCam/Assets/T_metal_bare_01_N "
    "requested by async loading code. NameToLoad: /Game/Mods/GCam/Assets/T_metal_bare_01_N",
    "LogStreaming:Error: Found 1 dependent packages...",
    "LogStreaming:Error:    /Game/Mods/GCam/Assets/ML_wood_01",
    "LogStreaming:Error: Couldn't find file for package /Game/Mods/GCam/Assets/ML_wood_01 "
    "requested by async loading code.",
    "LogStreaming:Error: Couldn't find file for package "
    "/Game/Mods/GCam/Assets/SM_mixer_epic_DM requested by async loading code.",
    "LogStreaming:Error: Couldn't find file for package "
    "/Game/Mods/GCam/Assets/MI_door_iron_glass requested by async loading code.",
    "LogStreaming:Error: Couldn't find file for package "
    "/Game/Mods/OtherMod/Assets/SM_wall requested by async loading code.",
]
FATAL_LINE = "LogWindows: Fatal error: Assertion failed: IsValid()"


class Clock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def build(interval: float = 300.0):
    stream = io.StringIO()
    clock = Clock()
    classifier = GameLogClassifier(
        Logger("info", stream=stream), report_interval=interval, clock=clock, wall=lambda: 0.0
    )
    return classifier, stream, clock


def test_missing_packages_are_grouped_by_mod_namespace():
    classifier, _stream, _clock = build()
    for line in GCAM_LINES:
        classifier.feed(line)
    summary = classifier.summary()
    assert summary["missing_package_events"] == 5
    groups = {item["namespace"]: item["count"] for item in summary["namespaces"]}
    assert groups == {"GCam": 4, "OtherMod": 1}
    # Samples stay bounded and keep the path that identifies the asset.
    gcam = next(item for item in summary["namespaces"] if item["namespace"] == "GCam")
    assert 0 < len(gcam["samples"]) <= 3
    assert "T_metal_bare_01_N" in gcam["samples"][0]


def test_the_mod_id_stays_unknown_because_the_log_does_not_name_one():
    classifier, _stream, _clock = build()
    for line in GCAM_LINES:
        classifier.feed(line)
    assert classifier.summary()["mod_mapping"] == "unknown"


def test_a_fatal_marker_is_counted_separately_from_asset_warnings():
    classifier, _stream, _clock = build()
    for line in GCAM_LINES:
        classifier.feed(line)
    classifier.feed(FATAL_LINE)
    summary = classifier.summary()
    assert summary["fatal_events"] == 1
    assert summary["last_fatal"] == FATAL_LINE
    assert summary["missing_package_events"] == 5


def test_the_summary_says_warnings_are_not_fatal_on_their_own():
    classifier, stream, _clock = build()
    for line in GCAM_LINES:
        classifier.feed(line)
    assert classifier.report(force=True) is True
    output = stream.getvalue()
    assert "not fatal on their own" in output
    assert "cooked asset" in output


def test_a_fatal_marker_is_reported_at_error_level():
    classifier, stream, _clock = build()
    classifier.feed(FATAL_LINE)
    classifier.report(force=True)
    output = stream.getvalue()
    assert " ERROR " in output
    assert "fatal marker observed" in output


def test_reports_are_rate_limited_until_the_counts_change():
    classifier, stream, clock = build(interval=300.0)
    classifier.feed(GCAM_LINES[0])
    assert classifier.report() is True
    emitted = stream.getvalue()
    clock.now += 1.0
    classifier.feed(GCAM_LINES[1])
    assert classifier.report() is False, "inside the interval, an unchanged signature stays quiet"
    clock.now += 400.0
    classifier.feed(GCAM_LINES[3])
    assert classifier.report() is True
    assert len(stream.getvalue()) > len(emitted)


def test_nothing_is_printed_for_a_clean_log():
    classifier, stream, _clock = build()
    classifier.feed("LogInit: Display: Engine is initialized")
    assert classifier.report() is False
    assert classifier.report(force=True) is False
    assert "game log clean" in stream.getvalue()


def test_group_table_is_bounded(tmp_path):
    classifier, _stream, _clock = build()
    for index in range(200):
        classifier.feed(
            f"LogStreaming:Error: Couldn't find file for package /Game/Mods/Mod{index}/Assets/A "
            "requested by async loading code."
        )
    summary = classifier.summary()
    assert len(summary["namespaces"]) <= 40
    assert summary["missing_package_unmapped"] == 200 - len(summary["namespaces"])
    assert summary["missing_package_events"] == 200


def test_unmapped_missing_packages_are_counted_without_a_namespace():
    classifier, _stream, _clock = build()
    classifier.feed("LogStreaming:Error: Couldn't find file for package /Game/Maps/ConanSandbox/Level")
    summary = classifier.summary()
    assert summary["namespaces"] == []
    assert summary["missing_package_unmapped"] == 1


def test_reset_starts_a_clean_slate_for_a_new_process():
    classifier, _stream, _clock = build()
    classifier.feed(GCAM_LINES[0])
    classifier.reset()
    summary = classifier.summary()
    assert summary["missing_package_events"] == 0
    assert summary["fatal_events"] is None
