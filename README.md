# Conan Exiles Legacy Docker (UE4)

A Legacy-specific fork of [alinmear/docker-conanexiles](https://github.com/alinmear/docker-conanexiles), retaining its MIT license and original configuration mechanism. This is a candidate release; live game startup and connectivity must be tested.

## Quick start

Use an x86-64 Linux Docker host and Docker Compose v2. This installs Steam app 443030 on the **conan-exiles-legacy** branch with Windows binaries through Wine. Enhanced clients cannot join.

```bash
git clone https://github.com/porkmagus/docker-conanexileslegacy.git
cd docker-conanexileslegacy
cp .env.example .env
# Edit .env and set a unique ADMIN_PASSWORD before starting.
docker compose up -d --build
docker compose logs -f conan
```

For Portainer, create a Stack using **Repository**, select this repository and branch (use `refs/heads/fix/legacy-runtime` while reviewing), Compose path `docker-compose.yml`, then add the environment variables below. This builds the image locally; no registry login or Pelican is required. Portainer must support Compose builds on the selected Docker Standalone endpoint.

| Variable | Default | Purpose |
| --- | --- | --- |
| ADMIN_PASSWORD | Required | Unique administrator password |
| SERVER_NAME | Conan Exiles Legacy | Advertised server name |
| SERVER_PASSWORD | Empty | Optional join password |
| MAX_PLAYERS | 20 | Player limit |
| MOD_IDS | Empty | Comma-separated Legacy Workshop IDs in load order |

The default stack publishes UDP 7777, 7778, and 27015. Open these on the host firewall and any provider firewall. Do not publish VNC or RCON publicly. Test direct connection using the host public IP and game port from a Legacy client. Use different host ports and matching advertised ports if another server occupies them.

The game files, saved world and WindowsServer INIs live in the `legacy_data` volume mounted at `/conanexiles`; Wine state is in `legacy_wine`. Do not attach an Enhanced save or installation volume. Back up `ConanSandbox/Saved` before changing the server. Existing INI overrides use the upstream `CONANEXILES_<File>_<Section>_<Key>` convention. RCON is off by default. To enable it, supply an independent strong password, change the RCON enabled variable to 1, and expose only through a private network or SSH tunnel if needed.

The controller checks the Legacy build ID instead of public/Enhanced and verifies the installed build and Windows shipping executable before launch. Mods still use Workshop app 440900; Steam does not guarantee compatibility of individual mods with Legacy. Empty MOD_IDS preserves an existing manually managed modlist. To remove managed mods, stop the server and clear the modlist explicitly.

## Testing and limitations

Run `docker compose config` with ADMIN_PASSWORD set, `docker compose build`, then start with a fresh volume and no mods. Confirm the Steam manifest build ID, Legacy client connection, restart persistence, and mod installation using known Legacy IDs. The historical multi-instance and Podman examples are not validated for this fork; do not deploy them as-is. The original README is retained as UPSTREAM.md for reference; its old image names and commands are historical, not Legacy installation guidance.

Upstream: Paul Steinlechner / alinmear. See LICENSE.
