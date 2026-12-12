"""``conand doctor``: a read-only, structured health check.

The doctor is deliberately boring: every check answers one question with a
bounded amount of work, never writes to a volume, never starts or stops the
game, and never probes the network unless ``--online`` was passed explicitly.

Statuses
--------
``pass``    the check ran and the result is healthy.
``warn``    worth reading, not a failure (a stale sample, a warning threshold).
``fail``    an actionable problem.
``unknown`` not enough information to decide.
``n/a``     the feature is disabled or not installed; not a problem.

Exit codes: ``0`` when nothing failed (warnings are allowed), ``1`` when at
least one check failed. Configuration errors keep the shared ``78``.
"""

from __future__ import annotations

import json
import os
import platform
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import __version__
from .a2s import query as a2s_query
from .backup import BackupManager
from .crashbrake import CrashBrake
from .envcfg import Settings
from .errors import ConanError
from .fsutil import free_gb, lock_is_held
from .log import Logger
from .metrics import collect, read_cgroup
from .paths import Paths
from .remotequeue import RemoteQueue

SCHEMA = 1
PASS = "pass"
WARN = "warn"
FAIL = "fail"
UNKNOWN = "unknown"
NA = "n/a"


@dataclass
class Check:
    id: str
    title: str
    status: str
    detail: str = ""
    hint: str = ""

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)
    generated_at: float = 0.0
    version: str = __version__

    def add(self, check: Check) -> None:
        self.checks.append(check)

    @property
    def failed(self) -> list[Check]:
        return [check for check in self.checks if check.status == FAIL]

    @property
    def warnings(self) -> list[Check]:
        return [check for check in self.checks if check.status == WARN]

    @property
    def exit_code(self) -> int:
        return 1 if self.failed else 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "version": self.version,
            "generated_at": self.generated_at,
            "exit_code": self.exit_code,
            "summary": {
                status: sum(1 for check in self.checks if check.status == status)
                for status in (PASS, WARN, FAIL, UNKNOWN, NA)
            },
            "checks": [check.as_dict() for check in self.checks],
        }


def run(
    settings: Settings,
    paths: Paths,
    log: Logger,
    *,
    online: bool = False,
    now: float | None = None,
) -> Report:
    import time

    report = Report(generated_at=time.time() if now is None else now)
    _check_architecture(report)
    _check_image(report)
    _check_identity(report, settings)
    _check_paths(report, paths)
    _check_disk(report, settings, paths)
    _check_install(report, paths, log)
    _check_mods(report, paths, log)
    _check_backups(report, settings, paths, log)
    _check_maintenance(report, paths)
    _check_ports(report, settings, online=online)
    _check_a2s(report, paths, log, online=online)
    _check_resources(report)
    _check_remote(report, settings, paths, log)
    _check_encryption(report, settings)
    _check_metrics(report, settings, online=online)
    _check_crash_brake(report, settings, paths)
    _check_runtime_lock(report, paths)
    return report


# --------------------------------------------------------------------------
# checks
# --------------------------------------------------------------------------
def _check_architecture(report: Report) -> None:
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        report.add(Check("architecture", "CPU architecture", PASS, machine))
    else:
        report.add(
            Check(
                "architecture",
                "CPU architecture",
                FAIL,
                f"{machine or 'unknown'} is not supported",
                "the Legacy server runs under Wine on linux/amd64 only",
            )
        )


def _check_image(report: Report, path: Path | None = None) -> None:
    """Report the base reference the image was built from.

    The Dockerfile writes the values it was built with to
    ``/etc/conand-image.json``; a source checkout has no such file, which is
    reported as ``n/a`` rather than guessed at.
    """
    info = Path("/etc/conand-image.json") if path is None else path
    if not info.is_file():
        report.add(
            Check(
                "image",
                "Image provenance",
                NA,
                "no /etc/conand-image.json (running from a source checkout)",
            )
        )
        return
    try:
        data = json.loads(info.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        report.add(Check("image", "Image provenance", UNKNOWN, f"unreadable: {error}"))
        return
    base = str(data.get("base_name") or "unknown")
    digest = str(data.get("base_digest") or "")
    version = str(data.get("version") or "unknown")
    revision = str(data.get("revision") or "")
    short = f"{digest[7:19]}…" if digest.startswith("sha256:") else digest
    detail = f"base {base}" + (f" @ {short}" if short else "") + f"; conand {version}"
    if revision and revision not in {"unknown", "local"}:
        detail += f"; revision {revision[:12]}"
    report.add(Check("image", "Image provenance", PASS, detail))


def _check_identity(report: Report, settings: Settings) -> None:
    euid = os.geteuid()
    if euid == 0:
        report.add(
            Check("identity", "Process identity", WARN, "running as root", "the runtime drops to PUID/PGID itself")
        )
    elif euid == settings.puid:
        report.add(Check("identity", "Process identity", PASS, f"uid {euid}, gid {os.getegid()}"))
    else:
        report.add(
            Check(
                "identity",
                "Process identity",
                WARN,
                f"uid {euid} differs from PUID {settings.puid}",
                "files created by this command will be owned by the current user",
            )
        )


def _check_paths(report: Report, paths: Paths) -> None:
    missing = [str(path) for path in (paths.root, paths.backups, paths.wine, paths.run) if not path.is_dir()]
    unwritable = [
        str(path)
        for path in (paths.root, paths.backups, paths.wine, paths.run)
        if path.is_dir() and not os.access(path, os.W_OK)
    ]
    if missing:
        report.add(
            Check("paths", "Volume layout", FAIL, "missing: " + ", ".join(missing), "start the container once to create them")
        )
    elif unwritable:
        report.add(
            Check(
                "paths",
                "Volume layout",
                FAIL,
                "not writable: " + ", ".join(unwritable),
                "the volumes must be owned by PUID/PGID",
            )
        )
    else:
        report.add(Check("paths", "Volume layout", PASS, "data, wine, backups and run are writable"))


def _check_disk(report: Report, settings: Settings, paths: Paths) -> None:
    free = free_gb(paths.root)
    if free < 1.0:
        report.add(
            Check("disk", "Free disk space", FAIL, f"{free:.1f} GiB free", "free space before the next install or backup")
        )
    elif free < settings.disk_min_free_gb:
        report.add(
            Check(
                "disk",
                "Free disk space",
                WARN,
                f"{free:.1f} GiB free, below DISK_MIN_FREE_GB={settings.disk_min_free_gb:g}",
                "an install or update would refuse to start",
            )
        )
    else:
        report.add(Check("disk", "Free disk space", PASS, f"{free:.1f} GiB free"))


def _check_install(report: Report, paths: Paths, log: Logger) -> None:
    if not paths.manifest.is_file() and not paths.exe.is_file():
        report.add(Check("install", "Legacy install", NA, "no install on this volume yet"))
        return
    installed = _manifest_build(paths)
    problems = []
    if not installed:
        problems.append("appmanifest has no buildid")
    if not paths.exe.is_file() or paths.exe.stat().st_size == 0:
        problems.append("shipping executable is missing")
    marked = ""
    try:
        marked = paths.marker.read_text(encoding="utf-8").strip()
    except OSError:
        problems.append("verification marker is missing")
    if installed and marked and marked != installed:
        problems.append(f"marker {marked} != manifest {installed}")
    if problems:
        report.add(
            Check("install", "Legacy install", FAIL, "; ".join(problems), "run `conand install` or restore a backup")
        )
    else:
        report.add(Check("install", "Legacy install", PASS, f"verified build {installed}"))


def _manifest_build(paths: Paths) -> str | None:
    import re

    try:
        text = paths.manifest.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r'"buildid"\s+"(\d+)"', text)
    return match.group(1) if match else None


def _check_mods(report: Report, paths: Paths, log: Logger) -> None:
    if not paths.modlist.is_file():
        report.add(Check("mods", "Managed mods", NA, "no modlist.txt"))
        return
    try:
        lines = [line.strip() for line in paths.modlist.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError as error:
        report.add(Check("mods", "Managed mods", FAIL, f"cannot read modlist.txt: {error.strerror}"))
        return
    missing: list[str] = []
    for line in lines:
        relative = line[2:] if line[:2].lower() == "z:" else line
        relative = relative.replace("\\", "/")
        candidate = Path(relative)
        if not candidate.is_absolute():
            candidate = paths.root / relative.lstrip("/")
        if not candidate.is_file():
            missing.append(candidate.name)
    if missing:
        report.add(
            Check(
                "mods",
                "Managed mods",
                FAIL,
                f"{len(missing)} of {len(lines)} active pak files are missing",
                "run `conand mods apply` (or restore the generation) before starting",
            )
        )
    else:
        report.add(Check("mods", "Managed mods", PASS, f"{len(lines)} active pak file(s) present"))


def _check_backups(report: Report, settings: Settings, paths: Paths, log: Logger) -> None:
    manager = BackupManager(settings, paths, log)
    archives = manager.archives()
    if not archives:
        report.add(Check("backups", "Local backups", NA if not manager.has_world() else WARN, "no archives yet"))
        return
    try:
        manager.verify(archives[0])
    except ConanError as error:
        report.add(
            Check("backups", "Local backups", FAIL, f"newest archive is not valid: {error.message}", error.hint or "")
        )
    else:
        report.add(Check("backups", "Local backups", PASS, f"{len(archives)} archive(s); newest verifies"))


def _check_maintenance(report: Report, paths: Paths) -> None:
    if not paths.maintenance_state.is_file():
        report.add(Check("maintenance", "Restart schedule state", NA, "no scheduled restart has run yet"))
        return
    try:
        data = json.loads(paths.maintenance_state.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        report.add(Check("maintenance", "Restart schedule state", FAIL, f"unreadable: {error}"))
        return
    report.add(
        Check(
            "maintenance",
            "Restart schedule state",
            PASS,
            f"last slot {data.get('last_slot') or '—'} ({data.get('last_result') or 'unknown'})",
        )
    )


def _check_ports(report: Report, settings: Settings, *, online: bool) -> None:
    detail = f"game {settings.game_port}/udp, pinger {settings.pinger_port}/udp, query {settings.query_port}/udp"
    if settings.rcon_enabled:
        detail += f", rcon {settings.rcon_port}/tcp (private)"
    report.add(Check("ports", "Port configuration", PASS, detail))


def _check_a2s(report: Report, paths: Paths, log: Logger, *, online: bool) -> None:
    from .daemon import read_state

    state = read_state(paths)
    if state is None:
        report.add(Check("a2s", "Query port sample", UNKNOWN, "no runtime state file"))
        return
    age = None
    if state.health_checked_at:
        import time

        age = max(0.0, time.time() - state.health_checked_at)
    if not online:
        if age is None:
            report.add(Check("a2s", "Query port sample", UNKNOWN, "no query has been made yet"))
        elif age <= 90 and state.health_ok:
            report.add(Check("a2s", "Query port sample", PASS, f"last answer {age:.0f}s ago"))
        else:
            report.add(
                Check("a2s", "Query port sample", WARN, f"last sample {age:.0f}s old (online probe not requested)")
            )
        return
    port = int(state.query_port or 27015)
    try:
        info = a2s_query("127.0.0.1", port, timeout=3.0, attempts=1)
    except ConanError as error:
        report.add(Check("a2s", "Query port sample", WARN, f"no answer on {port}/udp: {error.message}"))
    else:
        report.add(
            Check("a2s", "Query port sample", PASS, f"{info.name}: {info.players}/{info.max_players} on {info.map_name}")
        )


def _check_resources(report: Report) -> None:
    values = read_cgroup()
    if values.get("version") is None:
        report.add(Check("resources", "Resource limits", UNKNOWN, "no cgroup information available"))
        return
    parts = [f"cgroup v{values['version']}"]
    limit = values.get("memory_limit_bytes")
    parts.append("memory limit " + (f"{limit / (1024**3):.1f} GiB" if limit else "unlimited"))
    report.add(Check("resources", "Resource limits", PASS, ", ".join(parts)))


def _check_remote(report: Report, settings: Settings, paths: Paths, log: Logger) -> None:
    if not settings.remote.enabled:
        report.add(Check("remote", "Offsite backups", NA, "BACKUP_REMOTE_ENABLED is false"))
        return
    if not settings.remote.configured:
        report.add(
            Check(
                "remote",
                "Offsite backups",
                FAIL,
                "enabled but the endpoint, bucket or prefix is invalid",
                "fix BACKUP_REMOTE_* before the container restarts",
            )
        )
        return
    queue = RemoteQueue(paths.remote_queue, log, max_backlog=settings.remote.max_backlog)
    stats = queue.stats()
    detail = (
        f"{settings.remote.endpoint_host}/{settings.remote.bucket}/{settings.remote.prefix}; "
        f"{stats['depth']} pending, {stats['failed']} failed"
    )
    if stats["failed"]:
        report.add(
            Check("remote", "Offsite backups", WARN, detail, "run `conand backups remote sync` after fixing the cause")
        )
    elif stats["oldest_pending_age"] is not None and stats["oldest_pending_age"] > settings.backup_interval * 2:
        report.add(Check("remote", "Offsite backups", WARN, detail + "; the backlog is older than two intervals"))
    else:
        report.add(Check("remote", "Offsite backups", PASS, detail))


def _check_encryption(report: Report, settings: Settings) -> None:
    if not settings.encryption.enabled:
        report.add(Check("encryption", "Backup encryption", NA, "BACKUP_ENCRYPTION_ENABLED is false"))
        return
    from .encryption import AgeCipher

    cipher = AgeCipher(settings.encryption, _quiet_log())
    try:
        cipher.require()
    except ConanError as error:
        report.add(Check("encryption", "Backup encryption", FAIL, error.message, error.hint or ""))
        return
    detail = "age available, recipient configured"
    status = PASS
    hint = ""
    if not settings.encryption.identity_file:
        status = WARN
        hint = "without BACKUP_ENCRYPTION_IDENTITY_FILE this host cannot restore its own encrypted backups"
    report.add(Check("encryption", "Backup encryption", status, detail, hint))


def _check_metrics(report: Report, settings: Settings, *, online: bool) -> None:
    if not settings.metrics.enabled:
        report.add(Check("metrics", "Metrics endpoint", NA, "METRICS_ENABLED is false"))
        return
    detail = f"http://{settings.metrics.bind}:{settings.metrics.port}/metrics"
    if not online:
        report.add(Check("metrics", "Metrics endpoint", PASS, detail))
        return
    if settings.metrics.bind not in ("127.0.0.1", "localhost"):
        report.add(Check("metrics", "Metrics endpoint", WARN, detail, "only a loopback endpoint is probed"))
        return
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(detail, timeout=3) as response:
            body = response.read(4096)
        if b"conand_" in body:
            report.add(Check("metrics", "Metrics endpoint", PASS, detail))
        else:
            report.add(Check("metrics", "Metrics endpoint", WARN, "the endpoint answered without conand metrics"))
    except (urllib.error.URLError, OSError) as error:
        report.add(Check("metrics", "Metrics endpoint", WARN, f"no answer: {error}"))


def _check_crash_brake(report: Report, settings: Settings, paths: Paths) -> None:
    # Read the same policy the daemon and the CLI use, so `doctor` never reports
    # a window or a threshold that is not in force.
    brake = CrashBrake(
        paths.crash_state,
        _quiet_log(),
        window=float(settings.crash_brake_window_seconds),
        max_crashes=int(settings.crash_brake_max_crashes),
        enabled=bool(settings.crash_brake_enabled),
    )
    state = brake.status()
    policy = f"{brake.max_crashes} crashes / {int(brake.window / 60)} min"
    if not brake.enabled:
        detail = f"disabled by configuration ({policy}); {len(state.crashes)} recorded crash(es)"
        if state.history:
            detail += f", {len(state.history)} in history"
        report.add(
            Check(
                "crash-brake",
                "Crash-loop brake",
                WARN,
                detail,
                "CRASH_BRAKE_ENABLED=false: automatic relaunches continue with bounded backoff",
            )
        )
        return
    if state.locked:
        report.add(
            Check(
                "crash-brake",
                "Crash-loop brake",
                FAIL,
                f"engaged: {state.reason or 'repeated crashes'} ({policy})",
                "fix the cause, then run `conand crash-brake reset`",
            )
        )
    elif state.crashes:
        report.add(
            Check(
                "crash-brake",
                "Crash-loop brake",
                WARN,
                f"{len(state.crashes)} crash(es) in the current window ({policy})",
            )
        )
    else:
        report.add(Check("crash-brake", "Crash-loop brake", PASS, f"not engaged ({policy})"))


def _check_runtime_lock(report: Report, paths: Paths) -> None:
    if lock_is_held(paths.locks_dir / "lifecycle.lock"):
        report.add(Check("runtime", "Runtime ownership", PASS, "a conand process owns this volume"))
    else:
        report.add(Check("runtime", "Runtime ownership", NA, "no runtime is running (normal for an offline check)"))


def metrics_snapshot(paths: Paths):
    """The same snapshot the exporter uses, for diagnostics."""
    return collect(paths)


def _quiet_log() -> Logger:
    import io

    return Logger("error", stream=io.StringIO())
