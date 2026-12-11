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
import json
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from . import __version__
from .a2s import ServerInfo
from .a2s import query as default_a2s_query
from .backup import BackupManager
from .config import ConfigResult, Configurator
from .envcfg import Settings
from .errors import (
    A2SError,
    BackupError,
    ConfigError,
    ModsError,
    ProcessError,
    RconError,
    SteamError,
    UpdateError,
    VerificationError,
)
from .fsutil import file_lock, free_gb
from .log import Logger
from .mods import Generation, ModManager
from .paths import Paths
from .rcon import broadcast as rcon_broadcast
from .steam import SteamClient

STATE_VERSION = 1
TICK_SECONDS = 2.0
HEALTH_INTERVAL = 15.0
STATE_WRITE_INTERVAL = 5.0
SAVE_MARKERS = ("SaveWorld", "World saved", "Saving world", "Saving game", "SaveGame", "Saved the world")
CRASH_WINDOW = 1800.0
MAX_CRASHES = 5
BACKOFF_BASE = 15.0
BACKOFF_MAX = 300.0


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
    crashes: int = 0
    version_string: str = __version__

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class Child:
    """A managed game process with a line-pumping reader thread."""

    def __init__(self, argv: list[str], env: dict[str, str], cwd: Path, log: Logger) -> None:
        self.argv = argv
        self.env = env
        self.cwd = cwd
        self.log = log
        self.process: subprocess.Popen | None = None
        self.marker_seen = False
        self.last_line = ""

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
            self.last_line = line.rstrip("\n")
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
    ) -> None:
        self.settings = settings
        self.paths = paths
        self.log = log
        self.timing = timing or Timing()
        self.steam = steam or SteamClient(settings, paths, log)
        self.mod_manager = ModManager(settings, paths, self.steam, log)
        self.backups = BackupManager(settings, paths, log)
        self.querier = querier
        self.run_forever = run_forever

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
        self.next_state_write = 0.0
        self.update_requested = False
        self.tick_seconds = TICK_SECONDS
        self.health_interval = float(settings.health_interval)
        self.started_at = 0.0
        self.crash_loop_locked = False
        self._state_lock = threading.RLock()

    # ------------------------------------------------------------------
    # state reporting
    # ------------------------------------------------------------------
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
        now = self.timing.now_delay()
        if not force and now < self.next_state_write:
            return
        self.next_state_write = now + STATE_WRITE_INTERVAL
        self.state.updated_at = self.timing.wall()
        self.state.pid = os.getpid()
        self.state.child_pid = self.child.pid() if self.child else None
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
                return self._run_locked()
        except TimeoutError:
            self.log.error(
                "another instance already owns this volume",
                hint="stop the other container before starting a second one on the same volumes",
            )
            self._enter(State.FAILED, "lifecycle lock is held by another process")
            return 1
        finally:
            self._cleanup()

    def _run_locked(self) -> int:
        try:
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
        except (ConfigError, SteamError, VerificationError, ModsError, UpdateError, ProcessError) as error:
            self.log.error("fatal", error=error.message, hint=error.hint or "")
            self._enter(State.FAILED, error.message)
            return error.exit_code
        except Exception as error:  # pragma: no cover - defensive
            self.log.error("unexpected failure", error=repr(error))
            self._enter(State.FAILED, repr(error))
            return 1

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
        build = self._resolve_available_build(required=True)
        if build is None:  # pragma: no cover - required=True raises instead
            raise UpdateError("Steam did not report a Legacy build id")
        self._perform_update(build, prior=None)
        return True

    def _resolve_available_build(self, *, required: bool) -> str | None:
        try:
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
                    self.backups.create(reason="pre-update")
                except BackupError as error:
                    self.log.warn("pre-update backup failed; continuing with the update", reason=error.message)

            self._write_journal("installing", expected=expected, prior=prior)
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
        for warning in result.warnings:
            self.log.warn(warning)
        return result

    def _prepare_mods(self, *, require_ready: bool = False) -> Generation | None:
        selection = self.settings.mods
        if not selection.managed:
            return None
        if require_ready and not self._legacy_ready():
            self.log.debug("mods: skipping until the install verifies")
            return None
        self._enter(State.PREPARING_MODS, f"{len(selection.ids)} workshop item(s)")
        try:
            generation = self.mod_manager.sync(selection)
        except (ModsError, SteamError) as error:
            if self.paths.modlist.is_file():
                # A verified modlist already exists: keep it and run rather than
                # taking the server down because Steam had a bad minute.
                self.log.error(
                    "mod preparation failed; keeping the previous modlist",
                    reason=error.message,
                )
                self._enter(State.DEGRADED, "mod preparation failed; previous mods still active")
                return None
            self.log.error("mod preparation failed and no previous modlist exists", reason=error.message)
            self._enter(State.DEGRADED, "mod preparation failed")
            raise
        if generation is not None:
            self.generation = generation
            self._publish(generation=generation.generation_id)
        return generation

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
        self._ensure_display()
        self.paths.wine.mkdir(parents=True, exist_ok=True)
        self.paths.exe.parent.mkdir(parents=True, exist_ok=True)
        argv = self._game_command()
        self.log.info("launching", argv=" ".join(argv[:2]) + " …", port=self.config_result.game_port)
        self.child = Child(argv, self._game_environment(), self.paths.root, self.log)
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
        self.log.info("game process started", pid=self.child.pid())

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
            return True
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
        self.log.error(
            "world save could not be confirmed: the server was killed",
            hint="restore the newest backup if the world state is wrong",
        )
        return False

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
            self.log.info(
                "world saved on shutdown",
                evidence="database write" if changed else "log marker",
                exit_code=child.poll() if child else None,
            )
            return True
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
            now = self.timing.now_delay()

            if self.child is None:
                # Automatic restarts were stopped after a crash loop. The
                # container stays up so the operator can read the log and act.
                self._write_state()
                self.timing.sleep(self.tick_seconds)
                continue

            # Reap orphans (we may be PID 1). Our own child is polled first so
            # its exit status is never stolen by a wildcard waitpid.
            exited = self.child.poll()
            self._reap_orphans()

            if exited is not None:
                if self.stop_requested:
                    break
                if not self._handle_crash(exited):
                    self.child = None
                continue

            if now >= self.next_health:
                self._health_check()
                self.next_health = now + self.health_interval

            if self.settings.auto_update and now >= self.next_update_check:
                self.next_update_check = now + self.settings.update_interval
                self._timer_update()

            if self.settings.backup_enabled and now >= self.next_backup:
                self.next_backup = now + self.settings.backup_interval
                self._timer_backup()

            self._write_state()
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
        if exit_code == 0:
            self.log.warn("game process exited cleanly but unexpectedly")
        else:
            self.log.error("game process exited", code=exit_code)
        now = self.timing.now_delay()
        self.crashes = [stamp for stamp in self.crashes if now - stamp < CRASH_WINDOW]
        self.crashes.append(now)
        self._publish(crashes=len(self.crashes))
        if len(self.crashes) >= MAX_CRASHES:
            self.log.error(
                "crash loop detected; automatic restarts stopped",
                crashes=len(self.crashes),
                window_minutes=int(CRASH_WINDOW / 60),
                hint="check the game log and the installed mods, then restart the container",
            )
            self.crash_loop_locked = True
            self._enter(State.DEGRADED, "crash loop; automation stopped")
            return False

        delay = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** (len(self.crashes) - 1)))
        self.log.info("restarting after backoff", seconds=int(delay), attempt=len(self.crashes))
        self._enter(State.DEGRADED, f"waiting {int(delay)}s before restart")
        deadline = now + delay
        while self.timing.now_delay() < deadline and not self.stop_requested:
            self.timing.sleep(1.0)
        if self.stop_requested:
            return False
        try:
            self._launch()
            return True
        except ProcessError as error:
            self.log.error("relaunch failed", reason=error.message)
            self._enter(State.DEGRADED, "relaunch failed")
            return False

    def _health_check(self) -> None:
        assert self.child is not None
        try:
            info = self.querier("127.0.0.1", self.config_result.query_port, timeout=3.0, attempts=1)
        except A2SError as error:
            uptime = self.timing.now_delay() - self.started_at
            self._publish(health_ok=False, health_checked_at=self.timing.wall(), health_error=error.message)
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
            self._enter(State.READY, "query port answered")

    def _timer_update(self) -> None:
        try:
            if self._check_for_update():
                if self.stop_requested:
                    return
                self._prepare_mods()
                if not self.stop_requested:
                    self._launch()
                return
            if self.settings.mods_update_check and self.settings.mods.managed and self._mods_changed():
                self.log.info("workshop content changed; restarting to apply it")
                self._stop_game("mod update")
                self._prepare_mods()
                if not self.stop_requested:
                    self._launch()
                return
            if not (self.child and self.child.alive()) and self._can_launch_existing():
                self.log.warn("server is stopped but the install is verified; relaunching")
                self._launch()
        except (SteamError, ModsError, UpdateError, VerificationError, ProcessError) as error:
            self.log.warn("scheduled update check failed", reason=error.message)
            self._publish(health_error=error.message)
            if not (self.child and self.child.alive()) and self._can_launch_existing():
                self.log.warn("resuming the verified install after the failed update")
                self._launch()

    def _mods_changed(self) -> bool:
        before = self.mod_manager.active_generation()
        if before is None:
            return False
        staging = self.paths.staging_dir / f"check-{int(self.timing.wall())}"
        try:
            self.steam.workshop_download(self.settings.mods.ids, staging)
            candidate = self.mod_manager.fingerprint(self.settings.mods.ids, staging)
            return candidate != before.generation_id
        except (SteamError, ModsError) as error:
            self.log.warn("workshop change check failed", reason=error.message)
            return False
        finally:
            import shutil

            shutil.rmtree(staging, ignore_errors=True)

    def _timer_backup(self) -> None:
        if self.state.state not in (State.READY, State.STARTING, State.DEGRADED):
            self.log.debug("backup deferred; server is not in a running state", state=self.state.state)
            return
        try:
            self.backups.create(reason="scheduled")
        except BackupError as error:
            self.log.error("scheduled backup failed", reason=error.message)

    # ------------------------------------------------------------------
    # shutdown
    # ------------------------------------------------------------------
    def _finish_stop(self) -> int:
        if self.state.state != State.STOPPING.value:
            self._enter(State.STOPPING, self.stop_signal or "shutdown")
        clean = self._stop_game("container stop")
        if self.settings.backup_enabled and self.backups.has_world():
            try:
                self.backups.create(reason="shutdown")
            except BackupError as error:
                self.log.warn("shutdown backup failed", reason=error.message)
        self._enter(State.STOPPED, "clean save confirmed" if clean else "save not confirmed")
        self.log.info("runtime stopped", clean_save=clean)
        # An unconfirmed save is reported loudly but is not a container failure:
        # exiting non-zero here would make a restart loop out of a save warning.
        return 0

    def _cleanup(self) -> None:
        if self.child is not None and self.child.alive():
            self.child.signal_group(signal.SIGKILL)
        if self.xvfb is not None and self.xvfb.poll() is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(os.getpgid(self.xvfb.pid), signal.SIGTERM)


# --------------------------------------------------------------------------
# read-only helpers used by the CLI
# --------------------------------------------------------------------------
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
