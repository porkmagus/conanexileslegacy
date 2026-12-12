"""Bounded, fail-closed repair of a Legacy install.

Repair exists for the failures it can actually fix without touching the world:
a missing marker, an interrupted journal, a depot that Steam can verify or
re-download, and (only when asked explicitly) an unusable Wine prefix that is
renamed rather than deleted.

It never deletes a world, never re-initialises Wine on its own, never changes
the selected mods and never loops. Anything it cannot fix is reported as a
manual step with the reason.
"""

from __future__ import annotations

import contextlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .backup import BackupManager
from .envcfg import Settings
from .errors import BackupError, ConanError, VerificationError
from .fsutil import free_gb, lock_is_held
from .ini import write_text_atomic
from .log import Logger
from .mods import read_active_generation, sha256_file
from .paths import Paths

OK = "ok"
WARN = "warn"
FAIL = "fail"

RISK_SAFE = "safe"
RISK_NETWORK = "network"
RISK_DESTRUCTIVE = "destructive"
RISK_MANUAL = "manual"


@dataclass(frozen=True)
class Finding:
    id: str
    status: str
    detail: str
    hint: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"id": self.id, "status": self.status, "detail": self.detail, "hint": self.hint}


@dataclass(frozen=True)
class Step:
    id: str
    description: str
    risk: str

    def as_dict(self) -> dict[str, str]:
        return {"id": self.id, "description": self.description, "risk": self.risk}


@dataclass
class Plan:
    steps: list[Step] = field(default_factory=list)
    manual: list[Finding] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    build: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "build": self.build,
            "steps": [step.as_dict() for step in self.steps],
            "manual": [item.as_dict() for item in self.manual],
            "findings": [item.as_dict() for item in self.findings],
        }

    @property
    def repairable(self) -> bool:
        return bool(self.steps)


def _manifest_build(paths: Paths) -> str | None:
    import re

    try:
        text = paths.manifest.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r'"buildid"\s+"(\d+)"', text)
    return match.group(1) if match else None


def _journal_phase(paths: Paths) -> str | None:
    if not paths.update_journal.is_file():
        return None
    try:
        return str(json.loads(paths.update_journal.read_text(encoding="utf-8")).get("phase") or "")
    except (OSError, ValueError):
        return "unreadable"


def _prefix_state(paths: Paths) -> tuple[str, str]:
    if not paths.wine.is_dir():
        return "missing", "the Wine prefix directory does not exist"
    if not (paths.wine / "drive_c").is_dir():
        return "empty", "the Wine prefix has no drive_c (it is created on the first launch)"
    return OK, "Wine prefix looks initialised"


def inspect(settings: Settings, paths: Paths, log: Logger, *, deep: bool = False) -> list[Finding]:
    """Read-only classification. Never writes, never starts anything."""
    findings: list[Finding] = []

    manifest_build = _manifest_build(paths)
    marker = ""
    if paths.marker.is_file():
        with contextlib.suppress(OSError):
            marker = paths.marker.read_text(encoding="utf-8").strip()
    exe_ok = paths.exe.is_file() and paths.exe.stat().st_size > 0

    if manifest_build is None and not exe_ok:
        findings.append(
            Finding("install", FAIL, "no Legacy install on this volume", "run `conand install` once")
        )
    else:
        if manifest_build is None:
            findings.append(Finding("manifest", FAIL, "appmanifest has no buildid", "a verify or reinstall is required"))
        if not exe_ok:
            findings.append(Finding("executable", FAIL, "the shipping executable is missing or empty"))
        if not marker:
            findings.append(Finding("marker", WARN, "the verification marker is missing", "reset the marker"))
        elif manifest_build and marker != manifest_build:
            findings.append(
                Finding(
                    "marker",
                    WARN,
                    f"marker {marker} does not match the manifest build {manifest_build}",
                    "reset the marker after the install verifies",
                )
            )
        if manifest_build and exe_ok and not marker:
            findings.append(Finding("install", OK, f"files look complete for build {manifest_build}"))

    phase = _journal_phase(paths)
    if phase is not None:
        status = FAIL if phase not in {"prepared", "verifying", "applied"} else WARN
        findings.append(
            Finding("journal", status, f"an update journal is present (phase {phase!r})", "reconcile it before launching")
        )

    prefix_status, prefix_detail = _prefix_state(paths)
    if prefix_status == "missing":
        findings.append(Finding("wine", WARN, prefix_detail, "the first start creates it"))
    elif prefix_status == "empty":
        findings.append(Finding("wine", OK, prefix_detail))
    else:
        findings.append(Finding("wine", OK, prefix_detail))

    generation = read_active_generation(paths)
    if paths.modlist.is_file():
        text = ""
        with contextlib.suppress(OSError):
            text = paths.modlist.read_text(encoding="utf-8", errors="replace")
        lines = [line for line in text.splitlines() if line.strip()]
        missing = []
        for line in lines:
            relative = line[2:] if line[:2].lower() == "z:" else line
            candidate = Path(relative.replace("\\", "/"))
            if not candidate.is_absolute():
                candidate = paths.root / relative.lstrip("/\\")
            if not candidate.is_file():
                missing.append(candidate.name)
        if missing:
            findings.append(
                Finding(
                    "mods",
                    FAIL,
                    f"{len(missing)} of {len(lines)} active mod pak files are missing",
                    "re-apply the mods, or roll back to a retained generation",
                )
            )
        elif generation is not None:
            findings.append(Finding("mods", OK, f"generation {generation.generation_id} has all {len(lines)} pak(s)"))

    if generation is not None and deep:
        broken = []
        for item in generation.files:
            path = generation.directory / str(item.mod_id) / item.relative_path
            if not path.is_file() or sha256_file(path) != item.sha256:
                broken.append(item.relative_path)
        if broken:
            findings.append(
                Finding("mods-hash", FAIL, f"{len(broken)} pak(s) do not match their recorded hash", "re-apply the mods")
            )
        else:
            findings.append(Finding("mods-hash", OK, "every active pak matches its recorded hash"))

    free = free_gb(paths.root)
    if free < 1.0:
        findings.append(Finding("storage", FAIL, f"{free:.1f} GiB free", "free space before any repair or backup"))
    elif free < settings.disk_min_free_gb:
        findings.append(
            Finding("storage", WARN, f"{free:.1f} GiB free, below DISK_MIN_FREE_GB={settings.disk_min_free_gb:g}")
        )
    else:
        findings.append(Finding("storage", OK, f"{free:.1f} GiB free"))

    if not paths.saved_dir.is_dir() or not any(paths.saved_dir.glob("*.db")):
        findings.append(Finding("world", WARN, "no world database is present (a fresh server)"))
    log.debug("repair inspection complete", findings=len(findings))
    return findings


def plan(findings: list[Finding], settings: Settings, paths: Paths, *, reinit_prefix: bool = False) -> Plan:
    """Turn findings into the smallest set of bounded steps."""
    result = Plan(findings=findings, build=_manifest_build(paths))
    ids = {finding.id for finding in findings if finding.status != OK}
    problems = {finding.id: finding for finding in findings if finding.status != OK}

    if "journal" in ids:
        phase = _journal_phase(paths)
        if phase in {"prepared", "verifying", "applied"}:
            result.steps.append(Step("clear-journal", "reconcile the interrupted update and clear its journal", RISK_SAFE))
        else:
            result.manual.append(problems["journal"])

    if "marker" in ids and "executable" not in ids and "manifest" not in ids:
        result.steps.append(Step("reset-marker", "record the verified build in the marker file", RISK_SAFE))
    elif "marker" in ids:
        result.manual.append(problems["marker"])

    if {"executable", "manifest", "install"} & ids:
        result.steps.append(
            Step("repair-install", "verify the depot, then re-download it once if verification fails", RISK_NETWORK)
        )

    if reinit_prefix:
        result.steps.append(
            Step(
                "reinit-prefix",
                "rename the Wine prefix so the next start creates a fresh one",
                RISK_DESTRUCTIVE,
            )
        )

    for finding_id in ("mods", "mods-hash", "world", "storage"):
        if finding_id in ids:
            result.manual.append(problems[finding_id])
    return result


def _write_journal(paths: Paths, payload: dict[str, Any]) -> None:
    with contextlib.suppress(OSError):
        write_text_atomic(
            paths.state_dir / "repair.json",
            json.dumps({"schema": 1, "updated_at": time.time(), **payload}, indent=2) + "\n",
            mode=0o640,
        )


def apply(
    settings: Settings,
    paths: Paths,
    log: Logger,
    *,
    steam: Any,
    available_build: Any = None,
    backup_manager: BackupManager | None = None,
    reinit_prefix: bool = False,
    confirm: bool = False,
    deep: bool = False,
    max_attempts: int = 1,
) -> dict[str, object]:
    """Execute a repair plan. ``confirm=False`` returns the plan unchanged."""
    if lock_is_held(paths.locks_dir / "lifecycle.lock"):
        raise ConanError(
            "the server is running",
            hint="stop the container before repairing the install",
        )
    findings = inspect(settings, paths, log, deep=deep)
    repair_plan = plan(findings, settings, paths, reinit_prefix=reinit_prefix)
    payload: dict[str, object] = {
        "schema": 1,
        "applied": False,
        "build": repair_plan.build,
        "findings": [finding.as_dict() for finding in findings],
        "steps": [],
        "manual": [finding.as_dict() for finding in repair_plan.manual],
        "safety_archive": None,
    }
    if not confirm:
        payload["planned"] = [step.as_dict() for step in repair_plan.steps]
        payload["would_apply"] = repair_plan.repairable
        return payload

    attempts = max(1, min(int(max_attempts), 3))
    manager = backup_manager or BackupManager(settings, paths, log)
    if manager.has_world():
        archive = manager.create(reason="pre-repair")
        if archive is None:
            raise BackupError("could not write a pre-repair safety archive; refusing to repair")
        payload["safety_archive"] = str(archive.path)

    executed: list[dict[str, object]] = []
    _write_journal(paths, {"phase": "started", "steps": [step.id for step in repair_plan.steps]})
    try:
        for step in repair_plan.steps:
            detail = _run_step(
                step,
                settings,
                paths,
                log,
                steam=steam,
                available_build=available_build,
                attempts=attempts,
            )
            executed.append({**step.as_dict(), "result": detail})
    except ConanError as error:
        executed.append({"id": "failed", "description": error.message, "risk": RISK_MANUAL, "result": "stopped"})
        _write_journal(paths, {"phase": "failed", "steps": executed, "error": error.message})
        payload.update({"steps": executed, "error": error.message, "applied": True})
        return payload
    _write_journal(paths, {"phase": "complete", "steps": executed})
    payload.update({"steps": executed, "applied": True})
    return payload


def _run_step(
    step: Step,
    settings: Settings,
    paths: Paths,
    log: Logger,
    *,
    steam: Any,
    available_build: Any,
    attempts: int,
) -> str:
    if step.id == "clear-journal":
        with contextlib.suppress(FileNotFoundError):
            paths.update_journal.unlink()
        log.info("repair: cleared the interrupted update journal")
        return "journal cleared"

    if step.id == "reset-marker":
        build = _manifest_build(paths)
        if build is None:
            raise ConanError("cannot reset the marker without a manifest build id")
        write_text_atomic(paths.marker, build + "\n", mode=0o640)
        log.info("repair: marker reset", build=build)
        return f"marker set to {build}"

    if step.id == "reinit-prefix":
        if not paths.wine.exists():
            return "nothing to rename"
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        target = paths.wine.with_name(f"{paths.wine.name}.broken-{stamp}")
        paths.wine.rename(target)
        paths.wine.mkdir(parents=True, exist_ok=True)
        log.warn("repair: Wine prefix renamed; a fresh prefix is created on the next start", previous=str(target))
        return f"renamed to {target.name}"

    if step.id == "repair-install":
        build = available_build() if callable(available_build) else available_build
        if build is None:
            installed = steam.installed_build()
            build = installed
        if build is None:
            raise ConanError(
                "Steam did not report a build to repair to",
                hint="check Steam connectivity; nothing was changed",
            )
        repaired = False
        for _attempt in range(attempts):
            try:
                steam.verify_installation(str(build))
                repaired = True
                break
            except VerificationError:
                steam.install_or_update(str(build))
        steam.verify_installation(str(build))
        if not paths.marker.is_file():
            write_text_atomic(paths.marker, str(build) + "\n", mode=0o640)
        log.info("repair: install verified", build=str(build), redownloaded=not repaired)
        return f"verified build {build}" + ("" if repaired else " (re-downloaded once)")

    raise ConanError(f"unknown repair step {step.id!r}")


def reset_prefix_backup(paths: Paths) -> list[Path]:
    """Prefixes renamed by earlier repairs, for an operator to delete by hand."""
    if not paths.wine.parent.is_dir():
        return []
    return sorted(paths.wine.parent.glob(f"{paths.wine.name}.broken-*"))
