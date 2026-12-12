"""Command line interface.

``conand serve`` is what the container runs. The other commands exist for
operators (``docker compose exec conan conand …``) and for CI, and are also the
scriptable equivalents of the documented runbooks.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
import uuid
from pathlib import Path

from . import __version__
from .a2s import query as a2s_query
from .admin import PlayerAdmin, is_mutating
from .backup import BackupManager
from .config import Configurator
from .crashbrake import CrashBrake
from .daemon import Daemon, State, read_state
from .diagnostics import export as export_diagnostics
from .doctor import run as run_doctor
from .encryption import AgeCipher
from .envcfg import Settings, apply_timezone, load_settings
from .errors import ConanError, ConfigError
from .events import Event, NotificationService, NotifyConfig
from .fsutil import lock_is_held
from .ini import write_text_atomic
from .log import Logger
from .metrics import collect, render
from .modlock import compare as compare_lock
from .modlock import lock_from_generation, read_lock, verify_generation, write_lock
from .modlock import rollback as rollback_generation
from .mods import read_active_generation
from .paths import Paths
from .portable import export_bundle, import_source, inspect_bundle, inspect_source, plan_import
from .profiles import get as get_profile
from .profiles import listing as profile_listing
from .rcon import RconClient
from .recovery import plan as recovery_plan
from .recovery import restore as recovery_restore
from .remote import S3Store
from .remotequeue import RemoteQueue, RemoteUploader
from .repair import apply as repair_apply
from .repair import inspect as repair_inspect
from .repair import plan as repair_plan
from .retention import list_manifests
from .retention import prune as prune_remote
from .storage import cleanup as storage_cleanup
from .storage import status as storage_status
from .workshop import CollectionCache, WorkshopClient

PLANNED_MAINTENANCE = {State.UPDATING.value, State.STOPPING.value}


def _log(settings_level: str = "info", file_path: str | None = None) -> Logger:
    return Logger(settings_level, file_path=file_path or None)


def _drop_privileges(settings: Settings) -> None:
    """Become the service user when the CLI was started as root.

    `docker compose exec` runs as the image's default user (root), while the
    daemon runs as PUID/PGID. Without this, an operator's backup is written
    root-owned and the restore path - correctly running as PUID - cannot read
    its own archive. Dropping here makes both paths agree.
    """
    import os

    if os.geteuid() != 0 or settings.puid <= 0:
        return
    target = f"{settings.puid}:{settings.pgid}"
    try:
        os.setgroups([])
        os.setgid(settings.pgid)
        os.setuid(settings.puid)
    except OSError as error:  # pragma: no cover - only when the ids are unusable
        raise ConfigError(
            f"cannot drop privileges to {settings.puid}:{settings.pgid}: {error}",
            hint="check PUID/PGID, or run with --user conan",
        ) from None
    os.environ["HOME"] = "/home/conan"
    print(f"conand: running as uid {target} (dropped from root)", file=sys.stderr)


def _settings_and_paths(
    args: argparse.Namespace, *, with_log_file: bool = False
) -> tuple[Settings, Paths, Logger]:
    import os

    settings = load_settings()
    _drop_privileges(settings)
    apply_timezone(settings)
    paths = Paths.from_env(settings.instance)
    if not os.access(paths.root, os.W_OK) and os.geteuid() != 0:
        raise ConfigError(
            f"{paths.root} is not writable by uid {os.geteuid()}",
            hint="the volume must be owned by PUID/PGID; the container entrypoint does this, "
            "or run with --user root for a read-only diagnosis",
        )
    level = getattr(args, "log_level", None) or settings.log_level
    log = _log(level, settings.log_file if with_log_file else None)
    return settings, paths, log


def _read_only_paths() -> Paths:
    import os

    return Paths.from_env(os.environ.get("CONANEXILES_INSTANCENAME") or None)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="conand",
        description="Conan Exiles Legacy container runtime",
    )
    parser.add_argument("--version", action="version", version=f"conand {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("serve", help="run the container lifecycle (default PID 1 command)")

    install = sub.add_parser("install", help="download or repair the Legacy server install")
    install.add_argument("--force", action="store_true", help="continue even if a journal says an update was interrupted")

    update = sub.add_parser("update", help="apply a newer Legacy build if one exists")
    update.add_argument("--check", action="store_true", help="only report whether an update is available")

    config = sub.add_parser("config", help="apply the environment to the INI files and exit")
    config.add_argument("--json", action="store_true")
    config_sub = config.add_subparsers(dest="config_command")
    config_validate = config_sub.add_parser("validate", help="check the INI files without writing anything")
    config_validate.add_argument("--json", action="store_true")
    config_diff = config_sub.add_parser("diff", help="show the changes a config apply would make")
    config_diff.add_argument("--json", action="store_true")
    config_wizard = config_sub.add_parser("wizard", help="build a .env file interactively or from answers")
    config_wizard.add_argument("--answers", type=Path, help="JSON file with variable/value pairs")
    config_wizard.add_argument("--output", type=Path, help="destination .env (default: /backups/conan.env)")
    config_wizard.add_argument("--force", action="store_true", help="overwrite an existing destination")
    config_wizard.add_argument("--json", action="store_true")

    profile = sub.add_parser("profile", help="inspect, preview or apply a configuration profile")
    profile_sub = profile.add_subparsers(dest="profile_command", required=True)
    profile_list = profile_sub.add_parser("list", help="list the versioned profiles")
    profile_list.add_argument("--json", action="store_true")
    profile_show = profile_sub.add_parser("show", help="show one profile's documented values")
    profile_show.add_argument("name")
    profile_show.add_argument("--json", action="store_true")
    profile_plan = profile_sub.add_parser("plan", help="preview the change against the current INI files")
    profile_plan.add_argument("name")
    profile_plan.add_argument("--json", action="store_true")
    profile_apply = profile_sub.add_parser("apply", help="write the profile values (server must be stopped)")
    profile_apply.add_argument("name")
    profile_apply.add_argument("--yes", action="store_true", help="actually write the INI files")
    profile_apply.add_argument("--json", action="store_true")

    mods = sub.add_parser("mods", help="apply the managed Workshop selection, then exit")
    mods_sub = mods.add_subparsers(dest="mods_command")
    mods_sub.add_parser("apply", help="download and activate MOD_IDS or MOD_COLLECTION_ID")
    mods_status = mods_sub.add_parser("status", help="read-only diagnostics for the active mods")
    mods_status.add_argument("--json", action="store_true")
    mods_status.add_argument("--verify", action="store_true", help="re-hash every active .pak")
    mods_status.add_argument("--online", action="store_true", help="look up mod titles on Steam")
    mods_plan = mods_sub.add_parser("plan", help="stage the selection and show the change plan")
    mods_plan.add_argument("--json", action="store_true")
    mods_collection = mods_sub.add_parser("collection", help="resolve a public Workshop collection")
    mods_collection.add_argument("collection_id", help="numeric Workshop collection id")
    mods_collection.add_argument("--json", action="store_true")
    mods_collection.add_argument("--offline", action="store_true", help="use the last cached resolution")
    mods_lock = mods_sub.add_parser("lock", help="record the active generation as a versioned hash lock")
    mods_lock.add_argument("--output", type=Path, help="destination (default: .conand/mod-locks/<generation>.json)")
    mods_lock.add_argument("--json", action="store_true")
    mods_export = mods_sub.add_parser("export", help="export the intent (ids) or the observed hash lock")
    mods_export.add_argument("--ids-only", action="store_true", help="write MOD_IDS=… instead of a hash lock")
    mods_export.add_argument("--output", type=Path)
    mods_export.add_argument("--json", action="store_true")
    mods_compare = mods_sub.add_parser("compare", help="compare a lockfile with the active generation")
    mods_compare.add_argument("lock", type=Path)
    mods_compare.add_argument("--json", action="store_true")
    mods_import = mods_sub.add_parser("import", help="activate the retained generation a lockfile records")
    mods_import.add_argument("lock", type=Path)
    mods_import.add_argument("--dry-run", action="store_true", help="report only (default)")
    mods_import.add_argument("--yes", action="store_true", help="actually switch the modlist")
    mods_import.add_argument("--json", action="store_true")
    mods_rollback = mods_sub.add_parser("rollback", help="point modlist.txt back at a retained generation")
    mods_rollback.add_argument("--generation", required=True)
    mods_rollback.add_argument("--yes", action="store_true", help="actually switch the modlist")
    mods_rollback.add_argument("--json", action="store_true")

    maintenance = sub.add_parser("maintenance", help="inspect or request maintenance")
    maintenance_sub = maintenance.add_subparsers(dest="maintenance_command", required=True)
    maintenance_status = maintenance_sub.add_parser("status", help="show the plan, schedule and last result")
    maintenance_status.add_argument("--json", action="store_true")
    maintenance_request = maintenance_sub.add_parser("request", help="ask the running daemon for a restart")
    maintenance_request.add_argument("--reason", default="operator request", help="short reason")
    maintenance_sub.add_parser("cancel", help="cancel a counting-down plan")

    notify = sub.add_parser("notify", help="inspect or test Discord notifications")
    notify_sub = notify.add_subparsers(dest="notify_command", required=True)
    notify_status = notify_sub.add_parser("status", help="show the notification configuration")
    notify_status.add_argument("--json", action="store_true")
    notify_test = notify_sub.add_parser("test", help="send one test event")
    notify_test.add_argument("--yes", action="store_true", help="actually send it")

    backup = sub.add_parser("backup", help="write a world archive now")
    backup.add_argument("--reason", default="manual", help="label stored in the archive name")

    restore = sub.add_parser("restore", help="restore a world archive (server must be stopped)")
    restore.add_argument("archive", type=Path)
    restore.add_argument("--yes", action="store_true", help="actually modify the volumes")
    restore.add_argument("--allow-unverified", action="store_true", help="accept an archive without a valid checksum")

    backups = sub.add_parser("backups", help="list, verify and manage archives")
    backups_sub = backups.add_subparsers(dest="backups_command", required=True)
    backups_list = backups_sub.add_parser("list", help="list local archives")
    backups_list.add_argument("--json", action="store_true")
    backups_verify = backups_sub.add_parser("verify", help="verify one local archive")
    backups_verify.add_argument("archive", type=Path)
    backups_verify.add_argument("--json", action="store_true")

    remote = backups_sub.add_parser("remote", help="offsite backups on S3-compatible storage")
    remote_sub = remote.add_subparsers(dest="remote_command", required=True)
    remote_status = remote_sub.add_parser("status", help="queue state and configuration summary")
    remote_status.add_argument("--json", action="store_true")
    remote_list = remote_sub.add_parser("list", help="list completed remote backups")
    remote_list.add_argument("--json", action="store_true")
    remote_verify = remote_sub.add_parser("verify", help="verify one remote backup")
    remote_verify.add_argument("backup_id")
    remote_verify.add_argument("--deep", action="store_true", help="download and hash the archive")
    remote_verify.add_argument("--json", action="store_true")
    remote_sync = remote_sub.add_parser("sync", help="retry failed uploads and drain the queue now")
    remote_sync.add_argument("--json", action="store_true")
    remote_prune = remote_sub.add_parser("prune", help="delete old remote backups (dry run by default)")
    remote_prune.add_argument("--dry-run", action="store_true", help="report only (default)")
    remote_prune.add_argument("--yes", action="store_true", help="actually delete")
    remote_prune.add_argument("--json", action="store_true")
    remote_restore = remote_sub.add_parser("restore", help="restore a remote backup (server must be stopped)")
    remote_restore.add_argument("backup_id")
    remote_restore.add_argument("--dry-run", action="store_true", help="report only (default)")
    remote_restore.add_argument("--yes", action="store_true", help="actually restore")
    remote_restore.add_argument("--install", action="store_true", help="install the Legacy depot if it is missing")
    remote_restore.add_argument("--skip-mods", action="store_true", help="do not rehydrate Workshop mods")
    remote_restore.add_argument("--json", action="store_true")

    doctor = sub.add_parser("doctor", help="read-only health checks")
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument("--online", action="store_true", help="allow bounded network probes (A2S, metrics)")

    diagnostics = sub.add_parser("diagnostics", help="export a redacted support bundle")
    diagnostics_sub = diagnostics.add_subparsers(dest="diagnostics_command", required=True)
    diagnostics_export = diagnostics_sub.add_parser("export", help="write a tar.gz bundle")
    diagnostics_export.add_argument("--output", required=True, type=Path)
    diagnostics_export.add_argument("--include-logs", action="store_true", help="include the redacted runtime log")
    diagnostics_export.add_argument("--json", action="store_true")

    metrics = sub.add_parser("metrics", help="print the current metrics snapshot")
    metrics.add_argument("--json", action="store_true")

    recovery = sub.add_parser("recovery", help="plan a disaster recovery")
    recovery_sub = recovery.add_subparsers(dest="recovery_command", required=True)
    recovery_plan_cmd = recovery_sub.add_parser("plan", help="describe what a remote restore would do")
    recovery_plan_cmd.add_argument("backup_id")
    recovery_plan_cmd.add_argument("--json", action="store_true")
    recovery_drill = recovery_sub.add_parser("drill", help="download, decrypt and verify a remote backup in isolation")
    recovery_drill.add_argument("--backup-id", help="backup to drill (default: the newest completed one)")
    recovery_drill.add_argument("--keep", action="store_true", help="keep the private working copy for inspection")
    recovery_drill.add_argument("--json", action="store_true")

    storage = sub.add_parser("storage", help="report or clean managed storage")
    storage_sub = storage.add_subparsers(dest="storage_command", required=True)
    storage_status_cmd = storage_sub.add_parser("status", help="measure volumes, archives, staging and generations")
    storage_status_cmd.add_argument("--json", action="store_true")
    storage_cleanup_cmd = storage_sub.add_parser("cleanup", help="remove only inactive managed artifacts")
    storage_cleanup_cmd.add_argument("--dry-run", action="store_true", help="report only (default)")
    storage_cleanup_cmd.add_argument("--yes", action="store_true", help="actually delete")
    storage_cleanup_cmd.add_argument("--json", action="store_true")

    brake = sub.add_parser("crash-brake", help="inspect or reset the persisted crash-loop brake")
    brake_sub = brake.add_subparsers(dest="brake_command", required=True)
    brake_status = brake_sub.add_parser("status", help="show the persisted crash window")
    brake_status.add_argument("--json", action="store_true")
    brake_reset = brake_sub.add_parser("reset", help="clear the brake after fixing the cause")
    brake_reset.add_argument("--json", action="store_true")
    brake_reset.add_argument(
        "--resume",
        action="store_true",
        help="explicitly ask a running supervisor to clear the brake and resume (the default)",
    )
    brake_reset.add_argument(
        "--offline",
        action="store_true",
        help="only clear the persisted state; send no request to a running supervisor",
    )
    brake_reset.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="seconds to wait for the supervisor to acknowledge (default 15)",
    )

    status = sub.add_parser("status", help="show the runtime state")
    status.add_argument("--json", action="store_true")
    status.add_argument("--no-query", action="store_true", help="do not send a live A2S query")

    sub.add_parser("healthcheck", help="Docker HEALTHCHECK entry point")

    rcon = sub.add_parser("rcon", help="send one command to the local RCON endpoint")
    rcon.add_argument("rcon_command", nargs=argparse.REMAINDER, metavar="command")

    admin = sub.add_parser("admin", help="private RCON player administration")
    admin_sub = admin.add_subparsers(dest="admin_command", required=True)
    admin_players = admin_sub.add_parser("players", help="read-only player listing")
    admin_players.add_argument("--json", action="store_true")
    for name, help_text, argument in (
        ("broadcast", "send a chat message to every player", "message"),
        ("kick", "kick one player", "player_id"),
        ("ban", "ban one player", "player_id"),
        ("whitelist", "whitelist one player", "player_id"),
    ):
        admin_action = admin_sub.add_parser(name, help=help_text)
        admin_action.add_argument(argument)
        admin_action.add_argument("--yes", action="store_true", help="actually send it")
        admin_action.add_argument("--json", action="store_true")

    repair = sub.add_parser("repair", help="inspect, plan and apply bounded install repairs")
    repair_sub = repair.add_subparsers(dest="repair_command", required=True)
    repair_inspect_cmd = repair_sub.add_parser("inspect", help="classify the install without changing it")
    repair_inspect_cmd.add_argument("--deep", action="store_true", help="also re-hash the active mod paks")
    repair_inspect_cmd.add_argument("--json", action="store_true")
    repair_plan_cmd = repair_sub.add_parser("plan", help="show the bounded steps a repair would run")
    repair_plan_cmd.add_argument("--reinit-prefix", action="store_true", help="include the Wine prefix rename")
    repair_plan_cmd.add_argument("--deep", action="store_true")
    repair_plan_cmd.add_argument("--json", action="store_true")
    repair_apply_cmd = repair_sub.add_parser("apply", help="run the plan (server must be stopped)")
    repair_apply_cmd.add_argument("--yes", action="store_true", help="actually change the install")
    repair_apply_cmd.add_argument("--reinit-prefix", action="store_true", help="rename the Wine prefix")
    repair_apply_cmd.add_argument("--deep", action="store_true")
    repair_apply_cmd.add_argument("--max-attempts", type=int, default=1, help="bounded retries per step (hard cap 3)")
    repair_apply_cmd.add_argument("--json", action="store_true")

    migrate = sub.add_parser("migrate", help="inspect and import a world from another installation")
    migrate_sub = migrate.add_subparsers(dest="migrate_command", required=True)
    migrate_inspect = migrate_sub.add_parser("inspect", help="read-only description of a source tree or archive")
    migrate_inspect.add_argument("source", type=Path)
    migrate_inspect.add_argument("--json", action="store_true")
    migrate_plan = migrate_sub.add_parser("plan", help="show what an import would change (writes nothing)")
    migrate_plan.add_argument("source", type=Path)
    migrate_plan.add_argument("--json", action="store_true")
    migrate_import = migrate_sub.add_parser("import", help="copy the world, config and modlist into this volume")
    migrate_import.add_argument("source", type=Path)
    migrate_import.add_argument("--yes", action="store_true", help="actually modify the volumes")
    migrate_import.add_argument(
        "--attest-legacy",
        action="store_true",
        help="accept a source that cannot prove it came from Conan Exiles Legacy",
    )
    migrate_import.add_argument("--install", action="store_true", help="install the Legacy depot afterwards")
    migrate_import.add_argument("--json", action="store_true")

    server = sub.add_parser("server", help="export, inspect or import a portable server bundle")
    server_sub = server.add_subparsers(dest="server_command", required=True)
    server_export = server_sub.add_parser("export", help="write a portable bundle (no depot, no wine prefix)")
    server_export.add_argument("--output", type=Path, help="destination file (default: /backups/server-export-<stamp>.tar.gz)")
    server_export.add_argument(
        "--include-secrets",
        action="store_true",
        help="keep passwords in the bundle; requires --encrypt-recipient",
    )
    server_export.add_argument("--encrypt-recipient", help="age X25519 recipient for the bundle")
    server_export.add_argument("--include-mod-paks", action="store_true", help="embed the managed .pak files (private backup only)")
    server_export.add_argument("--json", action="store_true")
    server_inspect = server_sub.add_parser("inspect", help="validate a bundle and show its manifest")
    server_inspect.add_argument("archive", type=Path)
    server_inspect.add_argument("--json", action="store_true")
    server_import = server_sub.add_parser("import", help="restore a bundle into this volume")
    server_import.add_argument("archive", type=Path)
    server_import.add_argument("--dry-run", action="store_true", help="report only (default)")
    server_import.add_argument("--yes", action="store_true", help="actually modify the volumes")
    server_import.add_argument("--attest-legacy", action="store_true", help="accept a bundle without branch evidence")
    server_import.add_argument("--install", action="store_true", help="install the Legacy depot afterwards")
    server_import.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "serve": cmd_serve,
        "install": cmd_install,
        "update": cmd_update,
        "config": cmd_config,
        "profile": cmd_profile,
        "mods": cmd_mods,
        "maintenance": cmd_maintenance,
        "notify": cmd_notify,
        "backup": cmd_backup,
        "restore": cmd_restore,
        "backups": cmd_backups,
        "doctor": cmd_doctor,
        "diagnostics": cmd_diagnostics,
        "metrics": cmd_metrics,
        "recovery": cmd_recovery,
        "storage": cmd_storage,
        "crash-brake": cmd_crash_brake,
        "status": cmd_status,
        "healthcheck": cmd_healthcheck,
        "rcon": cmd_rcon,
        "migrate": cmd_migrate,
        "server": cmd_server,
        "admin": cmd_admin,
        "repair": cmd_repair,
    }
    try:
        return handlers[args.command](args)
    except ConfigError as error:
        sys.stderr.write(f"configuration error: {error.message}\n")
        if error.hint:
            sys.stderr.write(f"hint: {error.hint}\n")
        return error.exit_code
    except ConanError as error:
        sys.stderr.write(f"error: {error.message}\n")
        if error.hint:
            sys.stderr.write(f"hint: {error.hint}\n")
        return error.exit_code
    except KeyboardInterrupt:  # pragma: no cover - interactive use
        return 130


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
def cmd_serve(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args, with_log_file=True)
    for warning in settings.warnings:
        log.warn(warning)
    daemon = Daemon(settings, paths, log)
    return daemon.serve()


def cmd_install(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    daemon = Daemon(settings, paths, log, run_forever=False)
    paths.ensure()
    if not daemon._recover_interrupted_update() and not args.force:
        return 1
    available = daemon._resolve_available_build(required=True)
    assert available is not None
    try:
        daemon.steam.install_or_update(available)
        daemon._mark_verified(available)
    except ConanError as error:
        log.error("install failed", reason=error.message)
        return error.exit_code
    log.info("install verified", build=available)
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    daemon = Daemon(settings, paths, log, run_forever=False)
    paths.ensure()
    installed = daemon.steam.installed_build()
    available = daemon._resolve_available_build(required=True)
    assert available is not None
    if args.check:
        state = "update-available" if installed != available else "current"
        print(json.dumps({"installed": installed, "available": available, "state": state}))
        return 0
    if installed == available and daemon._legacy_ready():
        log.info("already current", build=installed)
        return 0
    if not daemon._update_now(available, prior=installed):
        return 1
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    command = getattr(args, "config_command", None)
    if command == "validate":
        return cmd_config_validate(args)
    if command == "diff":
        return cmd_config_diff(args)
    if command == "wizard":
        return cmd_config_wizard(args)
    settings, paths, log = _settings_and_paths(args)
    daemon = Daemon(settings, paths, log, run_forever=False)
    paths.ensure()
    result = daemon._apply_config()
    print(
        json.dumps(
            {
                "changes": result.changes,
                "first_install": result.first_install,
                "game_port": result.game_port,
                "query_port": result.query_port,
                "warnings": result.warnings,
                "profile": result.profile,
                "profile_keys": result.profile_keys,
                "profile_skipped": result.profile_skipped,
            },
            indent=2,
        )
    )
    return 0


def _mask_detail(entry: dict) -> dict:
    if entry.get("secret"):
        return {**entry, "before": "***" if entry.get("before") else None, "after": "***"}
    return entry


def _scan_ini(paths: Paths) -> tuple[list[dict], list[str]]:
    """Structural validation of the INI files, without writing."""
    from .ini import IniDocument

    issues: list[dict] = []
    directory = paths.config_dir
    if not directory.is_dir():
        return issues, []
    files = sorted(directory.glob("*.ini"))
    for ini in files:
        try:
            document = IniDocument.from_path(ini)
        except OSError as error:
            issues.append({"file": ini.name, "detail": f"cannot be read: {error.strerror}"})
            continue
        if not document.sections():
            issues.append({"file": ini.name, "detail": "has no [section] header"})
        section: str | None = None
        keys: dict[str, set[str]] = {}
        for line in document.lines:
            stripped = line.strip()
            if not stripped or stripped.startswith((";", "#")):
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                section = stripped[1:-1].strip()
                keys.setdefault(section.lower(), set())
                continue
            if "=" not in line:
                issues.append({"file": ini.name, "detail": f"line is neither a section nor key=value: {stripped[:60]}"})
                continue
            key = line.split("=", 1)[0].strip()
            if section is None:
                issues.append({"file": ini.name, "detail": f"key {key} appears before any [section]"})
                continue
            if key.lower() in keys[section.lower()]:
                issues.append({"file": ini.name, "detail": f"duplicate key [{section}] {key}"})
            keys[section.lower()].add(key.lower())
    return issues, [path.name for path in files]


def cmd_config_validate(args: argparse.Namespace) -> int:
    settings = load_settings()
    paths = _read_only_paths()
    issues, files = _scan_ini(paths)
    warnings: list[str] = []
    server_settings = paths.config_dir / "ServerSettings.ini"
    if server_settings.is_file():
        from .ini import IniDocument as _Ini

        document = _Ini.from_path(server_settings)
        configured = document.get("ServerSettings", "AdminPassword")
        if configured is not None and configured != settings.admin_password:
            warnings.append(
                "ServerSettings.ini AdminPassword differs from ADMIN_PASSWORD; the next start rewrites it"
            )
    payload = {
        "ok": not issues,
        "config_dir": str(paths.config_dir),
        "files": files,
        "issues": issues,
        "warnings": warnings,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        if not files:
            print("config       no INI files yet (the first start creates them)")
        for name in files:
            print(f"file         {name}")
        for issue in issues:
            print(f"error        {issue['file']}: {issue['detail']}")
        for warning in warnings:
            print(f"warning      {warning}")
        print(f"result       {'ok' if payload['ok'] else 'problems found'}")
    return 0 if payload["ok"] else 1


def cmd_config_diff(args: argparse.Namespace) -> int:
    import os

    settings = load_settings()
    paths = _read_only_paths()
    result = Configurator(settings, paths, _log(settings.log_level), env=os.environ).preview()
    details = [_mask_detail(entry) for entry in result.details]
    payload = {
        "changes": details,
        "count": len(details),
        "profile": result.profile,
        "profile_keys": result.profile_keys,
        "profile_skipped": result.profile_skipped,
        "first_install": result.first_install,
        "game_port": result.game_port,
        "query_port": result.query_port,
        "warnings": result.warnings,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        if result.first_install:
            print("install      the first start would create ServerSettings.ini")
        for entry in details:
            before = entry["before"] if entry["before"] is not None else "—"
            print(f"{entry['file']:<22} [{entry['section']}] {entry['key']}: {before} -> {entry['after']}")
        for skipped in result.profile_skipped:
            print(f"profile      skipped {skipped}")
        for warning in result.warnings:
            print(f"warning      {warning}")
        print(f"result       {len(details)} change(s)")
    return 0 if not details else 1


WIZARD_VARIABLES = (
    "SERVER_NAME",
    "SERVER_PASSWORD",
    "MAX_PLAYERS",
    "GAME_PORT",
    "QUERY_PORT",
    "SERVER_PROFILE",
    "BACKUP_ENABLED",
)


def _dotenv_line(key: str, value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ConanError(f"{key} must not contain a newline")
    if "$" in value:
        raise ConanError(
            f"{key} must not contain '$'",
            hint="Compose would interpolate it; use a value without '$' or edit the .env file by hand",
        )
    if any(character in value for character in ' "\'#\t') or value != value.strip():
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'{key}="{escaped}"'
    return f"{key}={value}"


def _wizard_answers(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ConanError(f"cannot read answers file {path}: {error}") from None
    if not isinstance(data, dict):
        raise ConanError("the answers file must be a JSON object of VARIABLE: value")
    allowed = {"ADMIN_PASSWORD", *WIZARD_VARIABLES}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConanError(
            "the answers file contains unsupported variables: " + ", ".join(unknown),
            hint="supported: " + ", ".join(sorted(allowed)),
        )
    answers: dict[str, str] = {}
    for key, value in data.items():
        if not isinstance(value, (str, int, float, bool)):
            raise ConanError(f"{key} must be a string, number or boolean")
        answers[key] = str(value)
    return answers


def _wizard_interactive() -> dict[str, str]:
    import getpass
    import sys as _sys

    if not _sys.stdin.isatty():
        raise ConanError(
            "the wizard needs a terminal",
            hint="use --answers FILE for noninteractive use",
        )
    answers: dict[str, str] = {}
    name = input("Server name [Conan Exiles Legacy]: ").strip()
    if name:
        answers["SERVER_NAME"] = name
    while True:
        password = getpass.getpass("Admin password (min 8 characters): ")
        if len(password) < 8:
            print("  too short; try again")
            continue
        confirm = getpass.getpass("Repeat the admin password: ")
        if password != confirm:
            print("  the passwords differ; try again")
            continue
        answers["ADMIN_PASSWORD"] = password
        break
    join = getpass.getpass("Join password (leave empty for a public server): ")
    if join:
        answers["SERVER_PASSWORD"] = join
    players = input("Max players [20]: ").strip()
    if players:
        answers["MAX_PLAYERS"] = players
    port = input("Game port [7777]: ").strip()
    if port:
        answers["GAME_PORT"] = port
    query = input("Query port [27015]: ").strip()
    if query:
        answers["QUERY_PORT"] = query
    print("Profiles: " + ", ".join(str(item["name"]) for item in profile_listing()))
    profile = input("Profile [none]: ").strip()
    if profile:
        answers["SERVER_PROFILE"] = profile
    backups = input("Local backups enabled? [Y/n]: ").strip().lower()
    if backups in {"n", "no"}:
        answers["BACKUP_ENABLED"] = "false"
    return answers


def cmd_config_wizard(args: argparse.Namespace) -> int:
    answers = _wizard_answers(args.answers) if args.answers else _wizard_interactive()
    if not answers.get("ADMIN_PASSWORD"):
        raise ConfigError("ADMIN_PASSWORD is required", hint="the wizard asks for it; an answers file must include it")
    env: dict[str, str] = {"ADMIN_PASSWORD": answers["ADMIN_PASSWORD"]}
    for key in WIZARD_VARIABLES:
        value = answers.get(key, "")
        if value != "":
            env[key] = value
    settings = load_settings(env)
    lines = [
        "# Generated by `conand config wizard`.",
        "# Review it, then point Compose at it with `env_file: [./conan.env]`.",
        "# Secrets stay in this file: keep it mode 0600 and never commit it.",
        "",
    ]
    for key in ("SERVER_NAME", "ADMIN_PASSWORD", "SERVER_PASSWORD", *WIZARD_VARIABLES[2:]):
        if key in env:
            lines.append(_dotenv_line(key, env[key]))
    output = (args.output or (paths_default_backups() / "conan.env")).expanduser()
    if output.exists() and not args.force:
        raise ConanError(
            f"{output} already exists",
            hint="pass --force to overwrite it, or choose another --output",
        )
    write_text_atomic(output, "\n".join(lines) + "\n", mode=0o600)
    compose = "\n".join(
        [
            "services:",
            "  conan:",
            f"    image: ghcr.io/porkmagus/conanexileslegacy:{__version__}",
            "    env_file: [./conan.env]",
            "    ports:",
            f'      - "{settings.game_port}:{settings.game_port}/udp"',
            f'      - "{settings.pinger_port}:{settings.pinger_port}/udp"',
            f'      - "{settings.query_port}:{settings.query_port}/udp"',
            "    volumes:",
            '      - "./data:/conanexiles"',
            '      - "./wine:/wine"',
            '      - "./backups:/backups"',
            "    restart: unless-stopped",
        ]
    )
    payload = {
        "written": str(output),
        "variables": sorted(env),
        "profile": settings.profile,
        "compose": compose,
        "note": "no container was started or changed",
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"written      {payload['written']}")
        print(f"variables    {', '.join(payload['variables'])}")
        print(f"profile      {payload['profile'] or 'none'}")
        print("nothing was started; this file is a suggestion you review first")
        print()
        print(compose)
    return 0


def paths_default_backups() -> Path:
    return _read_only_paths().backups


def _backup_config(paths: Paths, log: Logger) -> Path | None:
    import shutil

    if not paths.config_dir.is_dir():
        return None
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    target = paths.backups / f"config-{stamp}"
    target.mkdir(parents=True, exist_ok=True)
    for ini in sorted(paths.config_dir.glob("*.ini")):
        shutil.copyfile(ini, target / ini.name)
    log.info("config backup written", path=str(target))
    return target


def _profile_payload(name: str, settings: Settings, paths: Paths, log: Logger, *, overwrite: bool) -> dict:
    result = Configurator(
        settings,
        paths,
        log,
        profile=name,
        overwrite_profile=overwrite,
    ).preview()
    return {
        "profile": name,
        "settings": result.profile_keys,
        "skipped": result.profile_skipped,
        "changes": [_mask_detail(entry) for entry in result.details],
        "count": len(result.details),
        "warnings": result.warnings,
    }


def cmd_profile(args: argparse.Namespace) -> int:
    command = args.profile_command
    if command == "list":
        payload = profile_listing()
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for entry in payload:
                print(f"{entry['name']:<12} v{entry['version']}  {entry['settings']} setting(s)  {entry['summary']}")
        return 0
    try:
        profile = get_profile(args.name)
    except KeyError:
        raise ConanError(
            f"unknown profile {args.name!r}",
            hint="run `conand profile list`",
        ) from None
    if command == "show":
        payload = profile.as_dict()
        payload["overridden_by_environment"] = [
            item.variable for item in profile.settings if item.variable in __import__("os").environ
        ]
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"profile      {profile.name} (v{profile.version})")
            print(f"summary      {profile.summary}")
            for item in profile.settings:
                print(f"{item.file:<20} [{item.section}] {item.key} = {item.value}   (override: {item.variable})")
            if not profile.settings:
                print("settings     none; this profile changes nothing")
            if payload["overridden_by_environment"]:
                print(f"env wins     {', '.join(payload['overridden_by_environment'])}")
        return 0

    settings = load_settings()
    paths = _read_only_paths()
    log = _log(settings.log_level)
    if command == "plan":
        payload = _profile_payload(profile.name, settings, paths, log, overwrite=True)
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for entry in payload["changes"]:
                before = entry["before"] if entry["before"] is not None else "—"
                print(f"{entry['file']:<22} [{entry['section']}] {entry['key']}: {before} -> {entry['after']}")
            for skipped in payload["skipped"]:
                print(f"skipped      {skipped}")
            print(f"result       {payload['count']} change(s)")
        return 0

    if command != "apply":
        raise ConanError(f"unknown profile command {command!r}")  # pragma: no cover - argparse guards
    settings, paths, log = _settings_and_paths(args)
    if lock_is_held(paths.locks_dir / "lifecycle.lock"):
        raise ConanError(
            "the server is running",
            hint="stop the container before changing the profile of an existing world",
        )
    payload = _profile_payload(profile.name, settings, paths, log, overwrite=True)
    if not args.yes:
        if args.json:
            print(json.dumps({**payload, "applied": False}, indent=2))
        else:
            for entry in payload["changes"]:
                before = entry["before"] if entry["before"] is not None else "—"
                print(f"{entry['file']:<22} [{entry['section']}] {entry['key']}: {before} -> {entry['after']}")
            print("dry run: re-run with --yes to write these values")
        return 0
    backup = _backup_config(paths, log)
    result = Configurator(settings, paths, log, profile=profile.name, overwrite_profile=True).apply()
    wrote = [_mask_detail(entry) for entry in result.details]
    output = {
        "applied": True,
        "profile": profile.name,
        "changes": wrote,
        "count": len(wrote),
        "config_backup": str(backup) if backup else None,
        "warnings": result.warnings,
    }
    if args.json:
        print(json.dumps(output, indent=2))
    else:
        for entry in wrote:
            print(f"{entry['file']:<22} [{entry['section']}] {entry['key']} = {entry['after']}")
        print(f"changes      {output['count']}")
        if backup is not None:
            print(f"rollback     copy {backup}/*.ini back into the config volume")
        else:
            print("rollback     no INI files existed before this change")
    return 0


def cmd_mods(args: argparse.Namespace) -> int:
    command = getattr(args, "mods_command", None)
    if command in (None, "apply"):
        return cmd_mods_apply(args)
    if command == "status":
        return cmd_mods_status(args)
    if command == "plan":
        return cmd_mods_plan(args)
    if command == "collection":
        return cmd_mods_collection(args)
    if command == "lock":
        return cmd_mods_lock(args)
    if command == "export":
        return cmd_mods_export(args)
    if command == "compare":
        return cmd_mods_compare(args)
    if command == "import":
        return cmd_mods_import(args)
    if command == "rollback":
        return cmd_mods_rollback(args)
    raise ConanError(f"unknown mods command {command!r}")  # pragma: no cover - argparse guards


def cmd_mods_apply(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    daemon = Daemon(settings, paths, log, run_forever=False)
    paths.ensure()
    try:
        generation = daemon._prepare_mods()
    except ConanError as error:
        log.error("mods failed", reason=error.message)
        return error.exit_code
    if generation is None:
        print(json.dumps({"mode": "preserved" if not settings.mods.managed else "unchanged"}))
    else:
        payload = {
            "mode": "managed",
            "source": settings.mods.source,
            "generation": generation.generation_id,
            "paks": len(generation.files),
        }
        if settings.mods.collection_id:
            payload["collection_id"] = settings.mods.collection_id
        print(json.dumps(payload))
    return 0


def _human_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


def _mod_names(paths: Paths, settings: Settings, log: Logger, *, online: bool) -> dict[int, str]:
    names: dict[int, str] = {}
    collection_id = settings.mods.collection_id
    if collection_id:
        cached = CollectionCache(paths.collection_cache).load(collection_id)
        if cached is not None:
            names.update({entry.item_id: entry.title for entry in cached.entries if entry.title})
    if online:
        ids = list(settings.mods.ids)
        if ids:
            try:
                metadata = WorkshopClient().published_file_details(ids)
            except ConanError as error:
                log.warn("cannot look up mod titles", reason=error.message)
            else:
                names.update({mod_id: item.title for mod_id, item in metadata.items() if item.title})
    return names


def cmd_mods_status(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    daemon = Daemon(settings, paths, log, run_forever=False)
    names = _mod_names(paths, settings, log, online=args.online)
    diagnostics = daemon.mod_manager.diagnostics(verify_hashes=args.verify, names=names)
    collection_id = settings.mods.collection_id
    if collection_id:
        cached = CollectionCache(paths.collection_cache).load(collection_id)
        if cached is not None:
            by_id = {entry.item_id: entry for entry in cached.entries}
            for entry in diagnostics.get("mods", []):
                meta = by_id.get(int(entry["id"]))
                if meta is not None:
                    entry["name"] = entry["name"] or meta.title
                    entry["unavailable"] = meta.status not in ("ok", "duplicate")
                    entry["known_wrong_app"] = meta.status == "wrong-app"
    if args.json:
        print(json.dumps(diagnostics, indent=2))
        return 0
    mode = diagnostics["mode"]
    source = diagnostics["source"]
    suffix = f" (collection {collection_id})" if collection_id else ""
    print(f"mode        {mode} ({source}){suffix}")
    generation = diagnostics.get("generation") or "—"
    print(f"generation  {generation}")
    for entry in diagnostics.get("mods", []):
        label = entry.get("name") or ""
        state = entry.get("verification")
        flags = []
        if entry.get("known_wrong_app"):
            flags.append("wrong-app")
        if entry.get("unavailable"):
            flags.append("unavailable")
        note = f" [{' '.join(flags)}]" if flags else ""
        print(
            f"{entry['order']:>3}  {entry['id']:<12}  {state:<15} "
            f"{entry['files']:>2} pak {_human_bytes(int(entry['bytes'])):>10}  {label}{note}".rstrip()
        )
    if not diagnostics.get("mods"):
        print("            no managed mods")
    last = diagnostics.get("last_check") or {}
    if last:
        print(
            f"last check  {last.get('result', 'unknown')}  "
            f"generation={last.get('generation')}  error={last.get('error') or '—'}"
        )
    return 0


def cmd_mods_plan(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    daemon = Daemon(settings, paths, log, run_forever=False)
    paths.ensure()
    selection = settings.mods
    if not selection.managed:
        raise ConanError(
            "no managed mod selection to plan",
            hint="set MOD_IDS or MOD_COLLECTION_ID first",
        )
    if selection.source == "collection":
        try:
            selection, resolved = daemon.resolve_collection_selection()
        except ConanError as error:
            log.error("collection resolution failed", reason=error.message)
            return error.exit_code
        for warning in resolved.warnings:
            log.warn(warning)
    plan = daemon.mod_manager.plan(selection)
    if args.json:
        print(json.dumps(plan.as_dict(), indent=2))
        return 0
    print(f"source        {plan.source}")
    if plan.collection_id:
        print(f"collection    {plan.collection_id}")
    print(f"verification  {plan.verification}")
    print(f"active        {plan.fingerprint_before or '—'}")
    print(f"candidate     {plan.fingerprint_after or '—'}")
    print(f"added         {', '.join(map(str, plan.added)) or '—'}")
    print(f"removed       {', '.join(map(str, plan.removed)) or '—'}")
    print(f"changed       {', '.join(map(str, plan.changed)) or '—'}")
    print(f"reordered     {', '.join(map(str, plan.reordered)) or '—'}")
    print(f"unchanged     {len(plan.unchanged)}")
    print(f"unavailable   {', '.join(map(str, plan.unavailable)) or '—'}")
    if plan.has_changes:
        print("result        a restart would activate a new generation")
    else:
        print("result        the active generation already matches; nothing to do")
    return 0


def cmd_mods_collection(args: argparse.Namespace) -> int:
    paths = _read_only_paths()
    try:
        collection_id = int(args.collection_id)
    except ValueError:
        raise ConanError(f"{args.collection_id!r} is not a numeric Workshop id") from None
    if collection_id <= 0:
        raise ConanError("the collection id must be greater than zero")
    if args.offline:
        cached = CollectionCache(paths.collection_cache).load(collection_id)
        if cached is None:
            raise ConanError(
                f"no cached resolution for collection {collection_id}",
                hint="run the command without --offline once to populate the cache",
            )
        resolved = cached
    else:
        resolved = WorkshopClient().resolve_collection(collection_id)
        with contextlib.suppress(OSError):
            CollectionCache(paths.collection_cache).store(resolved)
    if args.json:
        print(json.dumps(resolved.as_dict(), indent=2))
        return 0
    print(f"collection   {resolved.collection_id}")
    print(f"resolved at  {resolved.resolved_at}")
    print(f"items        {len(resolved.items)}")
    if resolved.cached:
        print("source       cache (not a fresh Steam response)")
    for entry in resolved.entries:
        label = entry.title or ""
        print(
            f"{entry.order if entry.order is not None else '-':>3}  "
            f"{entry.item_id:<12}  {entry.status:<18} {label}".rstrip()
        )
    if resolved.duplicates:
        print(f"duplicates   {', '.join(map(str, resolved.duplicates))}")
    for warning in resolved.warnings:
        print(f"warning      {warning}")
    print(f"MOD_IDS={resolved.mod_ids}")
    return 0


def _installed_build(paths: Paths) -> str | None:
    import re

    try:
        text = paths.manifest.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r'"buildid"\s+"(\d+)"', text)
    return match.group(1) if match else None


def _lock_payload(path: Path, lock, generation) -> dict:
    return {
        "written": str(path),
        "generation": lock.generation,
        "ids": list(lock.ids),
        "paks": len(lock.paks),
        "bytes": lock.total_bytes,
        "game_build": lock.build,
        "source": lock.source,
        "collection_id": lock.collection_id,
        "active": generation.generation_id,
    }


def cmd_mods_lock(args: argparse.Namespace) -> int:
    settings, paths, _log = _settings_and_paths(args)
    active = read_active_generation(paths)
    if active is None:
        raise ConanError(
            "there is no managed generation active",
            hint="run `conand mods apply` first; a lock records what is actually active",
        )
    lock = lock_from_generation(
        active,
        build=_installed_build(paths),
        source=settings.mods.source,
        collection_id=settings.mods.collection_id,
    )
    output = args.output or (paths.modlocks_dir / f"{active.generation_id}.json")
    write_lock(output, lock)
    payload = _lock_payload(output, lock, active)
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"written      {payload['written']}")
        print(f"generation   {payload['generation']}")
        print(f"ids          {', '.join(map(str, payload['ids']))}")
        print(f"paks         {payload['paks']}  ({payload['bytes']} bytes)")
        print(f"build        {payload['game_build'] or '—'}")
        print("pin it       set MOD_LOCK_FILE to this file to refuse any other bytes")
    return 0


def cmd_mods_export(args: argparse.Namespace) -> int:
    if not args.ids_only:
        return cmd_mods_lock(args)
    settings, paths, _log = _settings_and_paths(args)
    active = read_active_generation(paths)
    ids = list(settings.mods.ids) or (list(active.ids) if active is not None else [])
    if not ids:
        raise ConanError(
            "there is no mod selection to export",
            hint="set MOD_IDS or activate a managed collection first",
        )
    body = "MOD_IDS=" + ",".join(map(str, ids)) + "\n"
    if args.output:
        write_text_atomic(args.output.expanduser(), body, mode=0o640)
    if args.json:
        print(json.dumps({"mode": "intent", "ids": ids, "written": str(args.output) if args.output else None}))
    else:
        sys.stdout.write(body)
        if args.output:
            print(f"written      {args.output}")
    return 0


def cmd_mods_compare(args: argparse.Namespace) -> int:
    paths = _read_only_paths()
    lock = read_lock(args.lock)
    active = read_active_generation(paths)
    comparison = compare_lock(lock, active)
    payload = comparison.as_dict()
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"expected     {payload['expected_generation']}")
        print(f"active       {payload['actual_generation'] or '—'}")
        print(f"order        {'match' if payload['order_matches'] else 'differs'}")
        for kind in ("missing", "changed", "extra"):
            for name in payload[kind]:
                print(f"{kind:<12} {name}")
        print(f"result       {'match' if payload['matches'] else 'mismatch'}")
    return 0 if comparison.matches else 1


def _pre_change_backup(settings: Settings, paths: Paths, log: Logger):
    def _run() -> None:
        if not settings.backup_enabled:
            return
        manager = BackupManager(settings, paths, log)
        if not manager.has_world():
            return
        info = manager.create(reason="pre-mod-rollback")
        if info is not None:
            log.info("pre-rollback backup written", archive=info.path.name)

    return _run


def cmd_mods_import(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    lock = read_lock(args.lock)
    try:
        generation = verify_generation(paths, lock.generation)
    except ConanError as error:
        payload = {
            "available": False,
            "generation": lock.generation,
            "ids": list(lock.ids),
            "reason": error.message,
            "hint": (
                "Steam does not promise historic Workshop downloads; only a retained generation "
                "or a bundle with --include-mod-paks can reproduce these exact bytes. "
                "Re-lock after `conand mods apply` to accept the current bytes."
            ),
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"generation   {payload['generation']}")
            print(f"available    no: {payload['reason']}")
            print(f"MOD_IDS={','.join(map(str, payload['ids']))}")
            print(f"hint         {payload['hint']}")
        return 1
    if args.dry_run and args.yes:
        raise ConanError("--yes and --dry-run are mutually exclusive")
    payload = {
        "available": True,
        "generation": generation.generation_id,
        "ids": list(generation.ids),
        "paks": len(generation.files),
        "bytes": sum(item.size for item in generation.files),
        "applied": bool(args.yes),
    }
    if not args.yes:
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"generation   {payload['generation']}")
            print(f"paks         {payload['paks']}  ({payload['bytes']} bytes)")
            print("dry run: re-run with --yes to activate this generation")
        return 0
    rollback_generation(
        paths,
        log,
        generation.generation_id,
        before_activate=_pre_change_backup(settings, paths, log),
    )
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"activated    {payload['generation']}")
        print("the game must restart to load the restored modlist")
    return 0


def cmd_mods_rollback(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    generation = verify_generation(paths, args.generation)
    payload = {
        "generation": generation.generation_id,
        "ids": list(generation.ids),
        "paks": len(generation.files),
        "bytes": sum(item.size for item in generation.files),
        "applied": bool(args.yes),
    }
    if not args.yes:
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"generation   {payload['generation']}")
            print(f"paks         {payload['paks']}  ({payload['bytes']} bytes)")
            print("dry run: re-run with --yes to point modlist.txt at this generation")
        return 0
    rollback_generation(
        paths,
        log,
        generation.generation_id,
        before_activate=_pre_change_backup(settings, paths, log),
    )
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"activated    {payload['generation']}")
        print("the game must restart to load the restored modlist")
    return 0


def cmd_maintenance(args: argparse.Namespace) -> int:
    command = args.maintenance_command
    if command == "status":
        paths = _read_only_paths()
        state = read_state(paths)
        slot_state: dict[str, object] = {}
        try:
            if paths.maintenance_state.is_file():
                slot_state = json.loads(paths.maintenance_state.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            slot_state = {}
        payload = {
            "state": state.state if state is not None else None,
            "maintenance": state.maintenance if state is not None else None,
            "next_restart": state.next_restart if state is not None else None,
            "next_restart_local": state.next_restart_local if state is not None else None,
            "schedule_state": slot_state,
        }
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0
        print(f"runtime      {payload['state'] or 'not started'}")
        plan = payload["maintenance"]  # type: ignore[assignment]
        if plan:
            print(
                f"maintenance  {plan.get('state')}  {plan.get('reason_text')}  "
                f"due={plan.get('due_at')}  remaining={plan.get('remaining_seconds')}s"
            )
            if plan.get("note"):
                print(f"note         {plan['note']}")
        else:
            print("maintenance  idle")
        print(f"next restart {payload['next_restart_local'] or '—'}")
        if slot_state:
            print(
                f"last slot    {slot_state.get('last_slot') or '—'}  "
                f"result={slot_state.get('last_result') or '—'}"
            )
        return 0

    _settings, paths, _log = _settings_and_paths(args)
    paths.ensure()
    request = {
        "schema": 1,
        "action": "restart" if command == "request" else "cancel",
        "request_id": uuid.uuid4().hex,
        "reason": (getattr(args, "reason", "") or "").strip()[:200],
        "created_at": time.time(),
    }
    write_text_atomic(
        paths.maintenance_request,
        json.dumps(request, indent=2, sort_keys=True) + "\n",
        mode=0o600,
    )
    print(
        json.dumps(
            {
                "queued": True,
                "action": request["action"],
                "request_id": request["request_id"],
                "consumed_by": "the running conand process on its next tick",
            }
        )
    )
    return 0


def cmd_notify(args: argparse.Namespace) -> int:
    command = args.notify_command
    settings = load_settings()
    config = NotifyConfig.from_settings(settings)
    if command == "status":
        payload = {
            "enabled": config.enabled,
            "destination": config.destination(),
            "events": sorted(config.events),
            "server": config.server_name,
        }
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0
        print(f"enabled     {payload['enabled']}")
        print(f"destination {payload['destination'] or '—'}")
        print(f"events      {', '.join(payload['events']) or 'none'}")
        return 0

    if not config.enabled:
        raise ConfigError(
            "notifications are not configured",
            hint="set DISCORD_WEBHOOK_URL or DISCORD_WEBHOOK_URL_FILE first",
        )
    event = Event(
        kind="notify-test",
        category="ready",
        title="Test notification",
        message=(
            f"This is a manual test from {config.server_name}. "
            "If you can read this, the webhook works."
        ),
        severity="info",
        fields=(("Server", config.server_name), ("Version", config.version)),
        dedupe_key=None,
    )
    if not args.yes:
        print(
            json.dumps(
                {
                    "would_send": True,
                    "destination": config.destination(),
                    "title": event.title,
                    "hint": "re-run with --yes to send it",
                },
                indent=2,
            )
        )
        return 0
    service = NotificationService(config, log=_log(settings.log_level))
    service.send_blocking(event, timeout=15)
    print(json.dumps({"sent": True, "destination": config.destination()}))
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    paths.ensure()
    manager = BackupManager(settings, paths, log)
    queue = None
    if settings.remote.enabled:
        queue = RemoteQueue(paths.remote_queue, log, max_backlog=settings.remote.max_backlog)
        manager.protect_provider = queue.protected_paths
    try:
        info = manager.create(reason=args.reason)
    except ConanError as error:
        log.error("backup failed", reason=error.message)
        return error.exit_code
    if info is None:
        print(json.dumps({"state": "skipped", "reason": "no world database"}))
        return 0
    payload = info.as_dict()
    if queue is not None and settings.remote.queues(args.reason):
        queued = queue.enqueue(info)
        payload["remote_queued"] = queued is not None
        if queued is None:
            payload["remote_hint"] = "queue full or unreadable; see `conand backups remote status`"
    print(json.dumps(payload, indent=2))
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    manager = BackupManager(settings, paths, log)
    archive = args.archive.expanduser().resolve()
    info = manager.verify(archive) if archive.exists() else None
    if info is None:
        raise ConanError(f"archive not found: {archive}")
    print(
        json.dumps(
            {
                "archive": str(info.path),
                "created_at": info.created_at,
                "reason": info.reason,
                "files": info.files,
                "build": info.build,
                "mod_ids": list(info.mod_ids),
                "will_modify": bool(args.yes),
            },
            indent=2,
        )
    )
    if not args.yes:
        print("dry run: re-run with --yes to restore")
        return 0
    manager.restore(archive, allow_unverified=args.allow_unverified)
    log.info("restore applied", archive=str(archive))
    return 0


def cmd_backups(args: argparse.Namespace) -> int:
    command = getattr(args, "backups_command", None)
    if command == "remote":
        return _cmd_backups_remote(args)
    paths = _read_only_paths()
    log = _log()
    manager = BackupManager(load_settings(), paths, log)  # validation is cheap and gives retention
    if command == "list":
        entries = [manager.verify(path).as_dict() for path in manager.archives()]
        if args.json:
            print(json.dumps(entries, indent=2))
        else:
            if not entries:
                print("no archives")
            for entry in entries:
                name = Path(str(entry["path"])).name
                print(
                    f"{name}  {entry['created_at']}  "
                    f"{entry['files']} files  build={entry['build']}  {entry['size']} bytes"
                )
        return 0
    if command == "verify":
        info = manager.verify(args.archive.expanduser().resolve())
        # v1.1 printed the JSON document unconditionally; keep that contract.
        print(json.dumps(info.as_dict(), indent=2))
        return 0
    raise ConanError(f"unknown backups command {command!r}")  # pragma: no cover - argparse guards


# --------------------------------------------------------------------------
# v1.2 operator commands
# --------------------------------------------------------------------------
def _remote_components(settings: Settings, paths: Paths, log: Logger):
    store = S3Store(settings.remote, log)
    store.require()
    queue = RemoteQueue(paths.remote_queue, log, max_backlog=settings.remote.max_backlog)
    cipher = AgeCipher(settings.encryption, log) if settings.encryption.enabled else None
    return store, queue, cipher


def _remote_uploader(settings: Settings, paths: Paths, log: Logger, store: S3Store, queue: RemoteQueue, cipher):
    return RemoteUploader(settings.remote, paths, log, queue, store, cipher, poll=0.5)


def _cmd_backups_remote(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    command = args.remote_command
    if command == "status":
        queue = RemoteQueue(paths.remote_queue, log, max_backlog=settings.remote.max_backlog)
        payload = {
            "enabled": settings.remote.enabled,
            "configured": settings.remote.configured,
            "endpoint": settings.remote.endpoint_host,
            "bucket": settings.remote.bucket,
            "prefix": settings.remote.prefix,
            "region": settings.remote.region,
            "encryption": settings.encryption.enabled,
            "retention": settings.remote.retention,
            "queue_reasons": list(settings.remote.queue_reasons),
            "max_backlog": settings.remote.max_backlog,
            "queue": queue.stats(),
        }
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0
        print(f"enabled      {payload['enabled']}  configured={payload['configured']}")
        print(f"endpoint     {payload['endpoint'] or '—'}  bucket={payload['bucket'] or '—'}")
        print(f"prefix       {payload['prefix'] or '—'}  region={payload['region']}")
        print(f"encryption   {payload['encryption']}  retention={payload['retention']}")
        queue_stats = payload["queue"]
        print(
            f"queue        pending={queue_stats['pending']} running={queue_stats['running']} "
            f"failed={queue_stats['failed']} uploaded={queue_stats['uploaded']}"
        )
        if queue_stats["oldest_pending_age"] is not None:
            print(f"oldest       {queue_stats['oldest_pending_age']:.0f}s")
        if queue_stats["last_error"]:
            print(f"last error   {queue_stats['last_error']}")
        return 0

    store, queue, cipher = _remote_components(settings, paths, log)
    if command == "list":
        manifests = list_manifests(store, log)
        if args.json:
            print(json.dumps([manifest.as_dict() for manifest in manifests], indent=2))
            return 0
        if not manifests:
            print("no remote backups")
        for manifest in manifests:
            print(
                f"{manifest.backup_id}  {manifest.created_at}  {manifest.reason}  "
                f"build={manifest.build or '—'}  {manifest.stored_size} bytes"
                f"{'  encrypted' if manifest.encrypted else ''}"
            )
        return 0

    if command == "verify":
        manifest = store.read_manifest(args.backup_id)
        work = None
        if args.deep:
            work = paths.remote_work
            work.mkdir(parents=True, exist_ok=True, mode=0o700)
        result = store.verify_manifest(manifest, deep=args.deep, work=work) if manifest else {}
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"{result.get('backup_id')}: ok  size={result.get('size')}  checksum={result.get('checksum')}")
        return 0

    if command == "sync":
        uploader = _remote_uploader(settings, paths, log, store, queue, cipher)
        retried = queue.retry_failed()
        processed = uploader.drain(limit=100)
        payload = {"retried": retried, "processed": processed, "queue": queue.stats()}
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"retried      {retried}")
            print(f"processed    {processed}")
            print(f"queue        pending={payload['queue']['pending']} failed={payload['queue']['failed']}")
        return 0

    if command == "prune":
        if args.yes and args.dry_run:
            raise ConanError("--yes and --dry-run are mutually exclusive")
        in_flight = {op.backup_id for op in queue.load() if op.active}
        if settings.remote.retention is None:
            raise ConanError(
                "remote retention is not configured",
                hint="set BACKUP_REMOTE_RETENTION to the number of verified backups to keep",
            )
        result = prune_remote(store, settings.remote, log, in_flight=in_flight, apply=bool(args.yes))
        if args.json:
            print(json.dumps(result.as_dict(), indent=2))
        else:
            mode = "deleted" if args.yes else "dry run"
            print(f"{mode}: {len(result.candidates)} candidate(s) of {result.total} manifest(s)")
            for entry in result.candidates if not args.yes else result.deleted:
                print(f"  {entry.backup_id}  {entry.size} bytes")
            for entry in result.skipped:
                print(f"  skipped {entry.backup_id}: {entry.note}")
            if not args.yes:
                print("re-run with --yes to delete them")
        return 0

    if command == "restore":
        if args.yes and args.dry_run:
            raise ConanError("--yes and --dry-run are mutually exclusive")
        payload = recovery_restore(
            settings,
            paths,
            log,
            store,
            cipher,
            args.backup_id,
            apply=bool(args.yes),
            install=args.install,
            skip_mods=args.skip_mods,
        )
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            _print_recovery(payload)
            if not args.yes:
                print("dry run: re-run with --yes to restore")
        return 0

    raise ConanError(f"unknown remote command {command!r}")  # pragma: no cover - argparse guards


def _print_recovery(payload: dict) -> None:
    print(f"backup       {payload['backup_id']}")
    manifest = payload.get("manifest") or {}
    print(f"archive      {manifest.get('archive_name')}  {manifest.get('stored_size')} bytes")
    print(f"encrypted    {payload.get('encrypted')}")
    print(f"install      {'verified' if payload.get('install_ready') else 'missing (will be downloaded)'}")
    for line in payload.get("steps") or []:
        print(f"step         {line}")
    for line in payload.get("warnings") or []:
        print(f"warning      {line}")
    if payload.get("pre_restore_archive"):
        print(f"safety       {payload['pre_restore_archive']}")
    if payload.get("mods"):
        print(f"mods         {payload['mods']}")


def cmd_doctor(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    report = run_doctor(settings, paths, log, online=args.online)
    if args.json:
        print(json.dumps(report.as_dict(), indent=2))
        return report.exit_code
    failed = 0
    for check in report.checks:
        if check.status == "fail":
            failed += 1
        print(f"[{check.status:<7}] {check.title}: {check.detail}")
        if check.hint:
            print(f"          hint: {check.hint}")
    summary = report.as_dict()["summary"]
    print(
        f"{summary['pass']} pass, {summary['warn']} warn, {summary['fail']} fail, "
        f"{summary['unknown']} unknown, {summary['n/a']} n/a"
    )
    return report.exit_code


def cmd_diagnostics(args: argparse.Namespace) -> int:
    if args.diagnostics_command != "export":
        raise ConanError(f"unknown diagnostics command {args.diagnostics_command!r}")  # pragma: no cover
    settings, paths, log = _settings_and_paths(args)
    manifest = export_diagnostics(
        settings,
        paths,
        log,
        args.output,
        include_logs=args.include_logs,
    )
    if args.json:
        print(json.dumps(manifest, indent=2))
    else:
        print(f"wrote {args.output}  ({len(manifest['files'])} files)")
        print("review it before sharing: redaction removes known secret shapes, not every detail")
    return 0


def cmd_metrics(args: argparse.Namespace) -> int:
    settings = load_settings()
    paths = _read_only_paths()
    remote = None
    if settings.remote.enabled:
        queue = RemoteQueue(paths.remote_queue, _log(settings.log_level), max_backlog=settings.remote.max_backlog)
        remote = queue.stats()
    snapshot = collect(paths, remote=remote)
    if args.json:
        print(json.dumps(snapshot.as_dict(), indent=2))
    else:
        sys.stdout.write(render(snapshot).decode("utf-8"))
    return 0


def cmd_recovery(args: argparse.Namespace) -> int:
    if args.recovery_command == "drill":
        from .drill import run as run_drill

        settings, paths, log = _settings_and_paths(args)
        payload = run_drill(settings, paths, log, backup_id=args.backup_id, keep=args.keep)
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"backup       {payload['backup_id']}  {payload['created_at']}")
            print(f"encrypted    {payload['encrypted']}  bytes={payload['bytes']}  files={payload['files']}")
            for step in payload["steps"]:
                print(f"step         {step}")
            for database in payload["databases"]:
                print(f"database     {database['name']}  quick_check={database['quick_check']}")
            print(f"elapsed      {payload['elapsed_seconds']}s")
            print(f"note         {payload['note']}")
        return 0
    if args.recovery_command != "plan":
        raise ConanError(f"unknown recovery command {args.recovery_command!r}")  # pragma: no cover
    settings, paths, log = _settings_and_paths(args)
    store = S3Store(settings.remote, log)
    plan = recovery_plan(settings, paths, log, store, args.backup_id)
    if args.json:
        print(json.dumps(plan.as_dict(), indent=2))
    else:
        _print_recovery(plan.as_dict())
    return 0


def cmd_storage(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    if args.storage_command == "status":
        payload = storage_status(settings, paths, log)
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0
        for name, volume in payload["volumes"].items():
            print(f"{name:<8} free {volume['free_human']} of {volume['total_bytes'] or 0} bytes")
        backups = payload["backups"]
        print(f"backups  {backups['archives']} archive(s), {backups['human']} (retention {backups['retention']})")
        print(f"staging  {payload['staging']['entries']} entr(ies), {payload['staging']['bytes']} bytes")
        print(
            f"gens     {payload['generations']['count']} generation(s), {payload['generations']['human']}, "
            f"active={', '.join(payload['generations']['active']) or '—'}"
        )
        print(f"orphans  {payload['orphans']['count']} abandoned work director(ies)")
        return 0
    if args.storage_command == "cleanup":
        if args.yes and args.dry_run:
            raise ConanError("--yes and --dry-run are mutually exclusive")
        payload = storage_cleanup(settings, paths, log, apply=bool(args.yes))
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0
        mode = "removed" if args.yes else "would remove"
        print(f"{mode}: {len(payload['removed'] if args.yes else payload['candidates'])} artifact(s)")
        for entry in payload["removed"] if args.yes else payload["candidates"]:
            print(f"  {entry['kind']:<16} {entry['bytes']:>12}  {entry['path']}")
        if not args.yes:
            print("re-run with --yes to delete them")
        return 0
    raise ConanError(f"unknown storage command {args.storage_command!r}")  # pragma: no cover


def _brake_from_settings(settings: Settings, paths: Paths, log: Logger) -> CrashBrake:
    """One place builds the brake, so the CLI and the daemon cannot disagree."""
    return CrashBrake(
        paths.crash_state,
        log,
        window=float(settings.crash_brake_window_seconds),
        max_crashes=int(settings.crash_brake_max_crashes),
        enabled=bool(settings.crash_brake_enabled),
    )


def _supervisor_running(paths: Paths) -> bool:
    """True when a live ``conand serve`` owns this volume.

    The lifecycle lock is held for the whole life of the supervising process and
    the kernel drops it when that process dies, so this is an accurate,
    side-effect-free probe — no PID guesswork, no state-file age heuristic.
    """
    return lock_is_held(paths.locks_dir / "lifecycle.lock")


def _await_reset_ack(paths: Paths, request_id: str, timeout: float) -> tuple[bool, str | None]:
    """Poll the state file until the supervisor records this request.

    Returns ``(acknowledged, outcome)``. The state file is the acknowledgment
    channel because the supervisor already publishes to it under its own lock;
    the CLI never writes runtime state.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        state = read_state(paths)
        brake = (state.brake if state is not None else None) or {}
        if brake.get("last_reset_request") == request_id:
            return True, str(brake.get("reset_outcome") or "")
        if time.monotonic() >= deadline:
            return False, None
        time.sleep(0.25)


def cmd_crash_brake(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    brake = _brake_from_settings(settings, paths, log)
    if args.brake_command == "reset":
        return _crash_brake_reset(args, paths, brake)
    state = brake.status()
    payload = {
        "locked": state.locked,
        "enabled": brake.enabled,
        "crashes": len(state.crashes),
        "max_crashes": brake.max_crashes,
        "window_seconds": int(brake.window),
        "reason": state.reason,
        "locked_at": state.locked_at,
        "last_reset_at": state.last_reset_at,
        "last_reset_request": state.last_reset_request,
        "resets": state.resets,
        "history": state.history,
        "supervisor_running": _supervisor_running(paths),
        "recovery_command": "conand crash-brake reset",
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        mode = "disabled" if not brake.enabled else ("LOCKED" if state.locked else "armed")
        print(f"policy    {mode}  {brake.max_crashes} crashes / {int(brake.window / 60)} min")
        print(f"crashes   {payload['crashes']} in the last {int(brake.window / 60)} minutes")
        if payload["reason"]:
            print(f"reason    {payload['reason']}")
        if payload["locked_at"]:
            print(f"locked    {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(payload['locked_at']))}")
        print(f"resets    {payload['resets']}")
        if payload["last_reset_request"]:
            print(f"last      request={payload['last_reset_request']} outcome={payload['reason']!r}")
        print(f"daemon    {'running' if payload['supervisor_running'] else 'not running'}")
        if payload["locked"]:
            print("hint      run `conand crash-brake reset` (one command; no container restart needed)")
        elif not brake.enabled:
            print("hint      the brake is disabled by CRASH_BRAKE_ENABLED=false; crashes are still recorded")
    return 0


def _crash_brake_reset(args: argparse.Namespace, paths: Paths, brake: CrashBrake) -> int:
    """Clear the brake, resuming a live braked supervisor when there is one.

    Three paths, all honest about what happened:

    1. a supervisor is running -> queue one request, wait for its acknowledgment
       and report the supervisor's own outcome (it may have resumed, or refused
       because the install is unverified);
    2. no supervisor -> reset the persisted state directly, which is what the
       next start reads;
    3. ``--offline`` -> always the persisted reset, never a request.
    """
    request_id = uuid.uuid4().hex
    live = _supervisor_running(paths) and not args.offline
    if args.offline:
        state = brake.reset("operator reset (offline)")
        print(
            json.dumps(
                {
                    "reset": True,
                    "delivered": False,
                    "acknowledged": False,
                    "mode": "offline",
                    "request_id": request_id,
                    "resets": state.resets,
                    "note": "no request was sent; the next start reads the cleared state",
                },
                indent=2,
            )
        )
        return 0
    if not live:
        state = brake.reset("operator reset (no running supervisor)")
        payload = {
            "reset": True,
            "delivered": False,
            "acknowledged": False,
            "mode": "offline-no-supervisor",
            "request_id": request_id,
            "resets": state.resets,
            "note": "no supervisor is running; the persisted brake is cleared for the next start",
        }
        print(json.dumps(payload, indent=2))
        return 0
    request = {
        "schema": 1,
        "action": "crash-brake-reset",
        "request_id": request_id,
        "reason": "operator reset",
        "created_at": time.time(),
    }
    paths.ensure()
    write_text_atomic(
        paths.maintenance_request,
        json.dumps(request, indent=2, sort_keys=True) + "\n",
        mode=0o600,
    )
    acknowledged, outcome = _await_reset_ack(paths, request_id, float(args.timeout))
    payload = {
        "reset": True,
        "delivered": True,
        "acknowledged": acknowledged,
        "mode": "live",
        "request_id": request_id,
        "outcome": outcome,
    }
    if not acknowledged:
        payload["note"] = (
            "the request was queued but the supervisor did not acknowledge it in time; "
            "check `conand status` and the container log before retrying"
        )
        print(json.dumps(payload, indent=2))
        return 1
    print(json.dumps(payload, indent=2))
    return 0


def _rcon_password(settings: Settings) -> str:
    import os

    password = (
        os.environ.get("RCON_PASSWORD")
        or os.environ.get("CONANEXILES_Game_RconPlugin_RconPassword")  # noqa: SIM112 - legacy upstream name
        or settings.rcon_password
    )
    if not password:
        raise ConfigError("RCON_PASSWORD is not set", hint="player administration needs the RCON password")
    return password


def cmd_admin(args: argparse.Namespace) -> int:
    settings, _paths, log = _settings_and_paths(args)
    if not settings.rcon_enabled:
        raise ConfigError(
            "RCON_ENABLED is false",
            hint="set RCON_ENABLED=true and RCON_PASSWORD; the endpoint stays private to the container",
        )
    action = args.admin_command
    argument = getattr(args, "message", None) or getattr(args, "player_id", None)
    if action != "players" and not is_mutating(action):  # pragma: no cover - argparse guards
        raise ConanError(f"unknown admin action {action!r}")
    if action != "players" and not args.yes:
        print(
            json.dumps(
                {
                    "would_send": True,
                    "action": action,
                    "argument": argument,
                    "hint": "re-run with --yes to send it",
                },
                indent=2,
            )
        )
        return 0
    password = _rcon_password(settings)
    with RconClient("127.0.0.1", settings.rcon_port, password, timeout=15) as client:
        admin = PlayerAdmin(client, log)
        if action == "players":
            result = admin.players()
        elif action == "broadcast":
            result = admin.broadcast(str(argument))
        elif action == "kick":
            result = admin.kick(str(argument))
        elif action == "ban":
            result = admin.ban(str(argument))
        else:
            result = admin.whitelist(str(argument))
    payload = result.as_dict()
    body = str(payload["response"])
    if len(body) > 8000:
        payload["response"] = body[:8000] + "\n[truncated]"
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"action       {payload['action']}")
        print(f"command      {payload['command']}")
        if payload["unsupported"]:
            print("unsupported  the server did not recognise this command")
        print("response")
        print(payload["response"])
    return 1 if payload["unsupported"] else 0


def _print_repair(payload: dict) -> None:
    for finding in payload.get("findings") or []:
        line = f"[{finding['status']:<4}] {finding['id']:<12} {finding['detail']}"
        print(line)
        if finding.get("hint"):
            print(f"       hint: {finding['hint']}")
    for step in payload.get("planned") or []:
        print(f"step         {step['id']:<16} ({step['risk']}) {step['description']}")
    for step in payload.get("steps") or []:
        print(f"ran          {step['id']:<16} {step.get('result', '')}")
    for item in payload.get("manual") or []:
        print(f"manual       {item['id']}: {item['detail']}")
    if payload.get("safety_archive"):
        print(f"safety       {Path(str(payload['safety_archive'])).name}")
    if payload.get("error"):
        print(f"error        {payload['error']}")
    if "applied" in payload:
        print(f"applied      {payload['applied']}")


def cmd_repair(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    command = args.repair_command
    if command in {"inspect", "plan"}:
        findings = repair_inspect(settings, paths, log, deep=args.deep)
        if command == "inspect":
            payload: dict = {
                "schema": 1,
                "findings": [finding.as_dict() for finding in findings],
                "ok": not any(finding.status == "fail" for finding in findings),
            }
        else:
            plan = repair_plan(findings, settings, paths, reinit_prefix=args.reinit_prefix)
            payload = {"schema": 1, **plan.as_dict()}
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            _print_repair(payload)
        return 0 if payload.get("ok", True) else 1
    if command != "apply":
        raise ConanError(f"unknown repair command {command!r}")  # pragma: no cover - argparse guards
    daemon = Daemon(settings, paths, log, run_forever=False)
    payload = repair_apply(
        settings,
        paths,
        log,
        steam=daemon.steam,
        available_build=lambda: daemon._resolve_available_build(required=False),
        reinit_prefix=args.reinit_prefix,
        confirm=args.yes,
        deep=args.deep,
        max_attempts=args.max_attempts,
    )
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        _print_repair(payload)
        if not args.yes:
            print("dry run: re-run with --yes to apply these steps")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    paths = _read_only_paths()
    state = read_state(paths)
    if state is None:
        print("no runtime state yet (has the container started?)")
        return 1
    payload = state.as_dict()
    if not args.no_query and state.state == State.READY.value:
        try:
            info = a2s_query("127.0.0.1", int(payload.get("query_port") or 27015), timeout=2.0, attempts=1)
            payload["query"] = info.as_dict()
        except ConanError as error:
            payload["query_error"] = error.message
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0
    print(f"state      {payload['state']} ({payload.get('message') or '—'})")
    print(f"build      {payload.get('build')}  available={payload.get('available_build')}")
    print(f"players    {payload.get('players')} / {payload.get('max_players')}")
    print(f"health     {'ok' if payload.get('health_ok') else 'not ok'}  {payload.get('health_error') or ''}".rstrip())
    print(f"mods       {payload.get('generation') or 'manual'}")
    startup = payload.get("startup")
    if startup and startup.get("stage"):
        elapsed = startup.get("elapsed")
        detail = f"stage {startup.get('stage')}"
        if startup.get("stage_index") and startup.get("stage_total"):
            detail += f" ({startup['stage_index']}/{startup['stage_total']})"
        if startup.get("items_total"):
            detail += f"  items {startup.get('items_done') or 0}/{startup['items_total']}"
        if startup.get("bytes_total") and startup.get("bytes_done") is not None:
            detail += f"  {startup['bytes_done']}/{startup['bytes_total']} bytes"
        if elapsed is not None:
            detail += f"  elapsed {int(elapsed)}s"
        if startup.get("last_activity"):
            detail += f"  last={startup['last_activity']!r}"
        if startup.get("error"):
            detail += f"  error={startup['error']!r}"
        print(f"startup    {detail}")
    brake = payload.get("brake")
    if brake:
        state_text = (
            "disabled"
            if not brake.get("enabled")
            else ("paused" if brake.get("locked") else "armed")
        )
        line = (
            f"{state_text}  {brake.get('crashes', 0)}/{brake.get('max_crashes')} crashes "
            f"in {int((brake.get('window_seconds') or 0) / 60)} min"
        )
        if brake.get("locked") and brake.get("locked_at"):
            line += f"  locked_at={int(brake['locked_at'])}"
        if brake.get("reset_outcome"):
            line += f"  last_reset={brake['reset_outcome']!r}"
        print(f"brake      {line}")
        if brake.get("locked"):
            print("recover    conand crash-brake reset   (one command, no container restart)")
    game_log = payload.get("game_log")
    if game_log and game_log.get("missing_package_events"):
        detail = f"{game_log['missing_package_events']} missing-package event(s)"
        if game_log.get("namespaces"):
            detail += " in " + ", ".join(
                f"/Game/Mods/{item['namespace']}/" for item in game_log["namespaces"][:4]
            )
        if game_log.get("fatal_events"):
            detail += f"  fatal={game_log['fatal_events']}"
        print(f"game log   {detail}")
    plan = payload.get("maintenance")
    if plan:
        print(f"pending    {plan.get('state')} {plan.get('reason_text')} due={plan.get('due_at')}")
    print(f"next boot  {payload.get('next_restart_local') or '—'}")
    print(f"crashes    {payload.get('crashes')}")
    if "query" in payload:
        query = payload["query"]
        print(f"query      {query['name']} map={query['map']} players={query['players']}/{query['max_players']}")
    return 0


def cmd_healthcheck(args: argparse.Namespace) -> int:
    """Exit 0 only when the server is actually serving, or in planned maintenance.

    Process liveness alone is not health: a Wine process that never loaded the
    world is exactly the failure this check must catch.
    """
    paths = _read_only_paths()
    state = read_state(paths)
    if state is None:
        print("conand: no state file; the runtime has not started")
        return 1
    if state.state in PLANNED_MAINTENANCE:
        print(f"conand: {state.state} (planned maintenance)")
        return 0
    if state.state == State.READY.value and state.health_ok:
        age = time.time() - (state.health_checked_at or 0)
        if age <= 90:
            print(f"conand: ready ({int(age)}s since query)")
            return 0
        print(f"conand: ready but the query check is stale ({int(age)}s)")
        return 1
    print(f"conand: {state.state} — {state.message or 'not ready'}")
    return 1


def cmd_rcon(args: argparse.Namespace) -> int:
    settings, _paths, _log = _settings_and_paths(args)
    command = " ".join(args.rcon_command).strip()
    if not command:
        raise ConanError("no RCON command given")
    password = _rcon_password(settings)
    with RconClient("127.0.0.1", settings.rcon_port, password, timeout=10) as client:
        print(client.execute(command))
    return 0


# --------------------------------------------------------------------------
# v1.3 portability commands
# --------------------------------------------------------------------------
def _print_layout(payload: dict) -> None:
    print(f"source       {payload['path']} ({payload['kind']})")
    layouts = payload.get("layouts") or []
    print(f"layouts      {len(layouts)}")
    for layout in layouts:
        print(f"  saved      {layout['saved']}")
        print(f"  type       {layout['source_type']}  evidence={layout['evidence']}")
        print(f"  world      {', '.join(Path(item).name for item in layout['databases']) or '—'}")
        if layout.get("build"):
            print(f"  build      {layout['build']}")
        if layout.get("mod_ids"):
            print(f"  mods       {', '.join(map(str, layout['mod_ids']))}")
        for warning in layout.get("warnings") or []:
            print(f"  warning    {warning}")
    if payload.get("ambiguous"):
        print("result       ambiguous: pick one Saved tree before importing")
    elif "bytes" in payload:
        print(f"files        {payload['files']}  ({payload['bytes']} bytes)")
        print(f"world        {', '.join(payload.get('world') or []) or '—'}")
        print(f"config       {', '.join(payload.get('config') or []) or '—'}")


def _print_plan(payload: dict) -> None:
    print(f"source       {payload['source']} ({payload['kind']}, {payload['source_type']})")
    print(f"saved        {payload['saved']}")
    print(f"target       {payload['target']}")
    print(f"evidence     {payload['evidence']}")
    print(f"files        {payload['files']}  {payload['bytes']} bytes")
    print(f"disk         need {payload['required_bytes']}, free {payload['free_bytes']}")
    print(f"world        {', '.join(payload.get('world') or []) or '—'}")
    print(f"config       {', '.join(payload.get('config') or []) or '—'}")
    print(f"mods         {', '.join(map(str, payload.get('mod_ids') or [])) or '—'}")
    for conflict in payload.get("conflicts") or []:
        print(f"conflict     {conflict}")
    for finding in payload.get("absolute_paths") or []:
        print(f"path         {finding}")
    for warning in payload.get("warnings") or []:
        print(f"warning      {warning}")
    for step in payload.get("steps") or []:
        print(f"step         {step}")
    if payload.get("needs_install"):
        print("install      the Legacy depot is missing (use --install after the import)")


def _print_import(payload: dict) -> None:
    print(f"source       {payload['source']} ({payload['source_type']})")
    print(f"target       {payload['target']}")
    print(f"applied      {payload['applied']}  files={payload['files']}  bytes={payload['bytes']}")
    if payload.get("safety_archive"):
        print(f"safety       {Path(str(payload['safety_archive'])).name}")
    if payload.get("mods_restored"):
        print(f"mods         restored {', '.join(payload['mods_restored'])}")
    for line in payload.get("steps") or []:
        print(f"step         {line}")
    for warning in payload.get("warnings") or []:
        print(f"warning      {warning}")


def _install_depot(settings: Settings, paths: Paths, log: Logger) -> int:
    """Install the verified Legacy depot after an explicit ``--install``."""
    daemon = Daemon(settings, paths, log, run_forever=False)
    available = daemon._resolve_available_build(required=True)
    if available is None:  # pragma: no cover - required=True raises instead
        return 1
    try:
        daemon.steam.install_or_update(available)
        daemon._mark_verified(available)
    except ConanError as error:
        log.error("install failed", reason=error.message)
        return error.exit_code
    print(json.dumps({"installed": available}))
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    command = args.migrate_command
    if command == "inspect":
        payload = inspect_source(args.source)
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            _print_layout(payload)
        return 0
    if command == "plan":
        payload = plan_import(args.source, _read_only_paths())
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            _print_plan(payload)
        return 0
    if command == "import":
        settings, paths, log = _settings_and_paths(args)
        if not args.yes:
            payload = plan_import(args.source, paths)
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                _print_plan(payload)
                print("dry run: re-run with --yes to import")
            return 0
        paths.ensure()
        result = import_source(
            args.source,
            settings,
            paths,
            log,
            apply=True,
            attest_legacy=args.attest_legacy,
        )
        payload = result.as_dict()
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            _print_import(payload)
        if args.install and result.applied:
            return _install_depot(settings, paths, log)
        return 0
    raise ConanError(f"unknown migrate command {command!r}")  # pragma: no cover - argparse guards


def cmd_server(args: argparse.Namespace) -> int:
    command = args.server_command
    if command == "inspect":
        payload = inspect_bundle(args.archive)
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"bundle       {payload['archive']}")
            print(f"created      {payload['created_at']}  runtime={payload['runtime_version']}")
            print(f"build        {payload['build'] or '—'}  branch={payload['branch'] or '—'}")
            print(f"files        {payload['files']}  {payload['bytes']} bytes")
            print(f"mods         {', '.join(map(str, payload.get('mod_ids') or [])) or '—'}")
            print(f"secrets      {'included' if payload['secrets_included'] else 'omitted'}")
            print(f"mod paks     {payload['mod_paks']}")
            for key in payload.get("omitted_keys") or []:
                print(f"omitted      {key}")
        return 0
    settings, paths, log = _settings_and_paths(args)
    if command == "export":
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        output = args.output or (paths.backups / f"server-export-{stamp}.tar.gz")
        paths.ensure()
        payload = export_bundle(
            settings,
            paths,
            log,
            output,
            include_secrets=args.include_secrets,
            include_mod_paks=args.include_mod_paks,
            encrypt_recipient=args.encrypt_recipient,
        )
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"archive      {payload['archive']}")
            print(f"sha256       {payload['sha256']}")
            print(f"files        {payload['files']}  {payload['bytes']} bytes")
            print(f"encrypted    {payload['encrypted']}  secrets={payload['secrets_included']}")
            for key in payload.get("omitted_keys") or []:
                print(f"omitted      {key}")
        return 0
    if command == "import":
        if args.yes and args.dry_run:
            raise ConanError("--yes and --dry-run are mutually exclusive")
        if not args.yes:
            payload = plan_import(args.archive, paths)
            payload["kind"] = "bundle"
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                _print_plan(payload)
                print("dry run: re-run with --yes to import")
            return 0
        paths.ensure()
        result = import_source(
            args.archive,
            settings,
            paths,
            log,
            apply=True,
            attest_legacy=args.attest_legacy,
        )
        payload = result.as_dict()
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            _print_import(payload)
        if args.install and result.applied:
            return _install_depot(settings, paths, log)
        return 0
    raise ConanError(f"unknown server command {command!r}")  # pragma: no cover - argparse guards


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
