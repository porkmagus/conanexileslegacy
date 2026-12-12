"""The container's single lifecycle owner.

One process (PID 1 in the container) decides everything that happens to the
server: install, update, mod preparation, launch, health, backup and shutdown.
Supervisor and Redis are gone, so there is no second party that can start a
second game process, update a live install, or fight over a signal.

Lifecycle
---------
    bootstrapping -> installing -> preparing-mods -> starting -> ready
                                                     |    ^
                                                     v    |
                                              degraded  updating
                                                     |
                                                  stopping

Guarantees:

* SteamCMD work is serialised by a file lock and never runs while the game is
  running.
* An update writes a journal first. If the container dies mid-update, the next
  start either proves the new build is complete (and continues) or refuses to
  launch and says why. It never claims a rollback it did not perform.
* Shutdown is a bounded escalation: SIGINT to the game's process group (the
  Ctrl+C path the engine treats as a normal stop), then SIGTERM, then SIGKILL.
  Save evidence is checked against the world database before anything is
  reported as clean.
* A crash is handled separately from Steam polling, with capped exponential
  backoff and a hard stop on crash loops, so a broken mod cannot melt the box.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import __version__
from .a2s import ServerInfo
from .a2s import query as default_a2s_query
from .backup import ArchiveInfo, BackupManager
from .config import ConfigResult, Configurator
from .crashbrake import CrashBrake
from .encryption import AgeCipher
from .envcfg import ModSelection, Settings
from .errors import (
    A2SError,
    BackupError,
    ConanError,
    ConfigError,
    Interrupted,
    ModsError,
    ProcessError,
    RconError,
    SteamError,
    UpdateError,
    VerificationError,
    WorkshopError,
)
from .events import Event, NotificationService, NotifyConfig
from .fsutil import file_lock, free_gb
from .jobs import BACKUP, MODS_CHECK, STEAM_CHECK, BackgroundWorker, JobResult
from .log import Logger
from .logscan import GameLogClassifier
from .maintenance import (
    PLAN_COUNTING,
    PLAN_DEFERRED,
    PLAN_EXECUTING,
    POLICY_IMMEDIATE,
    REASON_GAME_UPDATE,
    REASON_MANUAL,
    REASON_MODS,
    REASON_SCHEDULED,
    MaintenancePlan,
    countdown_message,
    defer_decision,
    describe_reasons,
    next_threshold,
)
from .metrics import MetricsService, ResourceEvent
from .mods import Generation, ModManager, ModPlan, PreparedMods, read_mods_state, record_mods_failure
from .paths import Paths
from .progress import StartupProgress, format_duration
from .rcon import broadcast as rcon_broadcast
from .remote import S3Store
from .remotequeue import RemoteQueue, RemoteUploader
from .schedule import RestartSchedule, ScheduleState, local_iso, slot_key
from .steam import SteamClient
from .workshop import CollectionCache, ResolutionPolicy, ResolvedCollection, WorkshopClient

STATE_VERSION = 2
TICK_SECONDS = 2.0
# A scheduled backup may delay maintenance, but not indefinitely: the plan keeps
# its deadline, and after this grace the lifecycle proceeds and lets the backup
# lock serialise the two writers.
BACKUP_MAINTENANCE_GRACE = 180.0
# A prepared mod candidate is only useful for a short while; after this it is
# discarded and the normal download path runs.
PREPARED_MODS_MAX_AGE = 6 * 3600
HEALTH_INTERVAL = 15.0
STATE_WRITE_INTERVAL = 5.0
SAVE_MARKERS = ("SaveWorld", "World saved", "Saving world", "Saving game", "SaveGame", "Saved the world")
# Defaults only. The authoritative policy is CRASH_BRAKE_* in Settings; these
# constants exist so a caller without settings (a diagnostic script, an old
# test) still gets the documented 5-crashes-in-30-minutes behaviour.
CRASH_WINDOW = 1800.0
MAX_CRASHES = 5
CRASH_REPORT_LINES = 40
CRASH_REPORT_LIMIT = 10
STARTUP_STAGES = 6
BACKOFF_BASE = 15.0
BACKOFF_MAX = 300.0
SLOT_GRACE_SECONDS = 120.0
DEFER_RETRY_SECONDS = 600.0
DEFER_POLL_SECONDS = 5.0
REMOTE_DRAIN_SECONDS = 15.0


class State(StrEnum):
    BOOTSTRAPPING = "bootstrapping"
    INSTALLING = "installing"
    PREPARING_MODS = "preparing-mods"
    STARTING = "starting"
    READY = "ready"
    DEGRADED = "degraded"
    UPDATING = "updating"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass(frozen=True)
class ModCheckResult:
    """What one background mod check found. The supervisor decides what to do."""

    source: str
    changed: bool
    prepared: PreparedMods | None = None
    signature: Any = None


@dataclass
class RuntimeState:
    version: int = STATE_VERSION
    state: str = State.BOOTSTRAPPING.value
    message: str = ""
    since: float = 0.0
    updated_at: float = 0.0
    started_at: float = 0.0
    pid: int | None = None
    child_pid: int | None = None
    game_pid: int | None = None
    build: str | None = None
    available_build: str | None = None
    players: int | None = None
    max_players: int | None = None
    server_name: str | None = None
    health_ok: bool = False
    health_checked_at: float | None = None
    health_error: str | None = None
    generation: str | None = None
    next_update_check: float | None = None
    next_backup: float | None = None
    next_mod_check: float | None = None
    next_restart: float | None = None
    next_restart_local: str | None = None
    maintenance: dict[str, Any] | None = None
    mods_state: dict[str, Any] | None = None
    notify: dict[str, Any] | None = None
    crashes: int = 0
    query_port: int | None = None
    health_latency: float | None = None
    last_backup_at: float | None = None
    last_backup_ok: bool | None = None
    last_backup_bytes: int | None = None
    last_backup_duration: float | None = None
    remote: dict[str, Any] | None = None
    # Additive performance fields: how late the supervision loop ran, and what
    # the background worker is doing. They are observations, not controls.
    loop_lag: float | None = None
    worker: dict[str, Any] | None = None
    # Additive startup/progress fields: what the runtime is doing right now,
    # readable while it is still doing it (installing, downloading, waiting).
    startup: dict[str, Any] | None = None
    brake: dict[str, Any] | None = None
    game_log: dict[str, Any] | None = None
    # Additive exit accounting: the live PIDs are cleared when the process
    # exits, and the last identity is kept under these explicitly historical
    # fields so a stale PID can never look current again.
    last_game_pid: int | None = None
    last_exit_code: int | None = None
    last_exit_signal: str | None = None
    last_exit_at: float | None = None
    version_string: str = __version__

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class Child:
    """A managed game process with a line-pumping reader thread."""

    def __init__(
        self,
        argv: list[str],
        env: dict[str, str],
        cwd: Path,
        log: Logger,
        *,
        classifier: GameLogClassifier | None = None,
    ) -> None:
        self.argv = argv
        self.env = env
        self.cwd = cwd
        self.log = log
        self.process: subprocess.Popen | None = None
        self.marker_seen = False
        self.last_line = ""
        self.classifier = classifier
        # Bounded tail of the child's own output, kept for crash evidence. The
        # original stream is never suppressed or rewritten; this is a copy.
        self.recent: deque[str] = deque(maxlen=CRASH_REPORT_LINES)
        self._since_report = 0

    def start(self) -> None:
        self.process = subprocess.Popen(
            self.argv,
            cwd=str(self.cwd),
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        threading.Thread(target=self._pump, name="game-log", daemon=True).start()

    def _pump(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        for line in self.process.stdout:
            text = line.rstrip("\n")
            self.last_line = text
            self.recent.append(text)
            if self.classifier is not None:
                self.classifier.feed(text)
                self._since_report += 1
                if self._since_report >= 200:
                    self._since_report = 0
                    self.classifier.report()
            self.log.child("game", line)
            if any(marker in line for marker in SAVE_MARKERS):
                self.marker_seen = True

    def poll(self) -> int | None:
        return self.process.poll() if self.process is not None else None

    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def pid(self) -> int | None:
        return self.process.pid if self.process is not None else None

    def signal_group(self, sig: int) -> None:
        if self.process is None:
            return
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(os.getpgid(self.process.pid), sig)


@dataclass
class Timing:
    now_delay: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    wall: Callable[[], float] = time.time


class Daemon:
    def __init__(
        self,
        settings: Settings,
        paths: Paths,
        log: Logger,
        *,
        timing: Timing | None = None,
        steam: SteamClient | None = None,
        querier: Callable[..., ServerInfo] = default_a2s_query,
        run_forever: bool = True,
        workshop: WorkshopClient | None = None,
        notification: NotificationService | None = None,
        restart_schedule: RestartSchedule | None = None,
        schedule_state: ScheduleState | None = None,
        remote_uploader: RemoteUploader | None = None,
        metrics_service: MetricsService | None = None,
        progress: StartupProgress | None = None,
    ) -> None:
        self.settings = settings
        self.paths = paths
        self.log = log
        # Live progress. Created before anything that can emit, so the Steam
        # client and the mod manager can report through it.
        self.progress = progress or StartupProgress(log)
        self.progress.on_update = self._publish_startup
        self.game_log = GameLogClassifier(log)
        # Shared with ModManager: SteamCMD calls (metadata, Workshop, install)
        # share state, so a background check can never overlap an update.
        self._steam_lock = threading.Lock()
        self.timing = timing or Timing()
        self.steam = steam or SteamClient(
            settings,
            paths,
            log,
            reporter=self.progress,
            should_stop=lambda: self.stop_requested,
        )
        self.mod_manager = ModManager(
            settings,
            paths,
            self.steam,
            log,
            download_lock=self._steam_lock,
            progress=self.progress,
        )
        self.backups = BackupManager(settings, paths, log)
        self.querier = querier
        self.run_forever = run_forever
        self.workshop = workshop or WorkshopClient(
            timeout=float(min(30, max(5, settings.steam_timeout // 10))),
            retries=min(2, settings.steam_retries),
        )
        self.notification = notification
        if self.notification is None and settings.discord_webhook_url:
            self.notification = NotificationService(
                NotifyConfig.from_settings(settings), log=log
            )
        self.timezone = ZoneInfo(settings.tz)
        self.schedule = restart_schedule or RestartSchedule(
            times=settings.restart_schedule,
            days=settings.restart_days,
            timezone=self.timezone,
        )
        self.schedule_state = schedule_state or ScheduleState(paths.maintenance_state)
        self.schedule_state.load()
        self.next_slot: datetime | None = None

        self.state = RuntimeState()
        self.child: Child | None = None
        self.xvfb: subprocess.Popen | None = None
        self.stop_requested = False
        self.stop_signal: str | None = None
        self.config_result = ConfigResult()
        self.generation: Generation | None = None
        self.crashes: list[float] = []
        self.backoff_until: float = 0.0
        self.next_health = 0.0
        self.next_update_check = 0.0
        self.next_backup = 0.0
        self.next_mod_check = 0.0
        self.next_state_write = 0.0
        self.update_requested = False
        self.tick_seconds = TICK_SECONDS
        self.health_interval = float(settings.health_interval)
        self.started_at = 0.0
        self.crash_loop_locked = False
        self.plan: MaintenancePlan | None = None
        self.last_plan_state: str | None = None
        self.last_defer_check = 0.0
        self.last_request_id: str | None = None
        self.last_mod_plan: ModPlan | None = None
        self.last_collection: ResolvedCollection | None = None
        self._state_lock = threading.RLock()
        # One background job at a time, for work that must not block health,
        # crash handling or shutdown. Lifecycle changes stay on this thread.
        self.worker = BackgroundWorker(log, on_drop=self._release_job_result)
        self.prepared_mods: PreparedMods | None = None
        self._last_loop_mono = 0.0
        self._backup_deferred_since: float | None = None
        # Restart-guard accounting: an exit caused by our own stop request is
        # planned and must never count as a crash, and a stop whose world save
        # could not be confirmed must carry that doubt into the final report.
        self._planned_exit = False
        self._save_confirmed: bool | None = None
        # One authoritative policy: CRASH_BRAKE_* settings, with the documented
        # 5/30-minute defaults when the operator did not set them.
        self.brake = CrashBrake(
            paths.crash_state,
            log,
            window=float(settings.crash_brake_window_seconds),
            max_crashes=int(settings.crash_brake_max_crashes),
            enabled=bool(settings.crash_brake_enabled),
        )
        # Operator reset requests already handled in this process. Coalescing is
        # by request id so two CLI invocations cannot launch two games.
        self._handled_requests: deque[str] = deque(maxlen=64)
        self._reset_request_id: str | None = None
        self._reset_outcome: str | None = None
        self.remote_queue: RemoteQueue | None = None
        self.remote_uploader: RemoteUploader | None = remote_uploader
        self.metrics_service: MetricsService | None = metrics_service
        self._build_optional_subsystems()

    # ------------------------------------------------------------------
    # optional subsystems (remote uploads, metrics)
    # ------------------------------------------------------------------
    def _build_optional_subsystems(self) -> None:
        """Wire the opt-in features. Disabled features allocate nothing."""
        if self.settings.remote.enabled and self.remote_uploader is None:
            self.remote_queue = RemoteQueue(
                self.paths.remote_queue,
                self.log,
                max_backlog=self.settings.remote.max_backlog,
            )
            store = S3Store(self.settings.remote, self.log)
            cipher = None
            if self.settings.encryption.enabled:
                cipher = AgeCipher(self.settings.encryption, self.log)
                try:
                    cipher.require()
                except Exception as error:  # fail closed, but keep the game running
                    self.log.error(
                        "client-side encryption is enabled but unavailable; uploads will fail closed",
                        reason=getattr(error, "message", str(error)),
                        hint=getattr(error, "hint", "") or "install age and set a valid recipient",
                    )
            self.remote_uploader = RemoteUploader(
                self.settings.remote,
                self.paths,
                self.log,
                self.remote_queue,
                store,
                cipher,
                on_status=lambda stats: self._publish(remote=stats),
                on_event=self._remote_event,
            )
            # Pending uploads must survive local retention until verified.
            self.backups.protect_provider = self.remote_queue.protected_paths
        if (
            self.metrics_service is None
            and (self.settings.metrics.enabled or self.settings.resources.any_warning)
        ):
            self.metrics_service = MetricsService(
                self.settings.metrics,
                self.settings.resources,
                self.paths,
                self.log,
                state_provider=lambda: self.state.as_dict(),
                remote_provider=(
                    (lambda: self.remote_uploader.status()) if self.remote_uploader is not None else None
                ),
                on_event=self._resource_event,
            )

    def _start_observability(self) -> None:
        if self.remote_uploader is not None:
            self.remote_uploader.start()
        if self.metrics_service is not None:
            self.metrics_service.start()

    def _stop_observability(self) -> None:
        if self.metrics_service is not None:
            self.metrics_service.stop()
        if self.remote_uploader is not None:
            self.remote_uploader.stop(drain=REMOTE_DRAIN_SECONDS)
            self._publish(remote=self.remote_uploader.status())
            # The final status must reach disk even if a write happened <5s ago.
            self._write_state(force=True)

    def _remote_event(self, kind: str, title: str, message: str) -> None:
        try:
            self._notify(
                kind,
                "remote",
                title,
                message,
                severity="warning" if "failed" in title.lower() else "info",
                fields=self._common_fields(),
            )
        except Exception:  # pragma: no cover - notifications must never break uploads
            self.log.debug("could not emit a remote notification")

    def _resource_event(self, event: ResourceEvent) -> None:
        try:
            self._notify(
                "resource-warning" if event.active else "resource-recovered",
                "resource",
                "Resource warning" if event.active else "Resource recovered",
                event.message,
                severity="warning" if event.active else "info",
                fields=self._common_fields(),
                dedupe_key=f"resource:{event.kind}:{event.active}",
            )
        except Exception:  # pragma: no cover - notifications are best effort
            self.log.debug("could not emit a resource notification")

    def _create_backup(self, reason: str) -> ArchiveInfo | None:
        """Create, record and (when configured) queue one backup for upload."""
        started = time.monotonic()
        try:
            info = self.backups.create(reason=reason)
        except BackupError:
            self._publish(last_backup_at=self.timing.wall(), last_backup_ok=False)
            raise
        duration = round(time.monotonic() - started, 2)
        self._publish(
            last_backup_at=self.timing.wall(),
            last_backup_ok=True,
            last_backup_bytes=info.size if info is not None else None,
            last_backup_duration=duration,
        )
        if info is not None and self.remote_uploader is not None:
            queued = self.remote_uploader.enqueue(info)
            if queued is None and self.settings.remote.queues(reason):
                self.log.warn(
                    "backup was not queued for offsite upload",
                    archive=info.path.name,
                    reason=reason,
                    hint="check BACKUP_REMOTE_MAX_BACKLOG and the queue status",
                )
        return info

    # ------------------------------------------------------------------
    # state reporting
    # ------------------------------------------------------------------
    def _publish_startup(self) -> None:
        """Publish the live startup block. Called from the progress reporter."""
        if getattr(self, "state", None) is None:  # pragma: no cover - early emit
            return
        self._publish(startup=self.progress.snapshot())

    def _brake_snapshot(self, *, state: Any = None) -> dict[str, Any]:
        """The brake facts an operator needs, in one stable shape."""
        current = self.brake.current() if state is None else state
        policy = self.brake.policy
        return {
            "enabled": policy["enabled"],
            "locked": current.locked,
            "crashes": len(current.crashes),
            "max_crashes": policy["max_crashes"],
            "window_seconds": policy["window_seconds"],
            "locked_at": current.locked_at,
            "reason": current.reason,
            "crashes_in_window": sorted(current.crashes),
            "next_attempt_after": self.backoff_until or None,
            "last_reset_at": current.last_reset_at,
            "last_reset_request": current.last_reset_request,
            "resets": current.resets,
            "reset_outcome": self._reset_outcome,
        }

    def _publish_brake(self) -> None:
        snapshot = self._brake_snapshot()
        self._publish(brake=snapshot, crashes=snapshot["crashes"])

    def _enter(self, state: State, message: str = "", **extra: Any) -> None:
        with self._state_lock:
            if self.state.state != state.value or message != self.state.message:
                if message:
                    self.log.info(f"state: {state.value}", detail=message)
                else:
                    self.log.info(f"state: {state.value}")
            self.state.state = state.value
            self.state.message = message
            self.state.since = self.timing.wall()
            for key, value in extra.items():
                if hasattr(self.state, key):
                    setattr(self.state, key, value)
            self._write_state(force=True)

    def _publish(self, **fields: Any) -> None:
        with self._state_lock:
            for key, value in fields.items():
                if hasattr(self.state, key):
                    setattr(self.state, key, value)
            self._write_state()

    def _write_state(self, force: bool = False) -> None:
        # The background worker publishes fields too; one writer at a time keeps
        # the temporary state file from being replaced underneath another write.
        with self._state_lock:
            now = self.timing.now_delay()
            if not force and now < self.next_state_write:
                return
            self.next_state_write = now + STATE_WRITE_INTERVAL
            self.state.updated_at = self.timing.wall()
            self.state.pid = os.getpid()
            # A PID is only "live" while the process is. Reporting a dead
            # child's PID as current is what made a crashed server look running.
            self.state.child_pid = (
                self.child.pid() if self.child is not None and self.child.alive() else None
            )
            if self.state.child_pid is None and self.state.game_pid is not None:
                # The managed process is gone. Keep its identity under the
                # explicitly historical field so a stale PID can never be read
                # as the live server (that is what made a dead server look
                # running after the crash-loop brake engaged).
                self.state.last_game_pid = self.state.game_pid
                self.state.last_exit_at = self.state.last_exit_at or self.timing.wall()
                self.state.game_pid = None
            if self.notification is not None:
                self.state.notify = self.notification.status()
            target = self.paths.state_file
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_suffix(".json.tmp")
                temporary.write_text(json.dumps(self.state.as_dict(), indent=2) + "\n", encoding="utf-8")
                os.replace(temporary, target)
            except OSError as error:  # pragma: no cover - state file is best effort
                self.log.debug("cannot write state file", error=str(error))

    # ------------------------------------------------------------------
    # entry points
    # ------------------------------------------------------------------
    def serve(self) -> int:
        try:
            self.paths.ensure()
        except OSError as error:
            self.log.error("cannot create runtime directories", error=str(error))
            return 1

        self._install_signal_handlers()
        self._enter(State.BOOTSTRAPPING, "starting runtime", started_at=self.timing.wall())

        lifecycle = self.paths.locks_dir / "lifecycle.lock"
        try:
            with file_lock(lifecycle, timeout=1.0):
                self.log.info(
                    "conand starting",
                    version=__version__,
                    root=str(self.paths.root),
                    tz=self.settings.tz,
                )
                self._log_environment()
                self._start_notifications()
                self._init_schedule()
                self._start_observability()
                self.worker.start()
                try:
                    return self._run_locked()
                finally:
                    self.worker.stop(timeout=5.0)
        except TimeoutError:
            self.log.error(
                "another instance already owns this volume",
                hint="stop the other container before starting a second one on the same volumes",
            )
            self._enter(State.FAILED, "lifecycle lock is held by another process")
            return 1
        finally:
            self._stop_observability()
            self._cleanup()
            self._stop_notifications()

    def _run_locked(self) -> int:
        self.progress.begin(STARTUP_STAGES)
        try:
            if not self._startup_preflight():
                return self._paused_until_reset()
            if not self._prepare_install():
                return 1
            if self.stop_requested:
                return self._finish_stop()
            self._apply_config()
            if self.stop_requested:
                return self._finish_stop()
            self._prepare_mods()
            if self.stop_requested:
                return self._finish_stop()
            if not self._can_launch_existing():
                self.log.error("refusing to launch: the install is not verified")
                self._enter(State.DEGRADED, "install is not verified")
                return 1
            self._launch()
            if not self.run_forever:
                return 0
            self._supervise()
            return self._finish_stop()
        except Interrupted as error:
            # A stop during a long SteamCMD run is a planned shutdown, not a
            # failure: the next start resumes, and no world or game process was
            # touched, so nothing is claimed about a save.
            self.log.info("startup interrupted", reason=error.message)
            self.progress.fail(error.message)
            self._enter(State.STOPPED, "startup interrupted by a stop request")
            return 0
        except (ConfigError, SteamError, VerificationError, ModsError, UpdateError, ProcessError) as error:
            self.log.error("fatal", error=error.message, hint=error.hint or "")
            self.progress.fail(error.message)
            self._enter(State.FAILED, error.message)
            return error.exit_code
        except Exception as error:  # pragma: no cover - defensive
            self.log.error("unexpected failure", error=repr(error))
            self.progress.fail(repr(error))
            self._enter(State.FAILED, repr(error))
            return 1

    def _startup_preflight(self) -> bool:
        """Stage 1: prove the runtime owns the volume and can act before acting.

        Returns False when a persisted crash lockout ends the launch; that is a
        deliberate stop, not an error, so the container stays inspectable.
        """
        free = free_gb(self.paths.root)
        brake = self.brake.prune()
        self._publish_brake()
        if brake.locked:
            self.progress.stage(
                "Preflight",
                f"crash brake engaged | {len(brake.crashes)} crash(es) in "
                f"{int(self.brake.window / 60)} min | refusing to launch",
            )
            self.log.error(
                "crash-loop brake is engaged; refusing to launch",
                crashes=len(brake.crashes),
                reason=brake.reason,
                hint=(
                    "fix the cause, then run `conand crash-brake reset --resume` "
                    "(one command, no container restart needed)"
                ),
            )
            self._enter(State.DEGRADED, "crash loop; automation stopped")
            self._notify(
                "crash-loop",
                "crash",
                "Crash loop brake engaged",
                "The runtime stopped launching after repeated crashes. "
                "Nothing will start until an operator resets the brake with "
                "`conand crash-brake reset --resume`.",
                severity="error",
                fields=self._common_fields(Crashes=str(len(brake.crashes))),
                dedupe_key=f"crash-brake:{int(brake.locked_at or 0)}",
            )
            return False
        detail_parts = ["permissions OK", f"{free:.1f}GiB free"]
        if not self.brake.enabled:
            detail_parts.append("crash brake disabled by configuration")
        journal = self._read_journal()
        if journal is not None:
            detail_parts.append(f"interrupted update journal ({journal.get('phase')})")
        installed = self.steam.installed_build()
        if installed:
            detail_parts.append(f"verified Legacy build {installed}")
        self.progress.stage("Preflight", " | ".join(detail_parts))
        self.log.info(
            "crash-brake policy",
            enabled=self.brake.enabled,
            max_crashes=self.brake.max_crashes,
            window_minutes=int(self.brake.window / 60),
        )
        return True

    def _paused_until_reset(self) -> int:
        """Hold the launch while the brake is engaged, listening for a reset.

        Exiting here used to be the behaviour, and it is what made the incident
        hard to recover from: an auto-healer restarts the container, the next
        process reads the same persisted lock and exits again, and every restart
        is one more failure with no way to reach the supervisor that owns the
        lock. Staying up costs nothing (no game process, no Steam calls), keeps
        ``conand status``/``doctor``/``diagnostics`` useful, and lets
        ``conand crash-brake reset`` be answered by the process that actually
        holds the brake.
        """
        self._enter(State.DEGRADED, "crash loop; automation stopped")
        self.log.warn(
            "the container stays up and keeps listening for a reset request",
            recovery="conand crash-brake reset",
            hint="no game process will be started until an operator clears the brake",
        )
        while not self.stop_requested:
            self._consume_request(self.timing.wall())
            if self.child is not None and self.child.alive():
                # The operator reset the brake and the verified install started.
                self.log.info("resuming supervision after the operator reset")
                self._supervise()
                return self._finish_stop()
            self.progress.tick()
            self.game_log.report()
            self._write_state()
            self.timing.sleep(self.tick_seconds)
        self.log.info("stopped while waiting for an operator reset")
        return 0

    def _log_environment(self) -> None:
        free = free_gb(self.paths.root)
        self.log.info(
            "environment",
            free_disk=f"{free:.1f}GiB",
            game_port=self.settings.game_port,
            query_port=self.settings.query_port,
            auto_update=self.settings.auto_update,
            backups=self.settings.backup_enabled,
            mods="managed" if self.settings.mods.managed else "preserved",
            rcon=self.settings.rcon_enabled,
            collection=self.settings.mods.collection_id,
            schedule=len(self.settings.restart_schedule),
            player_policy=self.settings.maintenance_player_policy,
            notify=self.notification is not None,
            remote="enabled" if self.settings.remote.enabled else "disabled",
            metrics="enabled" if self.settings.metrics.enabled else "disabled",
            encryption="enabled" if self.settings.encryption.enabled else "disabled",
        )

    # ------------------------------------------------------------------
    # notifications and schedule scaffolding
    # ------------------------------------------------------------------
    def _start_notifications(self) -> None:
        if self.notification is None:
            return
        self.notification.start()
        self._publish(notify=self.notification.status())

    def _stop_notifications(self) -> None:
        if self.notification is None:
            return
        self.notification.close(timeout=5.0)

    def _notify(
        self,
        kind: str,
        category: str,
        title: str,
        message: str,
        *,
        severity: str = "info",
        fields: tuple[tuple[str, str], ...] = (),
        dedupe_key: str | None = None,
    ) -> bool:
        if self.notification is None:
            return False
        event = Event(
            kind=kind,
            category=category,
            title=title,
            message=message,
            severity=severity,
            fields=fields,
            dedupe_key=dedupe_key,
            at=self.timing.wall(),
        )
        return self.notification.emit(event)

    def _common_fields(self, **extra: str) -> tuple[tuple[str, str], ...]:
        fields: list[tuple[str, str]] = [("Server", self.settings.server_name)]
        fields.extend((name, value) for name, value in extra.items() if value)
        return tuple(fields)

    def _init_schedule(self) -> None:
        """Record slots missed while the daemon was down and arm the next one.

        A container restart must never replay an overdue restart: any slot that
        passed while this process was not supervising is marked skipped, once.
        """
        if not self.schedule.active:
            self.next_slot = None
            return
        now_wall = self.timing.wall()
        now_dt = datetime.fromtimestamp(now_wall, self.timezone)
        earliest = now_dt - timedelta(days=8)
        last_dt: datetime | None = None
        if self.schedule_state.last_handled_at:
            last_dt = datetime.fromtimestamp(self.schedule_state.last_handled_at, self.timezone)
        # With no persisted state this is a first start, not evidence that eight
        # days of restarts were missed. Only a known last-handled time can prove
        # that a slot passed while the runtime was down.
        missed = (
            [
                slot
                for slot in self.schedule.slots_between(max(earliest, last_dt), now_dt)
                if slot_key(slot) != self.schedule_state.last_slot
            ]
            if last_dt is not None
            else []
        )
        if missed:
            latest = missed[-1]
            self.schedule_state.record(
                latest, result="missed-while-stopped", now=now_wall
            )
            self.log.warn(
                "restart slot missed while the runtime was not running; not catching up",
                slot=slot_key(latest),
                missed=len(missed),
            )
            self._notify(
                "maintenance-skipped",
                "maintenance",
                "Scheduled restart missed",
                f"{len(missed)} scheduled restart slot(s) passed while the runtime was down. "
                "They are skipped rather than replayed; the next slot is unchanged.",
                severity="warning",
                fields=self._common_fields(Slot=slot_key(latest)),
                dedupe_key=f"missed:{slot_key(latest)}",
            )
        self.next_slot = self.schedule.next_slot(now_dt)
        self._publish_next_restart()
        if self.next_slot is not None:
            self.log.info(
                "restart schedule armed",
                next_slot=slot_key(self.next_slot),
                policy=self.settings.maintenance_player_policy,
            )

    def _publish_next_restart(self) -> None:
        epoch = self.next_slot.timestamp() if self.next_slot is not None else None
        self._publish(
            next_restart=epoch,
            next_restart_local=local_iso(epoch, self.timezone) if epoch is not None else None,
        )

    def _advance_slot(self, now_wall: float) -> None:
        now_dt = datetime.fromtimestamp(now_wall, self.timezone)
        self.next_slot = self.schedule.next_slot(now_dt)
        self._publish_next_restart()

    # ------------------------------------------------------------------
    # maintenance
    # ------------------------------------------------------------------
    def _maintenance_tick(self) -> None:
        now_wall = self.timing.wall()
        self._consume_request(now_wall)

        warn_window = max(self.settings.maintenance_warn_minutes, default=0) * 60
        if (
            (self.plan is None or not self.plan.active)
            and self.next_slot is not None
            and now_wall + 0.5 >= self.next_slot.timestamp() - warn_window
        ):
            slot = self.next_slot
            overdue = now_wall - slot.timestamp()
            if overdue > SLOT_GRACE_SECONDS:
                self.schedule_state.record(slot, result="missed-while-running", now=now_wall)
                self.log.warn(
                    "restart slot passed while the runtime was busy or suspended; skipping it",
                    slot=slot_key(slot),
                    overdue_seconds=int(overdue),
                )
                self._advance_slot(now_wall)
            else:
                self._create_scheduled_plan(slot, now_wall)

        if self.plan is not None and self.plan.active:
            self._advance_plan(now_wall)

        self._publish(
            maintenance=self.plan.as_dict(now_wall) if self.plan is not None else None,
            mods_state=read_mods_state(self.paths),
        )
        plan_state = self.plan.state if self.plan is not None else None
        if plan_state != self.last_plan_state:
            # A plan transition is a state event, not a periodic sample: persist
            # it immediately so `conand status` never shows a stale plan.
            self.last_plan_state = plan_state
            self._write_state(force=True)

    def _create_scheduled_plan(self, slot: datetime, now_wall: float) -> MaintenancePlan:
        plan = MaintenancePlan.create(
            [REASON_SCHEDULED],
            due_at=slot.timestamp(),
            now=now_wall,
            policy=self.settings.maintenance_player_policy,
            scheduled_slot=slot_key(slot),
        )
        self.plan = plan
        # Status should show the *next* slot while this plan is being handled.
        self.next_slot = self.schedule.next_slot(slot)
        self._publish_next_restart()
        self.log.info(
            "maintenance planned",
            reasons=plan.reason_text,
            due=slot_key(slot),
            policy=plan.policy,
        )
        self._notify(
            "maintenance-planned",
            "maintenance",
            "Scheduled restart planned",
            f"{plan.reason_text} at {slot_key(slot)}.",
            fields=self._common_fields(Local_time=slot_key(slot), Policy=plan.policy),
            dedupe_key=f"planned:{plan.plan_id}",
        )
        return plan

    def _request_maintenance(
        self,
        reasons: list[str],
        *,
        due_at: float | None = None,
        policy: str | None = None,
        note: str = "",
    ) -> MaintenancePlan:
        """Ask the single owner for one maintenance plan; coalesce with any pending one."""
        now_wall = self.timing.wall()
        if self.plan is not None and self.plan.active:
            added = self.plan.add_reasons(reasons)
            if note and not self.plan.note:
                self.plan.note = note
            if added:
                self.log.info(
                    "maintenance reasons merged",
                    plan=self.plan.plan_id,
                    reasons=describe_reasons(added),
                )
                self._notify(
                    "maintenance-planned",
                    "maintenance",
                    "Maintenance updated",
                    f"{describe_reasons(self.plan.reasons)} will share one restart.",
                    fields=self._common_fields(Plan=self.plan.plan_id),
                    dedupe_key=f"merged:{self.plan.plan_id}:{','.join(self.plan.reasons)}",
                )
            self._publish(maintenance=self.plan.as_dict(now_wall))
            return self.plan
        plan = MaintenancePlan.create(
            reasons,
            due_at=now_wall if due_at is None else due_at,
            now=now_wall,
            policy=policy or self.settings.maintenance_player_policy,
        )
        plan.note = note
        self.plan = plan
        self.log.info(
            "maintenance planned",
            reasons=plan.reason_text,
            due=local_iso(plan.due_at, self.timezone),
            policy=plan.policy,
        )
        self._notify(
            "maintenance-planned",
            "maintenance",
            "Maintenance planned",
            f"{plan.reason_text}. The server will stop once and come back.",
            fields=self._common_fields(
                Due=local_iso(plan.due_at, self.timezone) or "now",
                Policy=plan.policy,
                Note=note,
            ),
            dedupe_key=f"planned:{plan.plan_id}",
        )
        self._publish(maintenance=plan.as_dict(now_wall))
        return plan

    def _advance_plan(self, now_wall: float) -> None:
        plan = self.plan
        if plan is None:
            return
        if self.stop_requested:
            plan.mark_cancelled("container shutdown requested")
            self.log.info("maintenance cancelled by container shutdown", plan=plan.plan_id)
            self._finish_plan(plan, now_wall, "cancelled by container shutdown")
            return
        if plan.state in (PLAN_COUNTING, "planned"):
            remaining = plan.due_at - now_wall
            if remaining > 0:
                plan.state = PLAN_COUNTING
                self._countdown(plan, remaining)
                return
            self._due(plan, now_wall)
            return
        if plan.state == PLAN_DEFERRED:
            if now_wall - self.last_defer_check < DEFER_POLL_SECONDS:
                return
            self.last_defer_check = now_wall
            players = self._fresh_players()
            plan.player_count = players
            decision = defer_decision(
                policy=plan.policy,
                players=players,
                now=now_wall,
                deadline=plan.deadline,
                force_after_defer=self.settings.maintenance_force_after_defer,
                attempts=plan.attempts,
            )
            if decision in ("execute", "force"):
                why = (
                    "the server is empty"
                    if decision == "execute"
                    else "the deferral deadline was reached and forcing is enabled"
                )
                self._execute_plan(now_wall, why)
            elif decision == "requeue":
                plan.attempts += 1
                plan.due_at = now_wall + DEFER_RETRY_SECONDS
                plan.deadline = plan.due_at + self.settings.maintenance_max_defer_seconds
                plan.state = PLAN_COUNTING
                plan.result = "requeued"
                self.log.warn(
                    "deferral deadline reached with players online; requeueing once",
                    retry_seconds=int(DEFER_RETRY_SECONDS),
                    attempt=plan.attempts,
                )
                self._notify(
                    "maintenance-deferred",
                    "maintenance",
                    "Maintenance requeued",
                    f"The server was not empty at the deferral deadline. Retrying in "
                    f"{int(DEFER_RETRY_SECONDS // 60)} minutes; forcing is "
                    f"{'enabled' if self.settings.maintenance_force_after_defer else 'disabled'}.",
                    severity="warning",
                    fields=self._common_fields(Players=str(players) if players is not None else "unknown"),
                    dedupe_key=f"requeue:{plan.plan_id}",
                )
            elif decision == "skip":
                plan.mark_skipped(
                    "still not empty at the deferral deadline; skipped until the next slot"
                )
                self.log.warn(
                    "maintenance skipped: the server never became empty",
                    players=players if players is not None else "unknown",
                )
                self._notify(
                    "maintenance-skipped",
                    "maintenance",
                    "Maintenance skipped",
                    "The server never became empty before the deferral deadline. "
                    "Nothing was restarted; the next scheduled slot is unchanged.",
                    severity="warning",
                    fields=self._common_fields(Players=str(players) if players is not None else "unknown"),
                    dedupe_key=f"skip:{plan.plan_id}",
                )
                self._finish_plan(plan, now_wall, "skipped: server not empty")

    def _due(self, plan: MaintenancePlan, now_wall: float) -> None:
        players: int | None = None
        if plan.policy != POLICY_IMMEDIATE:
            players = self._fresh_players()
            plan.player_count = players
        decision = defer_decision(
            policy=plan.policy,
            players=players,
            now=now_wall,
            deadline=now_wall + self.settings.maintenance_max_defer_seconds,
            force_after_defer=self.settings.maintenance_force_after_defer,
            attempts=plan.attempts,
        )
        if decision in ("execute", "force"):
            self._execute_plan(now_wall, "due")
            return
        if decision == "wait":
            plan.state = PLAN_DEFERRED
            plan.deadline = now_wall + self.settings.maintenance_max_defer_seconds
            self.last_defer_check = now_wall
            self.log.warn(
                "maintenance deferred: the server is not empty",
                players=players if players is not None else "unknown",
                policy=plan.policy,
                deadline=local_iso(plan.deadline, self.timezone),
            )
            self._notify(
                "maintenance-deferred",
                "maintenance",
                "Maintenance deferred",
                f"{plan.reason_text} is waiting for an empty server. "
                + (
                    "The deferral deadline is "
                    + str(local_iso(plan.deadline, self.timezone))
                    + "."
                    if plan.deadline
                    else ""
                ),
                fields=self._common_fields(
                    Players=str(players) if players is not None else "unknown",
                    Policy=plan.policy,
                ),
                dedupe_key=f"deferred:{plan.plan_id}",
            )
            return
        # A zero-length deadline lands here immediately.
        plan.mark_skipped("deferral deadline reached without an empty server")
        self._finish_plan(plan, now_wall, "skipped: deferral expired")

    def _countdown(self, plan: MaintenancePlan, remaining: float) -> None:
        if not plan.scheduled_slot or not self.settings.rcon_enabled:
            return
        thresholds = self.settings.maintenance_warn_minutes
        if not thresholds:
            return
        threshold = next_threshold(remaining, thresholds, plan.thresholds_sent)
        if threshold is None:
            return
        message = countdown_message(threshold, plan.reasons)
        try:
            rcon_broadcast(
                "127.0.0.1",
                self.settings.rcon_port,
                self.settings.rcon_password,
                message,
                timeout=3.0,
            )
            self.log.info("countdown announced over RCON", minutes=threshold, plan=plan.plan_id)
        except RconError as error:
            self.log.warn("could not announce the countdown over RCON", reason=error.message)
        # Announce once per threshold even if RCON failed: retrying every tick
        # would turn a broken plugin into a message flood.
        for value in thresholds:
            if value >= threshold and value not in plan.thresholds_sent:
                plan.thresholds_sent.append(value)
        self._notify(
            "countdown",
            "countdown",
            f"Restart in {threshold} minute{'s' if threshold != 1 else ''}",
            message,
            fields=self._common_fields(Plan=plan.plan_id),
            dedupe_key=f"countdown:{plan.plan_id}:{threshold}",
        )

    def _fresh_players(self) -> int | None:
        """Live player count. Unknown stays unknown; it is never treated as zero."""
        try:
            info = self.querier(
                "127.0.0.1",
                self.config_result.query_port,
                timeout=3.0,
                attempts=1,
            )
        except A2SError as error:
            self.log.warn(
                "cannot determine the player count; treating it as unknown",
                reason=error.message,
            )
            self._publish(players=None, max_players=None)
            return None
        self._publish(players=info.players, max_players=info.max_players)
        return info.players

    def _execute_plan(self, now_wall: float, why: str) -> None:
        plan = self.plan
        if plan is None:  # pragma: no cover - only called with a plan
            return
        # Never start a backup and a lifecycle stop at the same time: the two
        # writers would contend for the same lock and the same disk. Wait for the
        # worker briefly, then let the backup lock serialise the rest.
        if self.worker.current == BACKUP:
            if self._backup_deferred_since is None:
                self._backup_deferred_since = now_wall
                self.log.info(
                    "maintenance waiting for the running scheduled backup",
                    job=self.worker.current,
                )
            if now_wall - self._backup_deferred_since < BACKUP_MAINTENANCE_GRACE:
                return
            self.log.warn(
                "scheduled backup is still running; proceeding and letting the backup lock serialise",
                job=self.worker.current,
            )
        self._backup_deferred_since = None
        plan.mark_executing(now_wall)
        self._publish(maintenance=plan.as_dict(now_wall))
        reasons = list(plan.reasons)
        label = describe_reasons(reasons)
        self.log.info("maintenance starting", reasons=label, why=why)
        self._enter(State.STOPPING, f"maintenance: {label}")
        try:
            clean = self._stop_game(f"maintenance: {label}")
            # A game-update plan takes its own pre-update backup inside
            # _update_now; taking a second one here would double the I/O for the
            # same shutdown. A pure restart/update-check plan backs up here.
            if (
                self.settings.backup_enabled
                and self.backups.has_world()
                and REASON_GAME_UPDATE not in reasons
            ):
                reason = "pre-restart" if REASON_SCHEDULED in reasons else "pre-update"
                try:
                    info = self._create_backup(reason)
                except BackupError as error:
                    self.log.warn("pre-maintenance backup failed", reason=error.message)
                    self._notify(
                        "backup-failed",
                        "backup",
                        "Backup failed",
                        error.message,
                        severity="error",
                        fields=self._common_fields(Operation=label),
                        dedupe_key=f"backup-failed:{plan.plan_id}",
                    )
                else:
                    if info is not None:
                        self._notify(
                            "backup-created",
                            "backup",
                            "Backup created",
                            f"{reason} backup written before maintenance.",
                            fields=self._common_fields(
                                Archive=info.path.name,
                                Size=f"{info.size} bytes",
                            ),
                            dedupe_key=f"backup:{info.sha256[:12]}",
                        )
            if REASON_GAME_UPDATE in reasons:
                if self._check_for_update():
                    self._notify(
                        "game-update-applied",
                        "update",
                        "Game update applied",
                        "The Legacy server depot was updated and verified.",
                        fields=self._common_fields(Plan=plan.plan_id),
                        dedupe_key=f"updated:{plan.plan_id}",
                    )
                elif not self._legacy_ready():
                    raise UpdateError(
                        "the update failed and the install is no longer verified",
                        hint="check the container log; do not delete the volume",
                    )
            reasons_now = list(plan.reasons)
            wants_mods = (
                REASON_MODS in reasons_now
                or bool(self.settings.mods_check_interval)
                or (self.settings.mods_update_check and self.settings.mods.managed)
            )
            if wants_mods:
                self._prepare_mods()
            if self.stop_requested:
                plan.mark_cancelled("container shutdown requested during maintenance")
                return
            self._launch()
            plan.mark_done(f"{label} completed" + ("" if clean else "; world save was not confirmed"))
            self.log.info("maintenance completed", reasons=label)
            self._notify(
                "maintenance-completed",
                "maintenance",
                "Maintenance completed",
                f"{label} finished; the server is starting.",
                fields=self._common_fields(Plan=plan.plan_id),
                dedupe_key=f"done:{plan.plan_id}",
            )
        except ConanError as error:
            plan.mark_failed(error.message)
            self.log.error("maintenance failed", reason=error.message)
            self._notify(
                "maintenance-failed",
                "maintenance",
                "Maintenance failed",
                error.message,
                severity="error",
                fields=self._common_fields(Plan=plan.plan_id),
                dedupe_key=f"failed:{plan.plan_id}",
            )
            self._enter(State.DEGRADED, f"maintenance failed: {error.message}")
            if (
                not self.stop_requested
                and (self.child is None or not self.child.alive())
                and self._can_launch_existing()
            ):
                try:
                    self._launch()
                except ProcessError as launch_error:
                    self.log.error("could not relaunch after maintenance", reason=launch_error.message)
        finally:
            self._finish_plan(plan, self.timing.wall(), plan.result or plan.state)

    def _finish_plan(self, plan: MaintenancePlan, now_wall: float, result: str) -> None:
        if plan.scheduled_slot:
            try:
                slot = datetime.fromisoformat(plan.scheduled_slot)
            except ValueError:  # pragma: no cover - slot keys are generated internally
                slot = None
            if slot is not None:
                self.schedule_state.record(
                    slot, result=result, plan_id=plan.plan_id, now=now_wall
                )
        self._publish(
            maintenance=plan.as_dict(now_wall),
            mods_state=read_mods_state(self.paths),
        )

    def _consume_request(self, now_wall: float) -> None:
        path = self.paths.maintenance_request
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.log.warn("ignoring an unreadable maintenance request")
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            return
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        request_id = str(data.get("request_id") or "")
        if not request_id or request_id == self.last_request_id:
            return
        action = str(data.get("action") or "restart")
        if action == "crash-brake-reset":
            # This action is *not* deduplicated by last_request_id: a second
            # reset after a new crash is legitimate, and coalescing is by
            # request id inside _reset_crash_brake.
            if request_id in self._handled_requests:
                return
            reason = str(data.get("reason") or "").strip()[:200] or "operator reset"
            self._reset_crash_brake(request_id, reason)
            return
        self.last_request_id = request_id
        if action == "cancel":
            if self.plan is not None and self.plan.active and self.plan.state != PLAN_EXECUTING:
                self.plan.mark_cancelled("cancelled by operator request")
                self.log.info("maintenance cancelled by operator request", plan=self.plan.plan_id)
                self._notify(
                    "maintenance-skipped",
                    "maintenance",
                    "Maintenance cancelled",
                    "An operator cancelled the pending maintenance plan.",
                    fields=self._common_fields(Plan=self.plan.plan_id),
                    dedupe_key=f"cancel:{self.plan.plan_id}",
                )
                self._finish_plan(self.plan, now_wall, "cancelled-by-operator")
            else:
                self.log.info("cancel request ignored: no maintenance is counting down")
            return
        if action != "restart":
            self.log.warn("ignoring a maintenance request with an unknown action", action=action)
            return
        reason = str(data.get("reason") or "").strip()[:200]
        self._request_maintenance(
            [REASON_MANUAL],
            due_at=now_wall,
            policy=POLICY_IMMEDIATE,
            note=reason or "operator request",
        )

    # ------------------------------------------------------------------
    # signals
    # ------------------------------------------------------------------
    def _install_signal_handlers(self) -> None:
        def handler(signum: int, _frame: Any) -> None:
            name = signal.Signals(signum).name
            if self.stop_requested:
                self.log.warn("second stop signal received; escalating on the next tick", signal=name)
                return
            self.log.info("stop requested", signal=name)
            self.stop_requested = True
            self.stop_signal = name

        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(ValueError):  # pragma: no cover - tests run off-thread
                signal.signal(sig, handler)

    # ------------------------------------------------------------------
    # install and update
    # ------------------------------------------------------------------
    def _legacy_ready(self) -> bool:
        installed = self.steam.installed_build()
        if installed is None or not self.paths.exe.is_file() or self.paths.exe.stat().st_size == 0:
            return False
        if not self.paths.marker.is_file():
            return False
        try:
            marked = self.paths.marker.read_text(encoding="utf-8").strip()
        except OSError:
            return False
        return marked == installed

    def _mark_verified(self, build: str) -> None:
        from .ini import write_text_atomic

        write_text_atomic(self.paths.marker, build + "\n", mode=0o640)

    def _read_journal(self) -> dict[str, Any] | None:
        if not self.paths.update_journal.is_file():
            return None
        try:
            return json.loads(self.paths.update_journal.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"phase": "unknown"}

    def _write_journal(self, phase: str, **fields: Any) -> None:
        from .ini import write_text_atomic

        payload = {"phase": phase, "written_at": self.timing.wall(), **fields}
        write_text_atomic(self.paths.update_journal, json.dumps(payload, indent=2) + "\n", mode=0o640)

    def _clear_journal(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.paths.update_journal.unlink()

    def _recover_interrupted_update(self) -> bool:
        """Return True when the install is trustworthy and startup may continue."""
        journal = self._read_journal()
        if journal is None:
            return True
        phase = journal.get("phase")
        expected = str(journal.get("expected") or "")
        self.log.warn("interrupted update detected", phase=phase, expected=expected)
        if expected and self.steam.installed_build() == expected:
            try:
                with self._steam_lock:
                    self.steam.verify_installation(expected)
            except VerificationError as error:
                self.log.error("interrupted update cannot be verified", error=error.message)
                self._enter(State.DEGRADED, "interrupted update: verification failed")
                return False
            self._mark_verified(expected)
            self._clear_journal()
            self.log.info("interrupted update recovered", build=expected)
            return True
        self.log.error(
            "the game install was left half-updated and cannot be verified",
            hint=(
                "restore a backup (conand restore …), or run `conand update --force` "
                "to complete the download before starting"
            ),
        )
        self._enter(State.DEGRADED, "interrupted update left the install unverified; refusing to launch")
        return False

    def _prepare_install(self) -> bool:
        self.paths.config_dir.mkdir(parents=True, exist_ok=True)
        if not self._recover_interrupted_update():
            return False

        if self._legacy_ready():
            installed = self.steam.installed_build()
            self._enter(State.BOOTSTRAPPING, f"verified install present (build {installed})")
            self._publish(build=installed)
            self.progress.stage("Game files", f"installed build {installed} unchanged")
            self.log.info("using verified install", build=installed)
            if self.settings.auto_update and not self.stop_requested:
                self._check_for_update(initial=True)
                if not self._can_launch_existing():
                    # The update touched the install and could not be verified:
                    # launching now would run a half-written depot.
                    return False
            self.next_update_check = self.timing.now_delay() + self.settings.update_interval
            return True

        # No verified install: a download is required.
        self._enter(State.INSTALLING, "no verified install; downloading Legacy branch")
        if free_gb(self.paths.root) < self.settings.disk_min_free_gb:
            raise UpdateError(
                f"not enough free disk space to install: {free_gb(self.paths.root):.1f}GiB available, "
                f"{self.settings.disk_min_free_gb:.0f}GiB required",
            )
        self.progress.stage("Game files", "no verified install | downloading the Legacy branch")
        build = self._resolve_available_build(required=True)
        if build is None:  # pragma: no cover - required=True raises instead
            raise UpdateError("Steam did not report a Legacy build id")
        self._perform_update(build, prior=None)
        return True

    def _resolve_available_build(self, *, required: bool) -> str | None:
        try:
            with self._steam_lock:
                info = self.steam.app_info()
        except SteamError as error:
            if required:
                raise
            self.log.warn("cannot reach Steam; keeping the current install", reason=error.message)
            self._publish(health_error=error.message)
            return None
        self._publish(available_build=info.available_build)
        return info.available_build

    def _check_for_update(self, *, initial: bool = False) -> bool:
        """Return True when an update was applied."""
        installed = self.steam.installed_build()
        available = self._resolve_available_build(required=False)
        if available is None or installed is None:
            return False
        if int(available) <= int(installed):
            if initial:
                self.log.info("install is current", build=installed)
            return False
        self.log.info("update available", installed=installed, available=available)
        return self._update_now(available, prior=installed)

    def _update_now(self, expected: str, *, prior: str | None) -> bool:
        if self.child is not None and self.child.alive():
            self._stop_game("update")
        self._enter(State.UPDATING, f"updating {prior or '?'} -> {expected}", available_build=expected)
        self._write_journal("prepared", expected=expected, prior=prior)
        try:
            if self.settings.backup_enabled and self.backups.has_world():
                try:
                    self._create_backup("pre-update")
                except BackupError as error:
                    self.log.warn("pre-update backup failed; continuing with the update", reason=error.message)

            self._write_journal("installing", expected=expected, prior=prior)
            # A background metadata or Workshop check must not overlap SteamCMD.
            with self._steam_lock:
                self.steam.install_or_update(expected)
                self._write_journal("verifying", expected=expected, prior=prior)
                self.steam.verify_installation(expected)
            self._mark_verified(expected)
            self._clear_journal()
            self._publish(build=expected, available_build=expected)
            self.log.info("install now on build", build=expected)
            return True
        except (SteamError, VerificationError) as error:
            if prior is not None and self._phase_is_safe():
                self.log.error(
                    "update failed before any file was replaced; the previous build is still intact",
                    reason=error.message,
                )
                self._clear_journal()
                self._enter(State.DEGRADED, f"update failed; previous build {prior} still installed")
            else:
                self.log.error(
                    "update failed",
                    reason=error.message,
                    hint="the install may be incomplete; the runtime will not launch it until it verifies",
                )
                self._enter(State.DEGRADED, "update failed; install unverified")
            self._notify(
                "game-update-failed",
                "update",
                "Game update failed",
                error.message,
                severity="error",
                fields=self._common_fields(Expected=expected, Installed=str(prior or "unknown")),
                dedupe_key=f"update-failed:{expected}",
            )
            return False

    def _can_launch_existing(self) -> bool:
        """True when the install on disk is verified and safe to start."""
        journal = self._read_journal()
        if journal is not None and journal.get("phase") not in {"prepared", "verifying"}:
            return False
        return self._legacy_ready()

    def _phase_is_safe(self) -> bool:
        journal = self._read_journal()
        return bool(journal) and journal.get("phase") in {"prepared", "verifying"}

    def _perform_update(self, expected: str, *, prior: str | None) -> None:
        if not self._update_now(expected, prior=prior):
            raise UpdateError(
                f"could not install build {expected}",
                hint="check the container logs; SteamCMD must download the Legacy branch anonymously",
            )

    # ------------------------------------------------------------------
    # configuration and mods
    # ------------------------------------------------------------------
    def _apply_config(self) -> ConfigResult:
        self.log.info("applying configuration")
        result = Configurator(self.settings, self.paths, self.log).apply()
        self.config_result = result
        self._publish(query_port=result.query_port)
        for warning in result.warnings:
            self.log.warn(warning)
        return result

    def _prepare_mods(self, *, require_ready: bool = False) -> Generation | None:
        selection = self.settings.mods
        if not selection.managed:
            # Keep the stage counter honest: no managed list means these stages
            # did not run, and the log says so instead of skipping a number.
            self.progress.stage("Workshop", "no managed mod list | MOD_IDS unset")
            self.progress.stage("Mod generation", "not managed | existing modlist preserved")
            return None
        if require_ready and not self._legacy_ready():
            self.log.debug("mods: skipping until the install verifies")
            return None
        if selection.source == "collection":
            return self._prepare_collection(selection)
        prepared = self.prepared_mods
        if prepared is not None:
            self.prepared_mods = None
            build = self.steam.installed_build()
            reason = self._prepared_rejection(prepared, selection, build)
            if reason is None:
                self._enter(State.PREPARING_MODS, f"{len(selection.ids)} workshop item(s) (prepared)")
                self.progress.stage(
                    "Workshop",
                    f"{len(selection.ids)} requested | reuse candidate from the check phase",
                )
                try:
                    result = self.mod_manager.sync_prepared(selection, prepared)
                except (ModsError, SteamError) as error:
                    self.log.warn(
                        "prepared mod candidate could not be activated; downloading again",
                        reason=error.message,
                    )
                else:
                    shutil.rmtree(prepared.staging, ignore_errors=True)
                    self._mods_applied(result)
                    return result.generation
                finally:
                    shutil.rmtree(prepared.staging, ignore_errors=True)
            else:
                self.log.info("mods: discarding the prepared candidate", reason=reason)
                shutil.rmtree(prepared.staging, ignore_errors=True)
        self._workshop_stage(selection.ids)
        self._enter(State.PREPARING_MODS, f"{len(selection.ids)} workshop item(s)")
        try:
            result = self.mod_manager.sync_with_plan(selection)
        except (ModsError, SteamError) as error:
            if self._mods_failure_keeps_previous(error):
                return None
            raise ModsError(error.message, hint=error.hint) from error
        self._mods_applied(result)
        return result.generation

    def _workshop_stage(self, ids: tuple[int, ...]) -> None:
        """Stage 3 line plus the per-item batch size.

        ``local content`` is a hint, not a verification: it only says SteamCMD
        already holds files for that item, which is why the mod pipeline still
        hashes everything it stages.
        """
        total = len(ids)
        present = 0
        probe = getattr(self.steam, "workshop_item_present", None)
        if probe is not None and total:
            for item in ids:
                try:
                    if probe(item, self.paths.root):
                        present += 1
                except OSError:  # pragma: no cover - an unreadable cache is not fatal
                    continue
        self.progress.expect_items(total, requested=total, order=list(ids), cached=present)
        if not total:
            self.progress.stage("Workshop", "no managed Workshop items")
            return
        pending = total - present
        self.progress.stage(
            "Workshop",
            f"{total} requested | {present} with local content | {pending} require transfer",
        )


    def _prepared_rejection(self, prepared: PreparedMods, selection: ModSelection, build: str | None) -> str | None:
        """Why a retained candidate cannot be used, or ``None`` when it can."""
        if not prepared.matches(selection, build):
            return "the selection or game build changed"
        if not prepared.staging.is_dir():
            return "the staging directory is gone"
        age = time.time() - prepared.created_at
        if prepared.created_at <= 0 or age > PREPARED_MODS_MAX_AGE:
            return f"the candidate is {int(age)}s old"
        return None

    def resolve_collection_selection(self) -> tuple[ModSelection, ResolvedCollection]:
        """Resolve ``MOD_COLLECTION_ID`` into an ordered managed selection.

        Used by the daemon and by the read-only CLI commands. Registry policy is
        applied here, so a caller can never accidentally activate a partial set.
        """
        selection = self.settings.mods
        collection_id = selection.collection_id
        if collection_id is None:
            raise WorkshopError("MOD_COLLECTION_ID is not set")
        resolved = self.workshop.resolve_collection(collection_id)
        for warning in resolved.warnings:
            self.log.warn(warning)
        try:
            CollectionCache(self.paths.collection_cache).store(resolved)
        except OSError as error:  # pragma: no cover - cache is best effort
            self.log.warn("cannot cache the Workshop resolution", reason=str(error))
        policy = ResolutionPolicy(
            allow_empty=self.settings.mod_allow_empty,
            skip_unavailable=self.settings.mod_skip_unavailable,
        )
        ids = policy.apply(resolved)
        for warning in policy.warnings:
            self.log.warn(warning)
        return (
            ModSelection(
                managed=True,
                ids=ids,
                source="collection",
                collection_id=collection_id,
            ),
            resolved,
        )

    def _prepare_collection(self, selection: ModSelection) -> Generation | None:
        collection_id = selection.collection_id
        if collection_id is None:  # pragma: no cover - envcfg guarantees this
            return None
        self._enter(State.PREPARING_MODS, f"workshop collection {collection_id}")
        try:
            chosen, resolved = self.resolve_collection_selection()
        except WorkshopError as error:
            record_mods_failure(
                self.paths,
                error.message,
                source="collection",
                collection_id=collection_id,
            )
            self._notify(
                "mod-update-failed",
                "mods",
                "Workshop collection unavailable",
                error.message,
                severity="error",
                fields=self._common_fields(Collection=str(collection_id)),
                dedupe_key=f"collection-resolve:{collection_id}",
            )
            if self._mods_failure_keeps_previous(error):
                return None
            raise ModsError(
                f"cannot resolve Workshop collection {collection_id}: {error.message}",
                hint=error.hint,
            ) from error
        self.last_collection = resolved
        try:
            result = self.mod_manager.sync_with_plan(chosen)
        except (ModsError, SteamError) as error:
            if self._mods_failure_keeps_previous(error):
                return None
            raise ModsError(error.message, hint=error.hint) from error
        self._mods_applied(result)
        return result.generation

    def _mods_failure_keeps_previous(self, error: ConanError) -> bool:
        """Report a mod failure. Returns True when the previous set can keep running."""
        self._publish(mods_state=read_mods_state(self.paths))
        self._notify(
            "mod-update-failed",
            "mods",
            "Mod update failed",
            error.message,
            severity="error",
            fields=self._common_fields(),
            dedupe_key=f"mod-failure:{error.message[:80]}",
        )
        if self.paths.modlist.is_file():
            self.log.error(
                "mod preparation failed; keeping the previous modlist",
                reason=error.message,
            )
            self._enter(State.DEGRADED, "mod preparation failed; previous mods still active")
            return True
        self.log.error(
            "mod preparation failed and no previous modlist exists",
            reason=error.message,
        )
        self._enter(State.DEGRADED, "mod preparation failed")
        return False

    def _mods_applied(self, result: Any) -> None:
        if result.generation is None:
            return
        self.generation = result.generation
        plan: ModPlan | None = result.plan
        self.last_mod_plan = plan
        self._publish(
            generation=result.generation.generation_id,
            mods_state=read_mods_state(self.paths),
        )
        requested = self.progress.requested or len(self.progress.item_order)
        if requested:
            self.progress.workshop_summary(
                resolved=requested - len(result.skipped),
                total=requested,
                cached=self.progress.cached,
                failed=len(result.skipped),
            )
        self.progress.stage(
            "Mod generation",
            f"verified | activated | {len(result.generation.files)} pak(s) | generation "
            f"{result.generation.generation_id}",
        )
        if plan is not None and plan.has_changes:
            self.log.info(
                "mod change plan",
                added=len(plan.added),
                removed=len(plan.removed),
                reordered=len(plan.reordered),
                changed=len(plan.changed),
                unchanged=len(plan.unchanged),
            )
            self._notify(
                "mod-update-detected",
                "mods",
                "Workshop mods changed",
                f"+{len(plan.added)} added, -{len(plan.removed)} removed, "
                f"{len(plan.changed)} changed, {len(plan.reordered)} reordered; "
                f"{len(plan.unchanged)} unchanged.",
                fields=self._common_fields(Generation=result.generation.generation_id),
                dedupe_key=f"mod-plan:{plan.fingerprint_after}",
            )
        if result.skipped:
            self.log.warn(
                "mods: unusable items were skipped by policy",
                items=", ".join(map(str, result.skipped)),
            )
        self._notify(
            "mod-generation-activated",
            "mods",
            "Mod generation activated",
            f"{len(result.generation.files)} pak file(s) are active in generation "
            f"{result.generation.generation_id}.",
            fields=self._common_fields(
                Source=result.selection.source if result.selection else "manual",
                Paks=str(len(result.generation.files)),
            ),
            dedupe_key=f"generation:{result.generation.generation_id}",
        )

    # ------------------------------------------------------------------
    # game process
    # ------------------------------------------------------------------
    def _xvfb_display(self) -> str:
        return ":99"

    def _ensure_display(self) -> None:
        if not self.settings.xvfb_enabled:
            self.log.info("Xvfb disabled by XVFB_ENABLED")
            return
        display = self._xvfb_display()
        number = display.lstrip(":")
        socket_path = Path(f"/tmp/.X11-unix/X{number}")
        if socket_path.exists():
            self.log.info("X display already available", display=display)
            return
        lock = Path(f"/tmp/.X{number}-lock")
        with contextlib.suppress(FileNotFoundError):
            lock.unlink()
        binary = os.environ.get("CONAND_XVFB_BIN") or "Xvfb"
        argv = [binary, display, "-screen", "0", "1024x768x24", "-nolisten", "tcp"]
        try:
            self.xvfb = subprocess.Popen(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except FileNotFoundError:
            raise ProcessError(
                f"cannot start Xvfb ({binary}); install xvfb or set XVFB_ENABLED=false",
            ) from None
        deadline = self.timing.now_delay() + 10
        while self.timing.now_delay() < deadline:
            if socket_path.exists():
                self.log.info("Xvfb ready", display=display)
                return
            if self.xvfb.poll() is not None:
                raise ProcessError(f"Xvfb exited with {self.xvfb.returncode}")
            self.timing.sleep(0.2)
        raise ProcessError("Xvfb did not create its socket within 10s")

    def _game_environment(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update(
            {
                "WINEPREFIX": str(self.paths.wine),
                "WINEARCH": "win64",
                "WINEDEBUG": env.get("WINEDEBUG", "-all"),
                "WINEDLLOVERRIDES": env.get("WINEDLLOVERRIDES", "mscoree,mshtml="),
                "DISPLAY": env.get("DISPLAY", self._xvfb_display()),
                "TZ": self.settings.tz,
            }
        )
        return env

    def _game_command(self) -> list[str]:
        wine = os.environ.get("CONAND_WINE_BIN") or "wine64"
        argv = [
            wine,
            str(self.paths.exe),
            "-nosteamclient",
            "-game",
            "-server",
            "-log",
            f"-Port={self.config_result.game_port}",
            f"-QueryPort={self.config_result.query_port}",
        ]
        if self.settings.instance:
            argv.append(f"-userdir={self.settings.instance}")
        if self.settings.is_set("MAX_PLAYERS"):
            # Verified on a live Legacy server: [/Script/Engine.GameSession]
            # MaxPlayers in Engine.ini is accepted by the engine but not applied
            # to the running server (A2S kept reporting 40). The launch switch
            # is the one that takes effect, so it is passed explicitly whenever
            # the operator asked for a limit.
            argv.append(f"-MaxPlayers={self.settings.max_players}")
        return argv

    def _launch(self) -> None:
        if self.child is not None and self.child.alive():
            self.log.warn("refusing to launch a second game process")
            return
        self._enter(State.STARTING, "launching game server")
        self.progress.stage("Wine / UE4", "preparing display")
        self.game_log.reset()
        self._ensure_display()
        self.paths.wine.mkdir(parents=True, exist_ok=True)
        self.paths.exe.parent.mkdir(parents=True, exist_ok=True)
        argv = self._game_command()
        self.log.info("launching", argv=" ".join(argv[:2]) + " …", port=self.config_result.game_port)
        self.child = Child(
            argv,
            self._game_environment(),
            self.paths.root,
            self.log,
            classifier=self.game_log,
        )
        try:
            self.child.start()
        except FileNotFoundError:
            self.child = None
            raise ProcessError(
                f"cannot start {argv[0]}; wine is missing from the image",
            ) from None
        self._publish(game_pid=self.child.pid())
        self.next_health = 0.0
        self.started_at = self.timing.now_delay()
        # A fresh process starts fresh exit and save accounting.
        self._planned_exit = False
        self._save_confirmed = None
        self.log.info("game process started", pid=self.child.pid())
        self.progress.note(
            "STARTUP",
            f"process started (pid {self.child.pid()}) | waiting for game query",
        )

    def _world_signature(self) -> tuple[tuple[str, int, int], ...]:
        saved = self.paths.saved_dir
        if not saved.is_dir():
            return ()
        signature = []
        for path in sorted(saved.iterdir()):
            if path.suffix.lower() == ".db" or path.name.endswith((".db-wal", ".db-shm")):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                signature.append((path.name, stat.st_mtime_ns, stat.st_size))
        return tuple(signature)

    def _stop_game(self, reason: str, *, announce: bool = True) -> bool:
        """Stop the game with a bounded signal escalation. Returns clean-save status."""
        child = self.child
        if child is None or not child.alive():
            # Nothing to stop. Report the save state of the last real stop in
            # this run instead of claiming a confirmation that never happened.
            return self._save_confirmed is not False
        # From here the exit is ours: it must never count as a crash.
        self._planned_exit = True
        before = self._world_signature()
        marker_before = child.marker_seen
        self._enter(State.STOPPING, reason)
        if announce and self.settings.rcon_enabled:
            try:
                rcon_broadcast(
                    "127.0.0.1",
                    self.settings.rcon_port,
                    self.settings.rcon_password,
                    f"Server is shutting down ({reason}).",
                    timeout=3.0,
                )
                self.log.info("shutdown announced over RCON")
            except RconError as error:
                self.log.warn("could not announce shutdown over RCON", reason=error.message)

        self.log.info("sending SIGINT to the game process group")
        child.signal_group(signal.SIGINT)
        if self._wait_for_exit(self.settings.shutdown_timeout):
            return self._report_save(before, marker_before)

        self.log.warn("server did not exit after SIGINT; sending SIGTERM", timeout=self.settings.shutdown_timeout)
        child.signal_group(signal.SIGTERM)
        if self._wait_for_exit(self.settings.stop_escalation_timeout):
            return self._report_save(before, marker_before)

        self.log.error("server ignored SIGTERM; sending SIGKILL")
        child.signal_group(signal.SIGKILL)
        self._wait_for_exit(10.0)
        self._publish(health_ok=False, health_error="killed after shutdown timeout")
        self._save_confirmed = False
        self.log.error(
            "world save could not be confirmed: the server was killed",
            hint="restore the newest backup if the world state is wrong",
        )
        return False

    def _consume_planned_exit(self) -> bool:
        """One-shot: True when the last exit was requested by this runtime."""
        if not self._planned_exit:
            return False
        self._planned_exit = False
        return True

    def _wait_for_exit(self, timeout: float) -> bool:
        deadline = self.timing.now_delay() + timeout
        while self.timing.now_delay() < deadline:
            if self.child is not None and self.child.poll() is not None:
                return True
            self.timing.sleep(0.5)
        return self.child is not None and self.child.poll() is not None

    def _report_save(self, before: tuple, marker_before: bool) -> bool:
        child = self.child
        after = self._world_signature()
        changed = after != before
        marker = bool(child and child.marker_seen and not marker_before)
        if changed or marker:
            self._save_confirmed = True
            self.log.info(
                "world saved on shutdown",
                evidence="database write" if changed else "log marker",
                exit_code=child.poll() if child else None,
            )
            return True
        self._save_confirmed = False
        self.log.warn(
            "clean world save could not be confirmed",
            hint="the server exited before writing the database; the newest scheduled backup is the safe fallback",
        )
        return False

    # ------------------------------------------------------------------
    # main loop
    # ------------------------------------------------------------------
    def _supervise(self) -> None:
        assert self.child is not None
        self._enter(State.STARTING, "waiting for the server to answer its query port")
        while not self.stop_requested:
            loop_started = time.monotonic()
            now = self.timing.now_delay()
            # Apply finished background work first, so a result is never stale by
            # more than one tick.
            self._process_jobs()

            if self.child is None:
                # Automatic restarts were stopped after a crash loop. The
                # container stays up so the operator can read the log and act —
                # and it keeps listening for the operator's reset request,
                # because "the process that would clear the brake is the one
                # that stopped handling requests" is precisely the trap the
                # reset command has to avoid.
                self._consume_request(self.timing.wall())
                self.progress.tick()
                self._write_state()
                self._record_loop_lag(loop_started)
                self.timing.sleep(self.tick_seconds)
                continue

            # Reap orphans (we may be PID 1). Our own child is polled first so
            # its exit status is never stolen by a wildcard waitpid.
            exited = self.child.poll()
            self._reap_orphans()

            if exited is not None:
                if self.stop_requested:
                    break
                if self._consume_planned_exit():
                    # An exit caused by a stop we requested ourselves is not a
                    # crash and must not count against the restart guard.
                    self.log.info("game process exited as planned", code=exited)
                    self.child = None
                    self._record_loop_lag(loop_started)
                    continue
                if not self._handle_crash(exited):
                    self.child = None
                self._record_loop_lag(loop_started)
                continue

            if now >= self.next_health:
                self._health_check()
                self.next_health = now + self.health_interval

            self._maybe_start_update_check(now)
            self._maybe_start_mod_check(now)
            self._maybe_start_backup(now)

            self._maintenance_tick()
            self._publish(worker=self.worker.stats())
            self.progress.tick()
            self.game_log.report()
            self._publish(game_log=self.game_log.summary())
            self._write_state()
            self._record_loop_lag(loop_started)
            self.timing.sleep(self.tick_seconds)

        self._enter(State.STOPPING, "shutdown requested")

    def _reap_orphans(self) -> None:
        while True:
            try:
                pid, _status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return
            except OSError as error:  # pragma: no cover - defensive
                if error.errno == errno.ECHILD:
                    return
                return
            if pid == 0:
                return

    def _handle_crash(self, exit_code: int) -> bool:
        """Return True when a restart should be attempted."""
        self._publish(health_ok=False, health_error=f"process exited with {exit_code}")
        signal_name = _signal_name(exit_code)
        self._publish(
            last_exit_code=exit_code,
            last_exit_signal=signal_name,
            last_exit_at=self.timing.wall(),
        )
        if exit_code == 0:
            self.log.warn("game process exited cleanly but unexpectedly")
        else:
            self.log.error("game process exited", code=exit_code, signal=signal_name or "none")
        now = self.timing.now_delay()
        report = self._write_crash_report(exit_code, signal_name)
        count, locked = self.brake.record(
            self.timing.wall(),
            exit_code=exit_code,
            detail=f"{signal_name or exit_code} {report}",
        )
        self._publish_brake()
        self.game_log.report(force=True, reason="the game process exited")
        self._publish(game_log=self.game_log.summary())
        window_minutes = int(self.brake.window / 60)
        if locked:
            self.log.error(
                "crash loop detected; automatic restarts stopped",
                crashes=count,
                window_minutes=window_minutes,
                crash_report=report,
                hint="check the game log and the installed mods, then run "
                "`conand crash-brake reset --resume` (one command; the brake survives "
                "container restarts, the reset does not need one)",
            )
            self.crash_loop_locked = True
            self.progress.fail(f"crash loop: {count} crashes in {window_minutes} min")
            self._enter(State.DEGRADED, "crash loop; automation stopped")
            self._notify(
                "crash-loop",
                "crash",
                "Crash loop detected",
                f"{count} crashes within {window_minutes} minutes; automatic restarts "
                "stopped so the container stays inspectable. The brake is persisted, so an "
                "external restart will not reset it; run `conand crash-brake reset --resume` "
                "after fixing the cause.",
                severity="error",
                fields=self._common_fields(Crash_report=report),
                dedupe_key=f"crash-brake:{int(now)}",
            )
            return False

        delay = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** max(0, count - 1)))
        self.backoff_until = self.timing.wall() + delay
        self.progress.retry_at = self.backoff_until
        self.log.info(
            "restarting after backoff",
            seconds=int(delay),
            attempt=count,
            brake_enabled=self.brake.enabled,
            next_attempt_at=format_duration(delay),
        )
        self._enter(State.DEGRADED, f"waiting {int(delay)}s before restart")
        deadline = now + delay
        while self.timing.now_delay() < deadline and not self.stop_requested:
            # A reset request during the wait must be honoured here too, or the
            # operator waits out the backoff they just cancelled.
            self._consume_request(self.timing.wall())
            self.progress.tick()
            self.timing.sleep(1.0)
        if self.stop_requested:
            return False
        self.backoff_until = 0.0
        self.progress.retry_at = None
        if self.child is not None and self.child.alive():
            # An operator reset already relaunched the server during the wait.
            return True
        if not self._can_launch_existing():
            # The journal says files were being written: running the install now
            # could execute a half-updated depot. Refuse loudly and wait for an
            # operator, exactly like the startup path does.
            self.log.error(
                "refusing to relaunch after the crash: the install is not verified",
                hint="check the update journal; run `conand update --force` or restore a backup",
            )
            self._enter(State.DEGRADED, "install is not verified; not restarting")
            return False
        try:
            self._launch()
            return True
        except ProcessError as error:
            self.log.error("relaunch failed", reason=error.message)
            self._enter(State.DEGRADED, "relaunch failed")
            return False

    # ------------------------------------------------------------------
    # crash evidence and operator recovery
    # ------------------------------------------------------------------
    def _write_crash_report(self, exit_code: int, signal_name: str | None) -> str:
        """Write one bounded, redacted crash report. Returns its file name.

        The report is evidence, not a diagnosis: it records what the runtime
        observed (phase, uptime, exit status, last log lines, cgroup counters,
        A2S freshness, build and generation) and never claims a cause it cannot
        prove. Reports are kept when the brake is reset or disabled.
        """
        directory = self.paths.state_dir / "crash-reports"
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:  # pragma: no cover - disk full / permissions
            self.log.warn("cannot create the crash-report directory", reason=str(error))
            return "no-report"
        stamp = int(self.timing.wall())
        name = f"crash-{stamp}-{exit_code}.json"
        child = self.child
        recent = list(child.recent) if child is not None else []
        report = {
            "schema": 1,
            "at": self.timing.wall(),
            "state": self.state.state,
            "message": self.state.message,
            "uptime_seconds": round(self.timing.now_delay() - self.started_at, 1)
            if self.started_at
            else None,
            "exit_code": exit_code,
            "exit_signal": signal_name,
            "build": self.state.build,
            "generation": self.state.generation,
            "game_pid": (child.pid() if child is not None else None),
            "health": {
                "ok": self.state.health_ok,
                "checked_at": self.state.health_checked_at,
                "error": self.state.health_error,
                "latency": self.state.health_latency,
                "players": self.state.players,
            },
            "startup": self.progress.snapshot(),
            "game_log": self.game_log.summary(),
            "cgroup": _cgroup_memory(),
            "last_lines": [line[:400] for line in recent[-CRASH_REPORT_LINES:]],
        }
        try:
            from .ini import write_text_atomic

            write_text_atomic(
                directory / name,
                json.dumps(report, indent=2, sort_keys=True) + "\n",
                mode=0o600,
            )
        except OSError as error:  # pragma: no cover - best effort evidence
            self.log.warn("cannot write the crash report", reason=str(error))
            return "no-report"
        self._prune_crash_reports(directory)
        self.log.warn(
            "crash report written",
            file=str(directory / name),
            lines=len(report["last_lines"]),
        )
        return name

    def _prune_crash_reports(self, directory: Path) -> None:
        """Keep the newest CRASH_REPORT_LIMIT reports and nothing older."""
        try:
            reports = sorted(
                (path for path in directory.glob("crash-*.json") if path.is_file()),
                key=lambda path: path.name,
            )
        except OSError:  # pragma: no cover - defensive
            return
        for stale in reports[:-CRASH_REPORT_LIMIT]:
            with contextlib.suppress(OSError):
                stale.unlink()

    def _reset_crash_brake(self, request_id: str, reason: str) -> str:
        """Clear the in-memory lockout and the persisted one, then resume once.

        Returns a short outcome string that is recorded in the state file and
        the brake journal, so ``conand crash-brake reset`` can report what the
        supervisor actually did instead of claiming a restart it only queued.
        """
        if request_id in self._handled_requests:
            return "duplicate request ignored"
        self._handled_requests.append(request_id)
        self._reset_request_id = request_id
        crashes = len(self.brake.current().crashes)
        self.log.info(
            "operator reset requested for the crash-loop brake",
            request_id=request_id,
            crashes=crashes,
            reason=reason,
        )
        self.brake.reset(reason or "operator reset", request_id=request_id)
        self.crash_loop_locked = False
        self.crashes = []
        outcome = self._resume_after_reset()
        self._reset_outcome = outcome
        self.brake.acknowledge(request_id, outcome=outcome)
        self._publish_brake()
        self._write_state(force=True)
        self.log.info("crash-brake reset handled", request_id=request_id, outcome=outcome)
        self._notify(
            "crash-brake-reset",
            "crash",
            "Crash brake reset",
            f"An operator cleared the crash-loop brake. Outcome: {outcome}.",
            severity="info",
            fields=self._common_fields(Crashes=str(crashes)),
            dedupe_key=f"brake-reset:{request_id}",
        )
        return outcome

    def _resume_after_reset(self) -> str:
        """Launch the verified game exactly once, or explain why not."""
        if self.stop_requested:
            return "not resumed: a shutdown is in progress"
        if self.plan is not None and self.plan.active and self.plan.state == PLAN_EXECUTING:
            return "not resumed: maintenance is executing"
        if self.child is not None and self.child.alive():
            # The point of the command is to clear the brake, not to bounce a
            # healthy server.
            return "brake cleared; the game was already running and was not restarted"
        if not self._can_launch_existing():
            return "not resumed: the install is not verified (run `conand update --force`)"
        try:
            self._launch()
        except ProcessError as error:
            return f"not resumed: launch failed ({error.message})"
        return "accepted: the game is starting"

    def _health_check(self) -> None:
        assert self.child is not None
        started = time.monotonic()
        try:
            info = self.querier("127.0.0.1", self.config_result.query_port, timeout=3.0, attempts=1)
        except A2SError as error:
            uptime = self.timing.now_delay() - self.started_at
            # The count is unknown while the query is failing: publishing the
            # last known value as current would be a lie. Unknown is None, and
            # it is never treated as zero anywhere downstream.
            self._publish(
                health_ok=False,
                health_checked_at=self.timing.wall(),
                health_error=error.message,
                players=None,
                max_players=None,
            )
            if self.state.state == State.READY:
                self._enter(State.DEGRADED, "query port stopped answering")
            elif uptime < self.settings.startup_timeout:
                self.log.debug("server not ready yet", uptime=int(uptime), reason=error.message)
            else:
                self.log.warn(
                    "server is running but has never answered its query port",
                    uptime_minutes=int(uptime / 60),
                    reason=error.message,
                )
            return

        self._publish(
            health_ok=True,
            health_checked_at=self.timing.wall(),
            health_latency=round(time.monotonic() - started, 4),
            health_error=None,
            players=info.players,
            max_players=info.max_players,
            server_name=info.name,
        )
        if self.state.state in (State.STARTING, State.DEGRADED) and not self.crash_loop_locked:
            self.log.info(
                "server is ready",
                players=info.players,
                max_players=info.max_players,
                map=info.map_name,
                name=info.name,
            )
            self.game_log.report(force=True, reason="server answered its query port")
            self._publish(game_log=self.game_log.summary())
            self.progress.finish(
                "Ready",
                f"A2S answered | {info.players}/{info.max_players} players | total elapsed "
                f"{format_duration(self.progress.elapsed)}",
            )
            self._publish(startup=self.progress.snapshot())
            self._enter(State.READY, "query port answered")
            self._notify(
                "server-ready",
                "ready",
                "Server ready",
                f"{info.name} answered its query port with {info.players}/{info.max_players} players.",
                fields=self._common_fields(Map=info.map_name, Port=str(self.config_result.game_port)),
                dedupe_key=f"ready:{int(self.started_at)}",
            )

    def _timer_update(self) -> None:
        """Schedule the Steam build check. The check itself runs on the worker."""
        self._maybe_start_update_check(self.timing.now_delay(), force=True)

    def _timer_mod_check(self) -> None:
        """Schedule the Workshop poll. The poll itself runs on the worker."""
        self._maybe_start_mod_check(self.timing.now_delay(), force=True)

    def _mods_changed(self) -> bool:
        """Synchronous content check, for callers that cannot use the worker."""
        try:
            result = self._mods_check_job()
        except (SteamError, ModsError):
            return False
        if result.prepared is not None:
            shutil.rmtree(result.prepared.staging, ignore_errors=True)
        return result.changed

    def _timer_backup(self) -> None:
        """Schedule a backup. The snapshot and compression run on the worker."""
        self._maybe_start_backup(self.timing.now_delay(), force=True)

    # ------------------------------------------------------------------
    # background jobs: scheduling, execution, application
    # ------------------------------------------------------------------
    def _steam_app_info(self) -> Any:
        """Worker job: one read-only Steam metadata call.

        SteamCMD invocations share state, so this is serialised with the update
        path through ``_steam_lock``.
        """
        with self._steam_lock:
            return self.steam.app_info()

    def _mods_check_job(self) -> ModCheckResult:
        """Worker job: detect a change and, for a manual list, prepare a candidate.

        The candidate is downloaded and hashed once. When it differs from the
        active generation it is retained, so maintenance activates those bytes
        instead of downloading and hashing the same pack again.
        """
        selection = self.settings.mods
        if not selection.managed:
            return ModCheckResult("manual", False)
        if selection.source == "collection" and selection.collection_id is not None:
            resolved = self.workshop.resolve_collection(selection.collection_id)
            cached = CollectionCache(self.paths.collection_cache).load(selection.collection_id)
            changed = cached is None or cached.signature() != resolved.signature()
            return ModCheckResult("collection", changed, signature=resolved.signature())
        if not selection.ids:
            return ModCheckResult("manual", False)
        active = self.mod_manager.active_generation()
        if active is None:
            return ModCheckResult("manual", False)
        staging = self.paths.staging_dir / f"prepared-{int(self.timing.wall())}-{os.getpid()}"
        shutil.rmtree(staging, ignore_errors=True)
        try:
            self.mod_manager.download_only(selection.ids, staging)
            prepared = self.mod_manager.prepare(selection, staging, build=self.steam.installed_build())
        except (SteamError, ModsError):
            shutil.rmtree(staging, ignore_errors=True)
            raise
        if prepared.fingerprint == active.generation_id:
            shutil.rmtree(staging, ignore_errors=True)
            return ModCheckResult("manual", False)
        return ModCheckResult("manual", True, prepared=prepared)

    def _maybe_start_update_check(self, now: float, *, force: bool = False) -> bool:
        if not force and (not self.settings.auto_update or now < self.next_update_check):
            return False
        if not self.worker.submit(STEAM_CHECK, self._steam_app_info):
            return False
        self.next_update_check = now + self.settings.update_interval
        return True

    def _maybe_start_mod_check(self, now: float, *, force: bool = False) -> bool:
        selection = self.settings.mods
        if not selection.managed:
            return False
        interval = self.settings.mods_check_interval
        if not interval:
            # Preserve the pre-worker contract: MOD_UPDATE_CHECK polls a manual
            # list on the update cadence; collections need an explicit interval.
            if not (self.settings.mods_update_check and selection.source == "manual"):
                return False
            interval = self.settings.update_interval
        if self.prepared_mods is not None:
            return False
        if not force and now < self.next_mod_check:
            return False
        if not self.worker.submit(MODS_CHECK, self._mods_check_job):
            return False
        self.next_mod_check = now + interval
        return True

    def _maybe_start_backup(self, now: float, *, force: bool = False) -> bool:
        if not self.settings.backup_enabled:
            return False
        if not force and now < self.next_backup:
            return False
        if self.state.state not in (State.READY, State.STARTING, State.DEGRADED):
            self.log.debug("backup deferred; server is not in a running state", state=self.state.state)
            return False
        if not self.worker.submit(BACKUP, lambda: self._create_backup("scheduled")):
            return False
        self.next_backup = now + self.settings.backup_interval
        return True

    def _process_jobs(self) -> None:
        for result in self.worker.poll():
            if result.kind == STEAM_CHECK:
                self._apply_steam_check(result)
            elif result.kind == MODS_CHECK:
                self._apply_mod_check(result)
            elif result.kind == BACKUP:
                self._apply_backup(result)
            self._publish(worker=self.worker.stats())

    def _resume_if_stopped(self, why: str) -> None:
        if self.child is not None and self.child.alive():
            return
        if not self._can_launch_existing():
            return
        self.log.warn("resuming the verified install after the update check", why=why)
        try:
            self._launch()
        except ProcessError as error:
            self.log.error("could not relaunch after the update check", reason=error.message)

    def _apply_steam_check(self, result: JobResult) -> None:
        if not result.ok:
            self.log.warn("scheduled update check failed", reason=result.error or "unknown")
            self._publish(health_error=result.error or "update check failed")
            self._resume_if_stopped("a failed update check")
            return
        info = result.value
        installed = self.steam.installed_build()
        available = getattr(info, "available_build", None)
        self._publish(available_build=available)
        if available is not None and installed is not None and int(available) > int(installed):
            self.log.info("update available", installed=installed, available=available)
            self._notify(
                "game-update-detected",
                "update",
                "Game update available",
                f"Legacy build {available} is available (installed {installed}).",
                fields=self._common_fields(Installed=installed, Available=available),
                dedupe_key=f"update:{available}",
            )
            self._request_maintenance(
                [REASON_GAME_UPDATE],
                due_at=self.timing.wall(),
                policy=POLICY_IMMEDIATE,
            )
            return
        self._resume_if_stopped("the update check")

    def _apply_mod_check(self, result: JobResult) -> None:
        if not result.ok:
            self.log.warn("mod check failed", reason=result.error or "unknown")
            self._publish(health_error=result.error or "mod check failed")
            self._notify(
                "mod-update-failed",
                "mods",
                "Workshop check failed",
                result.error or "unknown",
                severity="warning",
                fields=self._common_fields(),
                dedupe_key="mod-check-failed",
            )
            return
        check: ModCheckResult = result.value
        if not check.changed:
            if check.source == "collection":
                self.log.info(
                    "mods: collection metadata unchanged",
                    collection=self.settings.mods.collection_id,
                )
            return
        if check.source == "collection":
            digest = hashlib.sha1(repr(check.signature).encode()).hexdigest()[:10]
            self.log.info(
                "mods: collection metadata changed",
                collection=self.settings.mods.collection_id,
            )
            self._notify(
                "mod-update-detected",
                "mods",
                "Workshop collection changed",
                f"Collection {self.settings.mods.collection_id} changed on Steam; planning a mod update.",
                fields=self._common_fields(Collection=str(self.settings.mods.collection_id)),
                dedupe_key=f"collection-changed:{self.settings.mods.collection_id}:{digest}",
            )
            self._request_maintenance(
                [REASON_MODS],
                due_at=self.timing.wall(),
                policy=POLICY_IMMEDIATE,
            )
            return
        if check.prepared is not None:
            self._discard_prepared()
            self.prepared_mods = check.prepared
            self.log.info(
                "mods: prepared candidate retained for activation",
                paks=len(check.prepared.items),
                fingerprint=check.prepared.fingerprint,
            )
        self._notify(
            "mod-update-detected",
            "mods",
            "Workshop content changed",
            "The staged Workshop content no longer matches the active generation.",
            fields=self._common_fields(),
            dedupe_key="mods-content-changed",
        )
        self._request_maintenance(
            [REASON_MODS],
            due_at=self.timing.wall(),
            policy=POLICY_IMMEDIATE,
        )

    def _apply_backup(self, result: JobResult) -> None:
        if not result.ok:
            self.log.error("scheduled backup failed", reason=result.error or "unknown")
            self._notify(
                "backup-failed",
                "backup",
                "Scheduled backup failed",
                result.error or "unknown",
                severity="error",
                fields=self._common_fields(),
                dedupe_key=f"backup-failed:{(result.error or 'unknown')[:60]}",
            )
            return
        info = result.value
        if info is None:
            return
        self._notify(
            "backup-created",
            "backup",
            "Backup created",
            f"Scheduled backup {info.path.name} written.",
            fields=self._common_fields(Size=f"{info.size} bytes", Files=str(info.files)),
            dedupe_key=f"backup:{info.sha256[:12]}",
        )

    def _discard_prepared(self) -> None:
        prepared = self.prepared_mods
        self.prepared_mods = None
        if prepared is not None:
            shutil.rmtree(prepared.staging, ignore_errors=True)

    def _release_job_result(self, result: JobResult) -> None:
        """Release resources a finished-but-unconsumed job result still holds.

        A mod check that prepared a candidate leaves a staging copy behind. If
        the result is evicted from the worker channel, or nobody applies it
        before shutdown, the copy must still be removed: rejected results never
        leak staging resources.
        """
        prepared = getattr(result.value, "prepared", None)
        if prepared is not None:
            shutil.rmtree(prepared.staging, ignore_errors=True)

    def _record_loop_lag(self, started_mono: float) -> None:
        """Publish how long one supervision iteration took, excluding sleep."""
        self._publish(loop_lag=round(time.monotonic() - started_mono, 3))

    # ------------------------------------------------------------------
    # shutdown
    # ------------------------------------------------------------------
    def _finish_stop(self) -> int:
        if self.plan is not None and self.plan.active and self.plan.state != PLAN_EXECUTING:
            self.plan.mark_cancelled("container shutdown")
            self._finish_plan(self.plan, self.timing.wall(), "cancelled-by-container-stop")
        if self.state.state != State.STOPPING.value:
            self._enter(State.STOPPING, self.stop_signal or "shutdown")
        clean = self._stop_game("container stop")
        if self.settings.backup_enabled and self.backups.has_world():
            # A scheduled backup may still be writing. Wait briefly; if it is
            # still going, it *is* a recent backup, so skip the extra one rather
            # than hold the shutdown open on the backup lock.
            wait = min(60.0, float(self.settings.shutdown_timeout))
            if self.worker.current == BACKUP and not self.worker.wait_idle(wait):
                self.log.warn(
                    "a scheduled backup is still running; skipping the shutdown backup to keep the stop bounded",
                    job=self.worker.current,
                )
            else:
                try:
                    self._create_backup("shutdown")
                except BackupError as error:
                    self.log.warn("shutdown backup failed", reason=error.message)
        self._enter(State.STOPPED, "clean save confirmed" if clean else "save not confirmed")
        self.log.info("runtime stopped", clean_save=clean)
        self._notify(
            "server-stopped",
            "stopped",
            "Server stopped",
            "The world was saved and confirmed." if clean else
            "The runtime stopped but a clean world save could not be confirmed; "
            "the newest backup is the safe fallback.",
            severity="info" if clean else "warning",
            fields=self._common_fields(),
            dedupe_key=f"stopped:{int(self.timing.wall())}",
        )
        # An unconfirmed save is reported loudly but is not a container failure:
        # exiting non-zero here would make a restart loop out of a save warning.
        return 0

    def _cleanup(self) -> None:
        # Stop accepting background work first; a running job is bounded by its
        # own timeout (SteamCMD, backup) and is never killed from here.
        self.worker.stop(timeout=1.0)
        # Whatever finished but was never applied is drained here so no result
        # can keep staging resources alive after shutdown.
        for result in self.worker.poll():
            self._release_job_result(result)
        self._discard_prepared()
        if self.child is not None and self.child.alive():
            self.child.signal_group(signal.SIGKILL)
        if self.xvfb is not None and self.xvfb.poll() is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(os.getpgid(self.xvfb.pid), signal.SIGTERM)


# --------------------------------------------------------------------------
# read-only helpers used by the CLI
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# small helpers used by the crash path
# --------------------------------------------------------------------------
def _signal_name(exit_code: int) -> str | None:
    """Name the signal behind a negative wait status, if there is one."""
    if exit_code is None or exit_code >= 0:
        return None
    number = -exit_code
    try:
        return signal.Signals(number).name
    except ValueError:  # pragma: no cover - unknown signal number
        return f"SIG{number}"


def _cgroup_memory() -> dict[str, Any] | None:
    """Read the container's memory counters when they are observable.

    Also reports the cgroup's own ``oom_kill`` counter. It is *not* an answer to
    "why did it die": a non-zero value is evidence of a kill, a zero value is
    not evidence of the absence of memory pressure, and no reading here can
    attribute a crash to memory.
    """
    root = Path("/sys/fs/cgroup")
    report: dict[str, Any] = {"source": str(root)}
    try:
        peak = (root / "memory.peak").read_text(encoding="utf-8").strip()
        report["peak_bytes"] = int(peak)
    except (OSError, ValueError):
        report["peak_bytes"] = None
    try:
        current = (root / "memory.current").read_text(encoding="utf-8").strip()
        report["current_bytes"] = int(current)
    except (OSError, ValueError):
        report["current_bytes"] = None
    events: dict[str, int] = {}
    try:
        for line in (root / "memory.events").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition(" ")
            if key and value.strip().isdigit():
                events[key] = int(value.strip())
    except OSError:
        events = {}
    report["events"] = events or None
    if not report["peak_bytes"] and not report["current_bytes"] and not events:
        return None
    return report


def read_state(paths: Paths) -> RuntimeState | None:
    try:
        data = json.loads(paths.state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    state = RuntimeState()
    for key, value in data.items():
        if hasattr(state, key):
            setattr(state, key, value)
    return state
