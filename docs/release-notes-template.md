# Release notes template

Copy this into the GitHub release. Fill every field; delete nothing that is
unverified, mark it instead.

```markdown
## vX.Y.Z — YYYY-MM-DD

**Image**

```
ghcr.io/porkmagus/conanexileslegacy:X.Y.Z
ghcr.io/porkmagus/conanexileslegacy@sha256:<digest>
```

`latest` points at the same digest. The image's OCI `version` label reads
`X.Y.Z-rc.N`, because that is the build it was promoted from; the tag records the
release decision.

**Highlights**

- …

**Verified**

| Gate | Result |
| --- | --- |
| CI (static, unit, image, integration, compose) | green — run <link> |
| G1 fresh Legacy download | pass, build `<steam build id>` |
| G2 Legacy client connect / play / reconnect | pass / waived (reason) |
| G3 live configuration mapping | pass |
| G4 public server-browser listing | pass / waived (reason) |
| G5 Workshop stack + modded client | pass / partial (what is missing) |
| G6 update and restart | pass |
| G7 crash / crash-loop brake | pass |
| G8 save survives restart | pass |
| G9 backup / restore | pass |

**Upgrade**

```bash
docker compose pull
docker compose up -d
```

Your world, INIs, modlist and backups are untouched by an image upgrade. Nothing
in this release changes the volume layout.

**Known limitations**

- Legacy (UE4) only; Enhanced clients cannot join.
- Public server-browser listing depends on your own port forwarding.
- …

**Licence and credit**

MIT. Original image and configuration mechanism by Paul Steinlechner
(alinmear/docker-conanexiles). Unofficial community project, not affiliated with
Funcom.
```
