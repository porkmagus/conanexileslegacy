"""SteamCMD integration.

Everything that touches SteamCMD goes through :class:`SteamClient`, which

* serialises calls with a file lock (two SteamCMD runs at once corrupt a depot),
* bounds every call with a timeout and kills the whole process group on
  expiry,
* verifies the *result* (manifest build id, executable, workshop files)
  instead of trusting the exit code, because SteamCMD returns 0 for several
  failure paths,
* never falls back to the public (Enhanced) branch.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import APP_ID, BRANCH, WORKSHOP_APP_ID
from .envcfg import Settings
from .errors import SteamError, VerificationError
from .fsutil import file_lock, run_command
from .kv import KVError, app_manifest, branch_buildid, parse
from .log import Logger
from .paths import Paths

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


@dataclass
class AppInfo:
    available_build: str
    branches: tuple[str, ...]


class SteamClient:
    def __init__(
        self,
        settings: Settings,
        paths: Paths,
        log: Logger,
        *,
        binary: str | None = None,
        install_dir: Path | None = None,
    ) -> None:
        import os

        self.settings = settings
        self.paths = paths
        self.log = log
        self.binary = binary or os.environ.get("CONAND_STEAMCMD_BIN") or "/opt/steamcmd/steamcmd.sh"
        self.install_dir = install_dir or paths.root
        self.lock_path = paths.locks_dir / "steam.lock"

    # ---- plumbing ------------------------------------------------------
    def _invoke(self, args: list[str], *, timeout: float, purpose: str) -> str:
        if not Path(self.binary).exists():
            raise SteamError(
                f"SteamCMD not found at {self.binary}",
                hint="the image installs it at /opt/steamcmd; set CONAND_STEAMCMD_BIN for tests",
            )
        acquired = 0.0
        try:
            with file_lock(self.lock_path, timeout=max(60.0, timeout)):
                self.log.debug("steamcmd starting", purpose=purpose)
                result = run_command([self.binary, *args], timeout=timeout)
        except TimeoutError as error:
            raise SteamError(f"SteamCMD lock timeout: {error}") from None
        acquired = 1.0
        del acquired
        if result.timed_out:
            raise SteamError(
                f"SteamCMD {purpose} timed out after {int(timeout)}s",
                hint="check the host network and Steam status, then retry",
            )
        text = result.output
        for marker in _FAILURE_MARKERS:
            if marker in text:
                raise SteamError(
                    f"SteamCMD {purpose} failed: {_first_error_line(text, marker)}",
                )
        if result.returncode != 0:
            raise SteamError(
                f"SteamCMD {purpose} exited with {result.returncode}: {_tail(text)}"
            )
        return text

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
            try:
                self._invoke(
                    ["+runscript", str(script)],
                    timeout=self.settings.update_timeout,
                    purpose="app_update",
                )
                self.verify_installation(expected)
                self.log.info("steam update verified", build=expected)
                return
            except (SteamError, VerificationError) as error:
                last_error = error
                self.log.warn("steam update attempt failed", attempt=attempt, reason=error.message)
        raise SteamError(
            f"update to build {expected} failed after {attempts} attempt(s): {last_error}",
        )

    # ---- workshop --------------------------------------------------------
    def workshop_download(self, ids: tuple[int, ...], install_dir: Path) -> None:
        if not ids:
            return
        lines = "\n".join(f"workshop_download_item {WORKSHOP_APP_ID} {item} validate" for item in ids)
        script = MODS_SCRIPT_TEMPLATE.format(install_dir=install_dir, lines=lines)
        script_path = install_dir / "workshop.txt"
        from .ini import write_text_atomic

        install_dir.mkdir(parents=True, exist_ok=True)
        write_text_atomic(script_path, script, mode=0o600)
        attempts = max(1, self.settings.steam_retries + 1)
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                self._invoke(
                    ["+runscript", str(script_path)],
                    timeout=max(self.settings.update_timeout, 300),
                    purpose="workshop",
                )
                last_error = None
                break
            except SteamError as error:
                last_error = error
                self.log.warn("workshop download attempt failed", attempt=attempt, reason=error.message)
        if last_error is not None:
            raise SteamError(f"workshop download failed after {attempts} attempt(s): {last_error}")
        missing = [
            item
            for item in ids
            if not any((install_dir / "steamapps" / "workshop" / "content" / str(WORKSHOP_APP_ID) / str(item)).glob("**/*.pak"))
        ]
        if missing:
            raise SteamError(
                "Workshop items did not produce any .pak files: " + ", ".join(map(str, missing)),
                hint="the item may be private, removed, or not a Legacy mod",
            )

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
