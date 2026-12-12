# Benchmarks, soak runs and resource limits

Nothing here is a performance claim about the game. The harness measures the
runtime's own work, reproducibly, so a change can be compared against the
previous release on the same machine. Frame rate, Wine overhead and world load
need an authorised `linux/amd64` host with the real depot and a client; those
are native gates, not benchmark phases.

## Synthetic harness

```sh
tools/bench.py --trials 3 --size-mb 64 --json-out bench.json
tools/bench.py --phase modlock --items 60 --trials 5
```

| Phase | What it does |
| --- | --- |
| `backup-create` | Creates a synthetic world (`--size-mb` repetitions of a 1 MiB blob), then snapshots it into an archive `--trials` times |
| `restore` | Restores that archive into fresh volumes `--trials` times |
| `modlock-and-compare` | Builds `--items` synthetic paks, takes a lock and compares it |

Each phase reports every sample plus `median`, `min`, `max`, `samples`, the
world size and (for mods) the pak count. The document also records the
environment: platform, machine, Python, CPU count, kernel and Docker server
version when one is reachable.

**A synthetic world compresses far better than a real one**, so archive bytes
from this harness must not be quoted as "backup size of a real server". Use it
for relative comparisons, not absolute predictions.

## Soak harness

```sh
tools/soak.py --duration-hours 24 --interval 60 --out soak.jsonl
tools/soak.py --summarise soak.jsonl --require-ready 0.99
```

It polls an existing stack (`docker compose exec -T conan conand status --json`
by default) and appends one JSON line per sample. `--sample-cmd` can add any
extra JSON, for example `docker stats` for the container. The summary reports
the state histogram, the ready fraction, player min/median/max and the number of
failed samples.

It never starts, stops or reconfigures anything: point it at a disposable stack.
A native soak of **24 h minimum, 72 h preferred** is an owner gate; the harness
is what makes that gate reproducible. If no host is available, record it as not
run rather than inferring stability from a short run.

## Image size and cold start

Those two are measured by CI on the native build, not by the synthetic harness:

* the image job records `docker image inspect --format '{{.Size}}'` for the
  candidate and for the 24.04 control,
* a cold start is `docker run` on a fresh volume; the runtime's own `status`
  timeline gives `installing → starting → ready`, and A2S readiness is the only
  definition of "ready" used here.

Both numbers belong in `docs/development/v1.3-evidence.md` with the host,
kernel and image digest beside them.

## Optional resource limits

No limits are set by default. If you need them, Compose supports them without
changing the image:

```yaml
services:
  conan:
    # Docker Standalone enforces these; `deploy.resources` alone is Swarm-only
    # and is silently ignored by `docker compose up` on a standalone engine.
    mem_limit: 12g
    mem_reservation: 8g
    cpus: 4.0
    cpuset: "0-3"
```

Rules of thumb:

* **Memory:** the Legacy server plus Wine needs several GiB. An OOM kill looks
  like a crash loop: the game disappears with exit code 137 and the crash brake
  eventually stops automation. Raise the limit before raising restart counts.
* **CPU:** Wine runs the game single-threaded for its main loop. A CPU quota
  below ~2 cores makes saves and mod loading visibly slower; core pinning is not
  a proven win and is not recommended as a default.
* **Disk:** `DISK_MIN_FREE_GB` (default 10) is what the runtime checks before an
  install or update. Give `/backups` room for retention plus one restore.
* **`cpuset`** changes which cores the game may use. Measure before claiming an
  improvement; on a shared host it can make things worse.

Never add `privileged`, `network_mode: host`, a Docker socket mount or disabled
seccomp/AppArmor profiles to "make it faster". Those trade the security model
for no measured gain.
