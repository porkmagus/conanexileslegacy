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
| `backup-create` | Creates a synthetic world (`--size-mb`), then snapshots it into an archive `--trials` times |
| `restore` | Restores that archive into fresh volumes `--trials` times |
| `modlock-and-compare` | Builds `--items` synthetic paks, takes a lock and compares it |
| `compression` | Same world at gzip levels 1/3/6/9: median time, bytes, ratio vs level 9 |
| `worker` | Schedules a 0.25 s background job and measures submit/poll latency |

`--entropy mixed` (default) inserts random pages alongside repetitive ones so
compression behaves closer to a real database; `--entropy compressible` keeps the
old, highly compressible fixture. Report both if you compare levels.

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

## Image size and layer attribution

`tools/image_inventory.py` answers "why is this image this size" with three
independent views of one image:

```sh
tools/image_inventory.py --image conanexileslegacy:ci --label candidate \
  --json-out candidate.json --markdown-out candidate.md
tools/image_inventory.py --image conanexileslegacy:ci-control --label control \
  --compare-to candidate.json --json-out control.json
```

It records `docker image inspect` size and labels, every `docker history` layer
with its unpacked size, `dpkg-query` `Installed-Size` for every package (name,
version, architecture), the venv's installed distributions, and `du` of the
directories that usually dominate (`libwine`, the venv, locale, man/doc, apt
lists). Run it on the same host for every image being compared; the numbers are
unpacked bytes, not registry transfer bytes.

CI runs it for the 26.04 candidate and the 24.04 control on every build and
uploads `image-attribution` (JSON + markdown). The 24.04 control is the same
Dockerfile with `--build-arg UBUNTU_IMAGE=ubuntu:24.04`, built on the same
runner, so a size difference is attributable to userspace and packaging rather
than to the Dockerfile.

The two Wine experiments are built and measured by the separate
`Wine variants (experimental)` workflow:

| Variant | Build argument | Measured size | Purpose |
| --- | --- | --- | --- |
| default | — | 2.682 GB | the supported build |
| slim | `--build-arg WINE32=0` | **1.903 GB** (−779 MB) | omit `wine32:i386`; Wine prefix + `wine cmd` pass, game unqualified |
| winehq | `--build-arg WINE_FLAVOR=winehq` | **2.413 GB** (−269 MB) | WineHQ stable 11; larger than slim, not selected |

Both run `tools/wine_prefix_smoke.sh` inside the image (create a win64 prefix,
run `wine cmd /c echo`). That is a Wine-level check, **not** a game test: the
native gate is still required before either variant can become the default.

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
