# Security

## Threat model

A game server is internet-facing by nature: the game port must be reachable by
players. The container is not privileged, ships no game binaries, and holds one
secret of real value (the admin password) plus, optionally, an RCON password.

In scope:

- keeping those secrets out of logs, process arguments and images,
- not running the game as root or with extra capabilities,
- not exposing administrative interfaces (RCON, VNC) to the internet,
- making updates verifiable and non-destructive,
- keeping the supply chain (base image, actions, SteamCMD) honest.

Out of scope: protecting you from a malicious player exploiting the game itself,
and protecting the host if the kernel or Docker is compromised.

## Defaults that matter

| Control | Default |
| --- | --- |
| User | game runs as `conan` (PUID/PGID), entrypoint drops all capabilities |
| Privileged mode | never required |
| VNC | not installed |
| RCON | off, and never published by the sample compose files |
| Admin password | required, 8+ chars, placeholder values rejected |
| Password logging | values for password/secret/token/key are redacted |
| RCON on the command line | never: the CLI reads it from the environment |
| Game binaries | never redistributed; downloaded from Steam at runtime |
| Healthcheck | read-only: state file + A2S query |

## Secrets

- `ADMIN_PASSWORD` and `RCON_PASSWORD` live in `.env` (mode `0600` on the host) or
  in your orchestrator's secret store.
- They are written into INI files inside the volume, because the game needs them
  there. Anyone who can read the volume can read them; treat volume access as
  admin access.
- Backups include `Saved/Config/WindowsServer/*.ini` because a restored world needs
  them, and those files contain the admin and RCON passwords. Treat archives as
  secrets: they are written mode `0600`, and off-host copies belong in encrypted
  storage.
- The runtime never prints a secret. It prints `***` and, for long values, the
  last two characters to help you confirm which value is in use.
- `.env` is in `.gitignore`. CI fails if a file matching `.env` or containing a
  literal password assignment is committed.

## RCON

RCON is a plaintext protocol over TCP. Enable it only if you need programmatic
admin access:

1. set `RCON_ENABLED=true` and a long `RCON_PASSWORD` that differs from the admin
   password,
2. do **not** publish port 25575 on the host; reach it through
   `docker compose exec`, an SSH tunnel, or a private network,
3. rotate the password if it ever appears in a log, a screenshot or a chat.

The runtime itself uses RCON only to broadcast a shutdown notice when the plugin
is enabled. It does not send shutdown commands over RCON: the Ctrl+C/SIGINT path
is the mechanism this project can verify.

## Network exposure

| Port | Should be public |
| --- | --- |
| 7777/udp game | yes |
| 7778/udp pinger | yes (the server browser probes it) |
| 27015/udp query | yes (A2S, also used by health checks) |
| 25575/tcp RCON | **no** |
| anything else | no |

The container publishes nothing by itself; the compose files publish only the
three UDP ports.

## Supply chain

- Base image: `ubuntu:26.04`, pinned by **digest** in the Dockerfile. The
  `base.name`/`base.digest` OCI labels are build arguments and
  `tools/check_base_labels.py` fails CI if they drift from the `FROM`
  reference, so a Dependabot bump cannot leave a misleading label.
- Wine: the distribution's Wine 10.x packages, installed at build time. The
  WineHQ alternative is an explicit, non-default build argument.
- The Ubuntu 26.04 base ships Canonical's `pebble` service manager as an unused
  10.6 MB Go binary (not dpkg-owned). The runtime has its own supervisor, so the
  binary and its state directory are removed at build time; the build asserts it
  is absent. This also removes a stale Go stdlib that scanners reported seven
  CVEs against.
- SteamCMD: downloaded from Valve's CDN over HTTPS at image build, then
  self-updates at runtime inside `/opt/steamcmd`. There is no upstream-published
  checksum to pin; the build fails closed on a TLS or HTTP error.
- Python dependencies: hash-locked in `src/requirements.txt`, installed with
  `--require-hashes --only-binary=:all:` into a root-owned venv that no service
  user can write to.
- GitHub Actions are pinned to **major versions** (for example
  `actions/checkout@v6`) and updated by weekly Dependabot, not to commit SHAs.
  That is a deliberate tradeoff: SHA pins are immutable but go stale silently
  unless an update bot rewrites them, and this repository has no such bot. Major
  tags receive the maintainer's patch releases, `permissions:` is `contents:
  read` everywhere except the publish job (which has `packages: write` behind
  the protected `release` environment), and no workflow uses
  `pull_request_target` or exposes secrets to pull-request code.
- The image build runs `trivy` (CRITICAL, fixed-only) in CI, reports to code
  scanning, and additionally scans the **published v1.2 image with the same
  scanner and database date** so the comparison is visible in one artifact.
  `pip-audit` audits the locked Python set. SBOM and provenance attestations are
  attached when publishing; the weekly freshness build rebuilds from the same
  digest and scans again without publishing anything.

## Hardening the deployment

```yaml
services:
  conan:
    security_opt:
      - no-new-privileges:true
    cap_drop: [ALL]
    cap_add: [CHOWN, DAC_OVERRIDE, SETUID, SETGID]
    read_only: false            # the game writes to its volumes
    mem_limit: 16g
```

`CHOWN`/`DAC_OVERRIDE`/`SETUID`/`SETGID` are needed only by the root part of the
entrypoint (ownership adoption + privilege drop). If you run the container with
`user: "1000:1000"` and pre-owned volumes, you can drop all of them.

## Reporting a vulnerability

Open a private security advisory on the repository
(`Security → Advisories → Report a vulnerability`) rather than a public issue.
Include the version tag, the compose file shape (redact secrets) and steps to
reproduce. This project has no bounty; it does have a maintainer who will answer.

## Offsite backups and encryption (v1.2)

* Credentials come from the standard AWS provider chain or from explicit
  `*_FILE` inputs. They are never written to argv, logs, status output,
  diagnostics or object keys, and `_FILE` values are read into the session
  object rather than exported to child processes.
* Use a bucket policy scoped to one prefix (`ListBucket` with an `s3:prefix`
  condition, object actions only under that prefix). A restore-only host needs
  `GetObject` and `ListBucket`, nothing else.
* Client-side encryption uses `age` with an authenticated, streaming format.
  The public recipient may live on an upload-only host; the private identity
  should live only where restores happen. Losing the identity means losing the
  backups — there is no recovery path and no vendor key escrow.
* Encryption fails closed. If `age` or the recipient is unusable, uploads fail
  and plaintext is never sent.
* The completion manifest is plaintext metadata by design (sizes, checksums,
  build, public recipient fingerprint). It contains no world data and no
  credentials.
* Remote retention is opt-in, prefix-scoped, manifest-driven, dry-run by
  default, and never deletes unknown objects or in-flight uploads.
* The metrics endpoint is read-only, has no authentication and binds to
  loopback by default. It exposes no player names, IDs, IPs, paths or secrets.
  If you expose it, isolate it on a monitoring network and put TLS and
  authentication in a trusted reverse proxy.
* Diagnostics exports are allowlists: no `.env`, raw environment, INI files,
  world database, webhook URLs, passwords, access keys or player identifiers.
  Logs are included only when explicitly requested, redacted and size-capped.
