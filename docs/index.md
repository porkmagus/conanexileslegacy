# Documentation map

Start from the question you have, not from the file tree.

## I want to…

| Task | Read |
| --- | --- |
| Install it for the first time | [README start here](../README.md#start-here) |
| Understand every setting | [configuration.md](configuration.md) |
| Add or change Workshop mods | [mods.md](mods.md) |
| Use a Workshop collection instead of an id list | [mods.md](mods.md#collections) |
| Schedule restarts and protect online players | [automation.md](automation.md) |
| Get Discord notifications | [notifications.md](notifications.md) |
| Back up a world, or restore one | [backups-and-restore.md](backups-and-restore.md) |
| Copy backups offsite, encrypted | [remote-backup.md](remote-backup.md) |
| Recover a dead host from remote storage | [remote-backup.md](remote-backup.md#restore) |
| Watch metrics or add Prometheus alerts | [monitoring.md](monitoring.md) |
| Run `doctor`, `diagnostics` or storage cleanup | [operations-cli.md](operations-cli.md) |
| Move an existing server onto this image | [migration.md](migration.md) |
| Import a world from another installation | [portable-bundles.md](portable-bundles.md) |
| Pin exact mod bytes, or roll back a modpack | [mod-locks.md](mod-locks.md) |
| Start from a profile, or preview config changes | [profiles.md](profiles.md) |
| Measure backups, restores or a soak run | [benchmarks.md](benchmarks.md) |
| Check what is supported and what is not | [compatibility.md](compatibility.md) |
| Understand the performance work | [performance.md](performance.md) · [evidence](development/performance-evidence.md) |
| Fix something that is broken | [troubleshooting.md](troubleshooting.md) |
| Harden a public deployment | [security.md](security.md) |
| Understand how the container works | [architecture.md](architecture.md) |
| Cut a release | [release-runbook.md](release-runbook.md) · [release-checklist.md](release-checklist.md) |
| See what was tested and what was not | [development/acceptance-server3.md](development/acceptance-server3.md) · [development/v1.3-hardening.md](development/v1.3-hardening.md) |
| Run the native acceptance stack | [development/acceptance/README.md](development/acceptance/README.md) |
| Contribute | [../CONTRIBUTING.md](../CONTRIBUTING.md) |

## The four things worth knowing before anything else

1. **This is the Legacy (UE4) server.** Enhanced clients cannot join. The
   container refuses to install the public branch rather than quietly giving you
   the wrong game.
2. **`ADMIN_PASSWORD` is the only required setting.** Everything else has a
   working default.
3. **`healthy` means the world loaded**, not that a process exists — the health
   check asks the game's own query port.
4. **`docker compose down -v` deletes your world.** Use `down` without `-v`, and
   keep the archives from `/backups` somewhere else.

## Reference

| File | Contents |
| --- | --- |
| [configuration.md](configuration.md) | Variables, ranges, INI mapping, precedence |
| [mods.md](mods.md) | Collections, generations, change plans, diagnostics |
| [automation.md](automation.md) | Schedules, player policies, DST, manual requests |
| [notifications.md](notifications.md) | Optional Discord webhook, categories, failure behaviour |
| [architecture.md](architecture.md) | State machine, locks, failure design, module map |
| [security.md](security.md) | Threat model, secrets, RCON, hardening, supply chain |
| [remote-backup.md](remote-backup.md) | Offsite storage, credentials, encryption, retention, restore |
| [monitoring.md](monitoring.md) | Metric semantics, endpoint, Prometheus/Grafana, warnings |
| [operations-cli.md](operations-cli.md) | Doctor, diagnostics export, storage, crash brake, exit codes |
| [portable-bundles.md](portable-bundles.md) | Importing other installations, server bundles, safety and rollback |
| [mod-locks.md](mod-locks.md) | Lockfile format, pinned mode, rollback, retention |
| [profiles.md](profiles.md) | Profiles, `config validate`, `config diff`, the wizard |
| [benchmarks.md](benchmarks.md) | Synthetic benchmarks, soak harness, resource limits |
| [performance.md](performance.md) | Background worker, compression tradeoffs, resource profiles |
| [compatibility.md](compatibility.md) | Supported vs unverified platforms, clients and sources |
| [development/progress.md](development/progress.md) | Build history and decisions |
| [development/launch-readiness.md](development/launch-readiness.md) | Independent-launch audit: changes, gap analysis, evidence |
| [development/acceptance-server3.md](development/acceptance-server3.md) | Native acceptance transcript (historical) |
| [development/v1.3-hardening.md](development/v1.3-hardening.md) | Image attribution, Wine variants, scans and the H gates |
| [development/acceptance/](development/acceptance/README.md) | Disposable acceptance stack for the native gates |
