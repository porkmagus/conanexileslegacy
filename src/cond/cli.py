"""Command line interface.

``conand serve`` is what the container runs. The other commands exist for
operators (``docker compose exec conan conand …``) and for CI, and are also the
scriptable equivalents of the documented runbooks.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import __version__
from .a2s import query as a2s_query
from .backup import BackupManager
from .daemon import Daemon, State, read_state
from .envcfg import Settings, apply_timezone, load_settings
from .errors import ConanError, ConfigError
from .log import Logger
from .paths import Paths
from .rcon import RconClient

PLANNED_MAINTENANCE = {State.UPDATING.value, State.STOPPING.value}


def _log(settings_level: str = "info") -> Logger:
    return Logger(settings_level)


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


def _settings_and_paths(args: argparse.Namespace) -> tuple[Settings, Paths, Logger]:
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
    log = _log(getattr(args, "log_level", None) or settings.log_level)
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
    sub.add_parser("mods", help="download and activate MOD_IDS, then exit")

    backup = sub.add_parser("backup", help="write a world archive now")
    backup.add_argument("--reason", default="manual", help="label stored in the archive name")

    restore = sub.add_parser("restore", help="restore a world archive (server must be stopped)")
    restore.add_argument("archive", type=Path)
    restore.add_argument("--yes", action="store_true", help="actually modify the volumes")
    restore.add_argument("--allow-unverified", action="store_true", help="accept an archive without a valid checksum")

    backups = sub.add_parser("backups", help="list or verify archives")
    backups.add_argument("action", choices=("list", "verify"))
    backups.add_argument("archive", nargs="?", type=Path)
    backups.add_argument("--json", action="store_true")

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
        "backup": cmd_backup,
        "restore": cmd_restore,
        "backups": cmd_backups,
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
    settings, paths, log = _settings_and_paths(args)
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
        print(json.dumps({"mode": "managed", "generation": generation.generation_id, "paks": len(generation.files)}))
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    settings, paths, log = _settings_and_paths(args)
    paths.ensure()
    manager = BackupManager(settings, paths, log)
    try:
        info = manager.create(reason=args.reason)
    except ConanError as error:
        log.error("backup failed", reason=error.message)
        return error.exit_code
    if info is None:
        print(json.dumps({"state": "skipped", "reason": "no world database"}))
    else:
        print(json.dumps(info.as_dict(), indent=2))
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
    paths = _read_only_paths()
    log = _log()
    manager = BackupManager(load_settings(), paths, log)  # validation is cheap and gives retention
    if args.action == "list":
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
    if args.archive is None:
        raise ConanError("backups verify needs an archive path")
    info = manager.verify(args.archive.expanduser().resolve())
    print(json.dumps(info.as_dict(), indent=2))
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
