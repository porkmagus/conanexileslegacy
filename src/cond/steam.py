"""SteamCMD integration.

Everything that touches SteamCMD goes through :class:`SteamClient`, which

* serialises calls with a file lock (two SteamCMD runs at once corrupt a depot),
* bounds every call with a timeout and kills the whole process group on
  expiry,
* streams the child's output while it runs, so a long transfer produces live
  progress instead of a silent four-minute gap, and a shutdown request is
  honoured during a first install instead of after it,
* verifies the *result* (manifest build id, executable, workshop files)
  instead of trusting the exit code, because SteamCMD returns 0 for several
  failure paths,
* never falls back to the public (Enhanced) branch.

Progress is *reported*, never invented: byte counts and percentages come from
SteamCMD's own counters, and when the batch output does not say which item is
transferring the reporter says ``batch running`` instead of guessing.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import APP_ID, BRANCH, WORKSHOP_APP_ID
from .envcfg import Settings
from .errors import Interrupted, SteamError, VerificationError
from .fsutil import file_lock, run_command, run_command_stream
from .kv import KVError, app_manifest, branch_buildid, parse
from .log import Logger
from .paths import Paths
from .progress import StartupProgress, SteamEvent

INSTALL_SCRIPT_TEMPLATE = """\
@ShutdownOnFailedCommand 1
@NoPromptForPassword 1
@sSteamCmdForcePlatformType windows
force_install_dir {install_dir}
login anonymous
app_update {appid} -beta {branch} validate
quit
"""

MODS_SCRIPT_TEMPLATE = """\
@ShutdownOnFailedCommand 1
@NoPromptForPassword 1
@sSteamCmdForcePlatformType windows
force_install_dir {install_dir}
login anonymous
{lines}
quit
"""

_FAILURE_MARKERS = (
    "Error! App",
    "ERROR! Failed",
    "Failed to install app",
    "No subscription",
    "Invalid platform",
)

# SteamCMD's own transfer counters. Both halves are required before a
# percentage is printed: a numerator without a denominator proves nothing.
_PROGRESS_RE = re.compile(r"progress:\s*([0-9]+(?:\.[0-9]+)?)\s*\(\s*([0-9,]+)\s*/\s*([0-9,]+)\s*\)")
_ITEM_START_RE = re.compile(r"Downloading item (\d{1,20})")
_ITEM_DONE_RE = re.compile(r"Success\.\s*Downloaded item (\d{1,20})")
_APP_DONE_RE = re.compile(r"fully installed", re.IGNORECASE)


@dataclass
class AppInfo:
    available_build: str
    branches: tuple[str, ...]


def parse_event(line: str) -> SteamEvent | None:
    """Translate one SteamCMD output line into a progress event.

    Returns ``None`` for the overwhelming majority of lines: banners, depot
    chatter and per-file logs are not progress.
    """
    if not line:
        return None
    match = _PROGRESS_RE.search(line)
    if match:
        percent_text, done_text, total_text = match.groups()
        try:
            done = int(done_text.replace(",", ""))
            total = int(total_text.replace(",", ""))
        except ValueError:  # pragma: no cover - the regex already guarantees digits
            return None
        if total <= 0:
            # No denominator means no percentage and no ETA. Report the byte
            # count only; ``percent`` stays None so nothing is fabricated.
            return SteamEvent("app-progress", bytes_done=done)
        try:
            percent = float(percent_text)
        except ValueError:  # pragma: no cover - defensive
            percent = None
        return SteamEvent(
            "app-progress",
            percent=percent,
            bytes_done=done,
            bytes_total=total,
        )
    match = _ITEM_START_RE.search(line)
    if match:
        return SteamEvent("item-start", item_id=int(match.group(1)))
    match = _ITEM_DONE_RE.search(line)
    if match:
        return SteamEvent("item-done", item_id=int(match.group(1)))
    if _APP_DONE_RE.search(line):
        return SteamEvent("app-done", detail=line.strip())
    return None


class SteamClient:
    def __init__(
        self,
        settings: Settings,
        paths: Paths,
        log: Logger,
        *,
        binary: str | None = None,
        install_dir: Path | None = None,
        reporter: StartupProgress | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        import os

        self.settings = settings
        self.paths = paths
        self.log = log
        self.binary = binary or os.environ.get("CONAND_STEAMCMD_BIN") or "/opt/steamcmd/steamcmd.sh"
        self.install_dir = install_dir or paths.root
        self.lock_path = paths.locks_dir / "steam.lock"
        # Optional: live progress and a prompt-stop hook. Both are optional so
        # the CLI and the tests can drive the client without a reporter.
        self.reporter = reporter
        self.should_stop = should_stop

    # ---- plumbing ------------------------------------------------------
    def _invoke(
        self,
        args: list[str],
        *,
        timeout: float,
        purpose: str,
        capture: bool = True,
        require_complete: bool = False,
    ) -> str:
        """Run one SteamCMD invocation, streaming its output as it arrives.

        ``capture`` keeps the full text for callers that parse metadata;
        ``require_complete`` turns a truncated capture into an error instead of
        handing back partial metadata that would parse as "no build id".
        """
        if not Path(self.binary).exists():
            raise SteamError(
                f"SteamCMD not found at {self.binary}",
                hint="the image installs it at /opt/steamcmd; set CONAND_STEAMCMD_BIN for tests",
            )
        first_failure: list[str] = []

        def on_line(line: str) -> None:
            event = parse_event(line)
            if event is not None:
                self._report(event)
            if not first_failure:
                for marker in _FAILURE_MARKERS:
                    if marker in line:
                        first_failure.append(line.strip())
                        break

        try:
            with file_lock(self.lock_path, timeout=max(60.0, timeout)):
                self.log.debug("steamcmd starting", purpose=purpose)
                stream = run_command_stream(
                    [self.binary, *args],
                    timeout=timeout,
                    on_line=on_line,
                    on_idle=self._idle,
                    should_stop=self.should_stop,
                    capture=capture,
                    stop_grace=15.0,
                )
        except TimeoutError as error:
            raise SteamError(f"SteamCMD lock timeout: {error}") from None
        if stream.cancelled:
            raise Interrupted(
                f"SteamCMD {purpose} was interrupted by a shutdown request",
                hint="the partial download is resumed on the next start",
            )
        if stream.timed_out:
            raise SteamError(
                f"SteamCMD {purpose} timed out after {int(timeout)}s",
                hint="check the host network and Steam status, then retry",
            )
        text = stream.captured
        tail = text or stream.tail
        if require_complete and stream.truncated:
            raise SteamError(
                f"SteamCMD {purpose} output was truncated before it could be parsed; "
                "refusing to read partial metadata",
                hint="retry, and report it if it repeats",
            )
        if first_failure:
            raise SteamError(f"SteamCMD {purpose} failed: {first_failure[0]}")
        for marker in _FAILURE_MARKERS:  # defence in depth for captured text
            if marker in tail:
                raise SteamError(
                    f"SteamCMD {purpose} failed: {_first_error_line(tail, marker)}",
                )
        if stream.returncode != 0:
            raise SteamError(
                f"SteamCMD {purpose} exited with {stream.returncode}: {_tail(tail)}"
            )
        return text

    def _report(self, event: SteamEvent) -> None:
        if self.reporter is None:
            return
        self.reporter.steam(event)

    def _idle(self) -> None:
        if self.reporter is not None:
            self.reporter.tick()

    # ---- app metadata ---------------------------------------------------
    def app_info(self) -> AppInfo:
        text = self._invoke(
            [
                "+@sSteamCmdForcePlatformType",
                "windows",
                "+force_install_dir",
                str(self.install_dir),
                "+login",
                "anonymous",
                "+app_info_update",
                "1",
                "+app_info_print",
                str(APP_ID),
                "+quit",
            ],
            timeout=self.settings.steam_timeout,
            purpose="app_info",
            require_complete=True,
        )
        block = extract_block(text, str(APP_ID))
        if block is None:
            raise SteamError(f"SteamCMD returned no app info block for app {APP_ID}")
        try:
            document = parse(block)
            build = branch_buildid(document, BRANCH)
        except KVError as error:
            raise SteamError(f"cannot read Legacy branch metadata: {error}") from None
        branches = tuple(sorted(_branch_names(document)))
        return AppInfo(available_build=build, branches=branches)


    def available_build(self) -> str:
        return self.app_info().available_build

    # ---- installed state -------------------------------------------------
    def installed_state(self) -> dict[str, str]:
        if not self.paths.manifest.exists():
            return {}
        try:
            text = self.paths.manifest.read_text(encoding="utf-8", errors="replace")
            document = parse(text)
            state = app_manifest(str(APP_ID), document)
        except (OSError, KVError):
            return {}
        return {str(key): str(value) for key, value in state.items()}

    def installed_build(self) -> str | None:
        buildid = self.installed_state().get("buildid")
        if buildid and buildid.isdigit():
            return buildid
        return None

    def verify_installation(self, expected: str) -> None:
        """Fail closed unless the manifest and the executable match ``expected``."""
        state = self.installed_state()
        installed = state.get("buildid")
        beta = state.get("BetaKey") or state.get("betakey")
        if beta and beta != BRANCH:
            raise VerificationError(
                f"installed app was downloaded from branch {beta!r}, not {BRANCH!r}",
                hint="wipe the game volume or reinstall with -beta conan-exiles-legacy",
            )
        if installed != expected:
            raise VerificationError(
                f"installed build id is {installed!r}, expected {expected!r}",
                hint="the update did not complete; re-run the update",
            )
        executable = self.paths.exe
        if not executable.is_file() or executable.stat().st_size == 0:
            raise VerificationError(
                f"missing or empty game executable: {executable}",
                hint="re-run the update; if it persists, the depot is incomplete",
            )

    # ---- install and update ---------------------------------------------
    def render_install_script(self) -> str:
        return INSTALL_SCRIPT_TEMPLATE.format(
            install_dir=self.install_dir, appid=APP_ID, branch=BRANCH
        )

    def write_install_script(self) -> Path:
        from .ini import write_text_atomic

        script = self.paths.install_script
        write_text_atomic(script, self.render_install_script(), mode=0o600)
        return script

    def install_or_update(self, expected: str) -> None:
        script = self.write_install_script()
        attempts = max(1, self.settings.steam_retries + 1)
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            self.log.info(
                "steam update starting",
                build=expected,
                attempt=f"{attempt}/{attempts}",
                branch=BRANCH,
            )
            if self.reporter is not None:
                self.reporter.activity(f"steam: app_update build {expected} (attempt {attempt})")
            try:
                self._invoke(
                    ["+runscript", str(script)],
                    timeout=self.settings.update_timeout,
                    purpose="app_update",
                    # Depot updates can print a great deal; only the tail is
                    # needed for diagnostics, so nothing is accumulated.
                    capture=False,
                )
                self.verify_installation(expected)
                self.log.info("steam update verified", build=expected)
                return
            except (SteamError, VerificationError) as error:
                if isinstance(error, Interrupted):
                    raise
                last_error = error
                self.log.warn("steam update attempt failed", attempt=attempt, reason=error.message)
        raise SteamError(
            f"update to build {expected} failed after {attempts} attempt(s): {last_error}",
        )

    # ---- workshop --------------------------------------------------------
    def workshop_item_present(self, item: int, install_dir: Path) -> bool:
        """True when SteamCMD already holds local content for one item.

        A hint, not proof: the caller still hashes whatever it stages, and a
        present directory is never trusted in place of a verified generation.
        """
        content = install_dir / "steamapps" / "workshop" / "content" / str(WORKSHOP_APP_ID)
        return self._has_regular_pak(content / str(item))

    def workshop_download(self, ids: tuple[int, ...], install_dir: Path) -> None:
        """Download Workshop items, retrying *individual* failures only.

        A batch invocation is tried first so forty items cost one SteamCMD run.
        If the invocation itself fails (Steam unreachable, timeout), the batch is
        retried according to ``STEAM_RETRIES`` and the call fails: per-item
        retries would multiply a network outage by the size of the mod list.

        If the batch command ran but some items produced no ``.pak``, each of
        those items gets one bounded single-item attempt. That is the deleted or
        private mod case: it must not restart the download of the other 39.
        """
        if not ids:
            return
        if self.reporter is not None:
            self.reporter.expect_items(len(ids), requested=len(ids), order=list(ids))
            # The batch prints one line per item when it starts one; until then
            # nothing in the output identifies the transfer, so say so instead
            # of attaching a percentage to an item that may not be running.
            self.reporter.steam(SteamEvent("batch", detail=f"batch running | {len(ids)} item(s) requested"))
        lines = "\n".join(f"workshop_download_item {WORKSHOP_APP_ID} {item} validate" for item in ids)

        script = MODS_SCRIPT_TEMPLATE.format(install_dir=install_dir, lines=lines)
        script_path = install_dir / "workshop.txt"
        from .ini import write_text_atomic

        install_dir.mkdir(parents=True, exist_ok=True)
        write_text_atomic(script_path, script, mode=0o600)
        attempts = max(1, self.settings.steam_retries + 1)
        last_error: SteamError | None = None
        missing: list[int] | None = None
        for attempt in range(1, attempts + 1):
            try:
                self._invoke(
                    ["+runscript", str(script_path)],
                    timeout=max(self.settings.update_timeout, 300),
                    purpose="workshop",
                )
                last_error = None
            except SteamError as error:
                last_error = error
                self.log.warn("workshop download attempt failed", attempt=attempt, reason=error.message)
                continue
            missing = self._missing_items(ids, install_dir)
            if not missing:
                return
            # The invocation worked; the remaining items failed on their own.
            # Stop repeating the whole batch (that is the 40-item restart loop).
            break
        if missing is None:
            # Every attempt failed before anything could be scanned.
            missing = self._missing_items(ids, install_dir)
        if missing and last_error is None and len(ids) > 1:
            failed: dict[int, str] = {}
            for mod_id in missing:
                reason = self._download_one(mod_id, install_dir)
                if reason is not None:
                    failed[mod_id] = reason
            still_missing = self._missing_items(tuple(failed) if failed else tuple(missing), install_dir)
            for mod_id in failed:
                if mod_id not in still_missing:
                    failed.pop(mod_id, None)
            missing = [mod_id for mod_id in missing if mod_id in failed or mod_id in still_missing]
            if not missing:
                return
            detail = "; ".join(f"{mod_id}: {failed.get(mod_id, 'no .pak produced')}" for mod_id in missing)
            raise SteamError(
                f"workshop download failed after {attempts} attempt(s): {detail}",
                hint="the item may be private, removed, or not a Legacy mod",
            )

        if last_error is not None:
            raise SteamError(
                f"workshop download failed after {attempts} attempt(s): {last_error.message}",
            )
        if missing:
            raise SteamError(
                "Workshop items did not produce any .pak files: " + ", ".join(map(str, missing)),
                hint="the item may be private, removed, or not a Legacy mod",
            )

    def _download_one(self, mod_id: int, install_dir: Path) -> str | None:
        """One bounded attempt for one item. Returns a failure reason or None."""
        from .ini import write_text_atomic

        script_path = install_dir / f"workshop-{mod_id}.txt"
        script = MODS_SCRIPT_TEMPLATE.format(
            install_dir=install_dir,
            lines=f"workshop_download_item {WORKSHOP_APP_ID} {mod_id} validate",
        )
        write_text_atomic(script_path, script, mode=0o600)
        try:
            self._invoke(
                ["+runscript", str(script_path)],
                timeout=max(self.settings.steam_timeout, 120),
                purpose=f"workshop item {mod_id}",
            )
        except SteamError as error:
            return error.message
        return None

    @staticmethod
    def _missing_items(ids: tuple[int, ...], install_dir: Path) -> list[int]:
        content = install_dir / "steamapps" / "workshop" / "content" / str(WORKSHOP_APP_ID)
        missing: list[int] = []
        for item in ids:
            item_dir = content / str(item)
            if not SteamClient._has_regular_pak(item_dir):
                missing.append(item)
        return missing

    @staticmethod
    def _has_regular_pak(item_dir: Path) -> bool:
        """True when an item produced at least one real ``.pak`` file.

        Mirrors ``ModManager.scan_staging``: whatever the case, and never
        through a symlink, so "produced" here always means the bytes the mod
        pipeline will stage and hash.
        """
        if not item_dir.is_dir() or item_dir.is_symlink():
            return False
        pending = [item_dir]
        while pending:
            current = pending.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        if entry.name.lower().endswith(".pak") and entry.is_file(follow_symlinks=False):
                            return True
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
            except OSError:  # pragma: no cover - a torn tree counts as produced-nothing
                continue
        return False

    def steamcmd_version(self) -> str:
        try:
            result = run_command([self.binary, "+quit"], timeout=60)
        except (OSError, FileNotFoundError):  # pragma: no cover - defensive
            return "unknown"
        match = re.search(r"Steam Console Client.*", result.output)
        return match.group(0) if match else "unknown"


def _branch_names(document: dict) -> list[str]:
    from .kv import find_mapping

    branches = find_mapping(document, "branches") or {}
    return [key for key, value in branches.items() if isinstance(value, dict)]


def extract_block(text: str, key: str) -> str | None:
    """Return the top-level KeyValues block whose key is ``key``.

    SteamCMD prints banners and status lines around the app info payload, so
    parsing the whole output is wrong. This finds the quoted key and returns
    up to its matching closing brace, ignoring braces inside strings.
    """
    pattern = re.compile(rf'^[ \t]*["\']?{re.escape(key)}["\']?[ \t]*(?=\{{|$)', re.MULTILINE)
    match = pattern.search(text)
    if not match:
        return None
    start = match.start()
    depth = 0
    in_string = False
    escaped = False
    began = False
    for index in range(match.end(), len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
            began = True
        elif char == "}":
            depth -= 1
            if began and depth == 0:
                return text[start : index + 1]
    return None


def steam_available() -> bool:  # pragma: no cover - trivial host probe
    return shutil.which("steamcmd") is not None


def _first_error_line(text: str, marker: str) -> str:
    for line in text.splitlines():
        if marker in line:
            return line.strip()
    return marker


def _tail(text: str, limit: int = 400) -> str:
    compact = " | ".join(line.strip() for line in text.strip().splitlines()[-6:])
    return compact[-limit:]
