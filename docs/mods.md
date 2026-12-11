# Workshop mods

Conan Exiles Legacy loads mods listed in
`ConanSandbox/Mods/modlist.txt`. Each line is a path to a `.pak` file; order is
load order.

This runtime treats that file as the activation switch and everything else as
staging.

## Modes

| `MOD_IDS` | Behaviour |
| --- | --- |
| not set at all | **Preserve.** The runtime never touches `modlist.txt`. Hand-managed lists, local `.pak` files and manual load order keep working. |
| set to an empty value (`MOD_IDS=`) | **Managed empty.** Writes an empty `modlist.txt` — this is how you remove all managed mods. |
| set to ids (`MOD_IDS=111,222`) | **Managed.** Downloads those Workshop items, builds a generation, and activates it in the given order. |

Presence is what counts. In `.env`, `#MOD_IDS=` is "not set"; `MOD_IDS=` is
"manage an empty list".

## What happens in managed mode

1. Ids are validated: positive decimal numbers, comma separated, whitespace
   trimmed, duplicates rejected (the first occurrence would otherwise silently
   win), declared order preserved.
2. SteamCMD downloads each item (`workshop_download_item 440900 <id> validate`)
   into a staging directory under `/conanexiles/.conand/mods/staging`.
3. Every item must produce at least one `.pak`; nested directories are searched
   recursively and sorted, so items that ship several paks or put them in
   subdirectories work deterministically.
4. A **generation** directory is materialised:
   `/conanexiles/.conand/mods/gens/<id>/<workshop-id>/<file>.pak`, with a
   `manifest.json` recording ids, paths, sizes and SHA-256 hashes.
5. Only after every item succeeded is `modlist.txt` replaced — atomically, in a
   single rename, pointing at the generation.
6. The previous generation is kept (see `MOD_KEEP_GENERATIONS`), so a bad stack
   can be reverted by pointing the modlist back at it.

A failure at any step leaves the previous `modlist.txt` and the previous
generation untouched. If there is no previous modlist (a fresh install), the
runtime refuses to start rather than run a server the operator did not ask for.

Nothing outside the generation and `modlist.txt` is ever deleted. Locally placed
paks in `ConanSandbox/Mods` are never touched.

## Detecting mod updates

Steam has no cheap public metadata call for Workshop item revisions, so `conand`
uses the only reliable signal: re-download.

- With `MOD_UPDATE_CHECK=false` (default) mods are prepared on start/update only.
  A mod update appears after the next restart or game update.
- With `MOD_UPDATE_CHECK=true` every update tick re-downloads the configured
  items with `validate` and hashes them. If the fingerprint differs from the
  active generation, the runtime stops the server, activates the new generation,
  and starts again.

Either way the switch is coordinated by the lifecycle owner: no backup or update
runs while a restart is in progress, and no new stack is launched half-prepared.

## Manual modlists

Leave `MOD_IDS` out and manage the file yourself:

```bash
docker compose exec conan bash
vi /conanexiles/ConanSandbox/Mods/modlist.txt   # Z:/path/to/mod.pak per line
exit
docker compose restart conan
```

Paths may be absolute inside the container (`Z:/conanexiles/...`), which is what
SteamCMD-installed mods look like, or point at paks you copied into
`ConanSandbox/Mods`.

If you want the runtime to handle download and ordering, use managed mode; inside
managed mode the modlist is generated and manual edits to it are overwritten on
the next activation. Combining both is not supported: pick one.

## Compatibility

SteamCMD can tell you that a file downloaded. It cannot tell you that a mod is
compatible with the Legacy branch, or with the other mods in your list. The
runtime checks what is checkable (item exists, produced a `.pak`, hashes stable,
list ordered) and reports the rest honestly: a mod that crashes the server shows
up as a crash loop with the game log, not as a compatibility verdict.

Test new mod stacks on a copy of the world:

```bash
docker compose exec conan conand backup --reason before-mods
# add ids, restart, watch the log for the first ten minutes
```

## Removing mods

Removing a mod from `modlist.txt` does not remove its data from the world
database. Conan leaves orphaned state behind and that can produce odd behaviour.
If you are removing a significant mod, take a backup first and expect to test the
world afterwards. This is a property of the game, not of the container.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `Workshop item N produced no .pak file` | private, removed, or not a mod; anonymous SteamCMD cannot fetch it | remove the id, or place the pak manually in preserve mode |
| `mod preparation failed; keeping the previous modlist` | Steam unreachable or download error | server keeps running on the old set; check network, then `conand mods` |
| Mods not loading | `MOD_IDS` unset and `modlist.txt` empty | check `conand status` shows a generation, or fix the manual list |
| Load order wrong | order comes from `MOD_IDS` order | reorder the ids; the list is regenerated on the next start |
| Server crash-loops after adding a mod | incompatible or corrupt mod | remove the id, restart; the previous generation is still on disk |
