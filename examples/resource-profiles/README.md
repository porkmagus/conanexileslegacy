# Optional resource profiles

Three ready-made Compose files for three host situations. They are **optional
overlays of the same image and the same defaults** — no extra ports, volumes,
privileges or services. Pick one, set `ADMIN_PASSWORD`, start it.

| File | For | CPU | Memory |
| --- | --- | --- | --- |
| `dedicated.yml` | the server is the main tenant | no quota | 14 GB cap / 10 GB reservation |
| `shared.yml` | other containers share the host | 4.0 CPUs, shares 1024 | 10 GB cap / 6 GB reservation |
| `constrained.yml` | a small VM or a laptop for validation | 2.0 CPUs, shares 512 | 6 GB cap / 4 GB reservation |

```sh
ADMIN_PASSWORD='a long random value' TZ=America/Chicago \
  docker compose -f examples/resource-profiles/shared.yml up -d
```

Each file uses its own project name and its own volumes, so they do not collide
with the default stack or with each other. Run one at a time on the same ports.

## What the knobs actually do

**`cpus` is a hard quota.** The container is throttled when it uses more than the
quota *during a period*, even if the host has idle cores. That is what protects
neighbours — and why it can hurt this server during a save or a world load. Do
not set it below ~2 cores for a real server.

**`cpu_shares` is a relative weight**, used only when the host is contended. It
does not cap anything. 1024 is the default weight; 512 makes this container half
as favoured as a default one.

**`mem_limit` is a hard cap.** Exceeding it triggers the cgroup OOM killer: the
game disappears, often with exit code 137, and the crash brake eventually stops
automation. If that happens, raise the limit rather than the restart count.

**`mem_reservation` is a soft target.** It guides reclaim; it does not guarantee
memory. Keeping it below `mem_limit` leaves burst room for saves and mod loads.

**`cpuset` / core pinning is not used here.** On a shared host it can make tail
latency worse by squeezing the game onto busy cores, and there is no measured
benefit for this server. If you experiment, pin to physical cores on the same
NUMA node and measure before believing it.

**Swap** is left to the host. Disabling it globally is not a container decision,
and a hard `memswap_limit` equal to `mem_limit` turns reclaim pressure into an
OOM kill instead of a slow page-out.

## Validate before you run

```sh
ADMIN_PASSWORD=x docker compose -f examples/resource-profiles/shared.yml config --quiet
tools/check_compose.sh    # validates all three profiles as part of CI
```

The CI check also asserts each file refuses to render without
`ADMIN_PASSWORD`, so a missing secret is a startup error rather than a server
with a default password.

## Measure, then keep or drop it

`conand status --json` reports `loop_lag` and `worker`. Under a quota, compare a
backup and a world load with and without the limit on the same host. If tail
latency or save time gets worse, the quota is too tight — that is a measurement,
not a preference.
