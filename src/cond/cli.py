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
from .backup import BackupManager
from .crashbrake import CrashBrake
from .daemon import Daemon, State, read_state
from .diagnostics import export as export_diagnostics
from .doctor import run as run_doctor
from .encryption import AgeCipher
from .envcfg import Settings, apply_timezone, load_settings
from .errors import ConanError, ConfigError
from .events import Event, NotificationService, NotifyConfig
from .ini import write_text_atomic
from .log import Logger
from .metrics import collect, render
from .paths import Paths
from .rcon import RconClient
from .recovery import plan as recovery_plan
from .recovery import restore as recovery_restore
from .remote import S3Store
from .remotequeue import RemoteQueue, RemoteUploader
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

    sub.add_parser("config", help="apply the environment to the INI files and exit")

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

    status = sub.add_parser("status", help="show the runtime state")
    status.add_argument("--json", action="store_true")
    status.add_argument("--no-query", action="store_true", help="do not send a live A2S query")

    sub.add_parser("healthcheck", help="Docker HEALTHCHECK entry point")

    rcon = sub.add_parser("rcon", help="send one command to the local RCON endpoint")
    rcon.add_argument("rcon_command", nargs=argparse.REMAINDER, metavar="command")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "serve": cmd_serve,
        "install": cmd_install,
        "update": cmd_update,
        "config": cmd_config,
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
            },
            indent=2,
        )
    )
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
        if args.json:
            print(json.dumps(info.as_dict(), indent=2))
        else:
            print(f"{info.path.name}: ok  {info.files} files  sha256={info.sha256}")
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


def cmd_crash_brake(args: argparse.Namespace) -> int:
    from . import daemon as daemon_module

    _settings, paths, log = _settings_and_paths(args)
    brake = CrashBrake(
        paths.crash_state,
        log,
        window=daemon_module.CRASH_WINDOW,
        max_crashes=daemon_module.MAX_CRASHES,
    )
    if args.brake_command == "reset":
        brake.reset("operator reset")
        print(json.dumps({"reset": True}))
        return 0
    state = brake.status()
    payload = {
        "locked": state.locked,
        "crashes": len(state.crashes),
        "window_seconds": daemon_module.CRASH_WINDOW,
        "reason": state.reason,
        "locked_at": state.locked_at,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"locked    {payload['locked']}")
        print(f"crashes   {payload['crashes']} in the last {int(payload['window_seconds'] / 60)} minutes")
        if payload["reason"]:
            print(f"reason    {payload['reason']}")
        if payload["locked"]:
            print("hint      run `conand crash-brake reset` after fixing the cause")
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
    import os

    settings, _paths, _log = _settings_and_paths(args)
    command = " ".join(args.rcon_command).strip()
    if not command:
        raise ConanError("no RCON command given")
    password = (
        os.environ.get("RCON_PASSWORD")
        or os.environ.get("CONANEXILES_Game_RconPlugin_RconPassword")  # noqa: SIM112 - legacy upstream name
        or settings.rcon_password
    )
    if not password:
        raise ConanError("RCON_PASSWORD is not set")
    with RconClient("127.0.0.1", settings.rcon_port, password, timeout=10) as client:
        print(client.execute(command))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
