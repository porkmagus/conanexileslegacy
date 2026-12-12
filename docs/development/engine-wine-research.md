# Engine, Wine and Legacy-server research (Agent A, 2026-12-12)

Companion evidence: `docs/development/acceptance-server3.md` (2026-12-11 run) and
the native acceptance run of 2026-12-12 (report `cel-reports/a.md`, logs
`cel-reports/a-native/`). Every claim is labelled **VERIFIED** (source or direct
observation) or **HYPOTHESIS**. Measurement protocols at the end.

## 1. Tick rate / net-rate knobs (UE4.2x)

* **HYPOTHESIS — not proven honored by Conan Exiles Legacy:** in `Engine.ini`
  (`ConanSandbox/Saved/Config/WindowsServer/Engine.ini`) section
  `[/Script/OnlineSubsystemUtils.IpNetDriver]`, the keys `NetServerMaxTickRate`,
  `LanServerMaxTickRate`, `NetClientTicksPerSecond`, `MaxClientRate`,
  `MaxInternetClientRate` are stock UNetDriver/UIpNetDriver config and control the
  server tick/net rates in generic UE4 projects. Sources (generic UE4, not Conan):
  https://forums.unrealengine.com/t/listen-server-clients-animations-are-jittery-laggy/689493
  (exact section/keys), https://forums.unrealengine.com/t/max-server-and-client-tick-rate-in-defaultengine-ini-cant-be-more-than-30/1228138
  (default 30; `LanServerMaxTickRate` affects LAN clients only). Conan community
  guides claiming it works: https://sekin.in/how-to-change-the-tick-rate-on-a-conan-exiles-server,
  https://macmyths.com/how-to-change-the-tick-rate-on-a-conan-exiles-server,
  https://forums.funcom.com/t/looking-for-dedicated-server-optimizations/201264/2.
* **VERIFIED (absence):** no official Funcom statement on tick rate exists in
  Funcom's own docs (https://www.conanexiles.com/dedicated-servers/ documents ports
  and config files only). "Default 20 Hz" claims on hosting sites are unsourced.
* **VERIFIED (negative evidence, 2026-12-12 run, build 24269196):** the dedicated
  server boot log contains **no** `max tick rate` line. The UE4 client-log line
  `LogWorld: Bringing World … up for play (max tick rate 0) at …` (seen in
  https://forums.funcom.com/t/fatal-crash-on-startup/98890/4 and siblings) does not
  appear in `ConanSandboxServer-Win64-Shipping.exe` output. The only tick-related
  lines are startup stall warnings:
  `LogNet:Warning: UNetDriver::TickDispatch: Very long time between ticks.
  DeltaTime: 0.03, Realtime: 29.82. IpNetDriver_0` (once per boot, at world-load
  completion). `DeltaTime: 0.03` is consistent with a 30 Hz target but is not a
  rate measurement.
* **VERIFIED (caution):** this build parses but ignores
  `[/Script/Engine.GameSession] MaxPlayers` (server3 2026-12-11: A2S 0/40 with INI
  at 20; `-MaxPlayers=` is authoritative). Generic UE4 INI keys are not
  automatically honored; do not ship tick-rate knobs as "known" until measured.
* **No trustworthy tick counter** exists server-side (log, A2S, conand). Do not
  infer tick rate from A2S or from stall-warning DeltaTime.

## 2. RCON

* **VERIFIED:** RCON exists in Conan Exiles (Legacy included). TCP 25575 default;
  `Game.ini [RconPlugin] RconPort=?`, `-RconPort=?`; "Remote administrative
  access" — https://www.conanexiles.com/dedicated-servers/.
* **VERIFIED (protocol, Source RCON):** auth reply carries **id 0 / body
  `Authenticated.`** and command replies use **type 2 with the auth id** (quirk
  found on 2026-12-11, fixed in `src/cond/rcon.py`). `help` command set on Legacy:
  `shutdown`, `restart`, `listplayers`, `broadcast`, `kickplayer`, `banplayer`,
  `sql`, `SetServerSetting`, `validateallbuildings`, `whitelistplayer`,
  `unwhitelistplayer` (observed via `conand rcon help`, 2026-12-12).
* **VERIFIED (2026-12-12):** `LogRcon:Display: Rcon is ready for client connections
  on 0.0.0.0:25575!` on build 24269196; the runtime's shutdown broadcast round-trips
  over RCON. Keep RCON unpublished in acceptance topologies.

## 3. Launch flags: documented vs folklore

* **VERIFIED (Epic UE 4.27 docs):** `USEALLAVAILABLECORES` —
  https://docs.unrealengine.com/4.27/en-US/ProductionPipelines/CommandLineArguments.
* **VERIFIED (Conan community docs; `-MaxPlayers=` independently verified):**
  `-MaxPlayers=`, `-Port=`, `-QueryPort=`, `-log`, `-multihome=`, `-nosteamclient`,
  `-ModList=`, `-servermoduleshash=skip`
  (https://xgamingserver.com/docs/conan-exiles/startup-parameters).
* **VERIFIED (absence):** `-nomansmanc` has zero footprint in any doc or forum —
  undocumented folklore/garbled token. Do not use.
* **HYPOTHESIS:** UE4 `-gc.*`/allocator switches have no Conan-specific
  documentation or measured effect on this Shipping build.
* **Proton-only, NOT applicable to stock Wine:** esync/fsync come from Valve's
  out-of-tree Wine patchset and are enabled via env `WINEESYNC`/`WINEFSYNC` (Proton
  wrappers `PROTON_NO_ESYNC`/`PROTON_NO_FSYNC`); never upstreamed
  (https://github.com/ValveSoftware/Proton/issues/3761,
  https://wiki.archlinux.org/title/Wine,
  https://github.com/ValveSoftware/wine/blob/proton_6.3/README.esync). `-esync` /
  `-fsync` command-line flags are no-ops everywhere (they are env switches).

## 4. Wine 10 (Ubuntu 26.04 distro) vs WineHQ stable 11

* **VERIFIED:** upstream Wine never shipped esync/fsync; upstream's answer is
  **NTSync** (in-process sync via the Linux `ntsync` driver, kernel 6.14+):
  initial support Wine 10.15 (https://phoronix.com/news/Wine-10.15-With-NTSYNC),
  "Fast synchronization support using NTSync" in 10.16
  (https://gitlab.winehq.org/wine/wine/-/releases/wine-10.16), and Wine 11.0
  (13 Jan 2026) ships "NTSYNC support … the new WoW64 mode is stable"
  (https://www.phoronix.com/news/Wine-11.0-Released,
  https://phoronix.com/news/Wine-11.0-Tomorrow). Wine 10.0 stable (Jan 2025)
  highlights are Wayland/HiDPI/ARM64EC/FFmpeg — no ntsync
  (https://www.phoronix.com/news/Wine-10.0-Released).
* **VERIFIED (2026-12-12 run):** image ships `wine-10.0 (Ubuntu 10.0~repack-12ubuntu1)`,
  `WINEARCH=win64`. esync/fsync: N/A. ntsync: not usable (wine 10.0 lacks the code
  path **and** `/dev/ntsync` absent on kernel 7.0.0-48 — module not loaded). New
  WoW64 mode: not applicable (win64-only prefix).
* **Wine variants (WINE32=0 slim, WineHQ 11) are UNQUALIFIED** — not built this
  pass. Qualification protocol below.

## 5. SteamCMD app 443030 / beta `conan-exiles-legacy`

* **VERIFIED (2026-12-12):** `appmanifest_443030.acf` carries
  `"BetaKey" "conan-exiles-legacy"` and `"buildid" "24269196"` (unchanged since the
  2026-12-11 run). Installed tree ≈ 4.4 GB; `ConanSandboxServer-Win64-Shipping.exe`
  96,280,936 bytes. SteamCMD install+verify on server2 (4 vCPU, SATA SSD): **86 s**
  (`steam update starting` → `steam update verified`), 134 s including branch
  resolution.
* **VERIFIED (web):** the branch is the UE4/LEGACY server line; live Conan moved to
  Enhanced (UE5) on 2026-05-05
  (https://xgamingserver.com/docs/conan-exiles/startup-parameters,
  https://gameserverhosting.co.uk/conan-exiles/conan-exiles-dedicated-server-setup);
  SteamDB depot page confirms the branch label
  (https://steamdb.info/app/443030/depots/). Client (app 440900) must be on the same
  beta branch and matching build.

## 6. Measurement protocols

### 6.1 Tick-rate A/B (needs owner decision; changes config)

1. Disposable instance only (never a live server). Baseline boot with vanilla
   config; capture full log + one client session's `stat unit`/net graph.
2. Change **one** key: `[/Script/OnlineSubsystemUtils.IpNetDriver]
   NetServerMaxTickRate=60` in `Engine.ini`; restart; repeat capture.
3. Compare client-observed server tick/update rate and net-graph Hz; also grep the
   server log before/after for any new tick line.
4. If no client counter is available, the test is inconclusive by design — report
   "not measurable", never infer from stall warnings or A2S.

### 6.2 Wine variant qualification (default image = baseline)

For each variant build (`WINE32=0` slim, WineHQ stable 11):

1. Same host (server2), same acceptance compose shape, fresh volumes.
2. Battery identical to the 2026-12-12 run: cold install+verify time, INI gen, world
   load, A2S probe (script), `conand status/doctor/rcon help/backup`, two clean
   `compose stop` timings (expect `clean_save=True`), one warm `compose up` timing,
   `tests/integration/run.sh` (expect 32/0).
3. Verify the sync backend actually engaged (ntsync: `lsof /dev/ntsync` while the
   game runs — https://github.com/Kron4ek/Wine-Builds/releases/tag/10.20); record
   kernel + `/dev/ntsync` state with the result.
4. Diff phase deltas against the default-image baseline (64 s warm start, 86 s
   depot verify, 9–11 s clean shutdown on server2, 2026-12-12). Label every number
   with host/conditions.

### 6.3 Host interference on server2

`arcane-edge-agent` auto-heal restarts unhealthy containers (observed on my own
container). Cold starts >healthcheck grace get one external restart. Never pause
the agent on live hosts; either carve the acceptance containers out of auto-heal
or accept the outer restart and treat it as an extra verified warm boot.
