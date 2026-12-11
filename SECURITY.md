# Security policy

## Supported versions

Only the most recent image tag receives fixes. This is a hobby-scale project
maintained by one person; that is the honest scope.

## Reporting a vulnerability

Use GitHub's private reporting flow: **Security → Advisories → Report a
vulnerability**. Do not open a public issue for anything that could be exploited
on a running server.

Please include:

- the image tag or commit,
- the shape of your compose file and which ports are published (redact
  passwords),
- reproduction steps and what you observed,
- whether the server was reachable from the internet at the time.

## What is in scope

- The container runtime (`src/cond`), entrypoint, Dockerfile and compose files.
- Secret handling: anything that leaks a password into logs, process arguments,
  image layers or backups' metadata.
- Path traversal, archive handling and restore logic.
- CI workflows and the publish path (supply chain).

## What is out of scope

- Vulnerabilities in Conan Exiles, Wine, SteamCMD or Ubuntu packages — report
  those upstream. We will still ship a base-image update when one is available.
- Players exploiting the game itself (duplication, cheats). That is Funcom's
  domain, and BattlEye is disabled by this image because it does not work under
  Wine.
- Anything that requires an already-root shell on the host.

See [docs/security.md](docs/security.md) for the full threat model and the
hardening options that ship with the image.
