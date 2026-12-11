# Contributing

## Ground rules

- The Legacy branch is the product. Changes that would fall back to the
  Enhanced/public branch, or that make the image require a Steam account, are
  rejected.
- Never test against a world you care about. Use disposable volumes.
- A behaviour change needs a test that fails before it and passes after it.
- No game binaries, no credentials, no player data in the repository.

## Development setup

```bash
python3.12 -m venv .venv
.venv/bin/pip install pytest ruff pyyaml
.venv/bin/python -m pytest -q          # unit suite, no Docker needed
ruff check src tests tools
python3 tools/check_docs.py            # links, identity, README/Portainer equality
python3 tools/check_workflows.py       # no input interpolation into shell, permissions
./tools/check_compose.sh               # every stack, custom ports, RCON not published
```

Building and testing the image (Linux AMD64 or an emulated builder):

```bash
docker buildx build --platform linux/amd64 --load -t conanexileslegacy:test ./src
docker run --rm --platform linux/amd64 --entrypoint bash \
  -v "$PWD/tests:/tests:ro" conanexileslegacy:test /tests/integration/run.sh
```

Release-promotion logic (uses a throwaway local registry, publishes nothing):

```bash
./tools/release-dry-run.sh
```

## Layout

| Path | Contents |
| --- | --- |
| `src/cond/` | the runtime (Python 3.12, stdlib only) |
| `src/entrypoint.sh` | root preparation + privilege drop |
| `src/Dockerfile` | Ubuntu 24.04 + Wine 9 + SteamCMD + Xvfb |
| `tests/unit/` | pytest suite with fakes for Steam, the game and RCON |
| `tests/integration/` | container-level checks and mocks |
| `docs/` | operator and developer documentation |
| `deploy/portainer/` | paste-ready Portainer stacks (prebuilt and build-from-repo) |
| `examples/` | advanced compose variants, including `unsupported/` |
| `tools/` | deployment, documentation, workflow and release-logic checks |

## Style

- Python 3.12, standard library only in `src/cond`. If you think you need a
  dependency, say why in the PR — the image runs unattended.
- `ruff` clean, line length 120, type hints on public functions.
- Comments explain *why*, not *what*. The code already says what.
- Shell: `bash`, `set -euo pipefail`, ShellCheck clean at `--severity=warning`.
- Log lines: lowercase message, `key=value` fields, no secrets, no exclamation
  marks.

## Commits and PRs

- One subsystem per commit: `runtime:`, `config:`, `mods:`, `backup:`, `ci:`,
  `docs:`, `docker:`.
- The PR description must list the commands you ran and their real output. "Tests
  pass" without a command is not evidence.
- Branches target `main`. Do not merge without review. Do not force-push a shared
  branch.
- Releases are cut by the maintainer with `docs/release-runbook.md`; a PR never
  publishes an image or moves a tag.
- If you touch the shutdown path, the update path or the restore path, say what
  happens when the container dies halfway through — and test it.

## What needs the most help

- Native acceptance evidence (see `docs/release-checklist.md`): a fresh Legacy
  install, a real mod stack, a client connection, and a save that survives a
  restart.
- Confirming the convenience-variable → INI mapping against a live server
  (`docs/configuration.md` lists every mapping and its source).
- Whether the SIGINT shutdown path produces a clean save on every Wine version —
  the runtime reports what it observes, so a log excerpt from your host is a real
  contribution.
