# Offsite backups, encryption and remote restore

Local backups protect you from a bad mod or a bad update. They do not protect
you from a dead disk, a deleted volume or a lost host. This page is the optional
offsite layer: the same verified archive, copied to S3-compatible storage,
optionally encrypted before it leaves the machine.

Everything here is **off by default**. A vanilla deployment gains no new
variable, port, service or outbound call.

## What is guaranteed

* Only a finalized, locally verified SQLite-consistent archive is uploaded. The
  live database is never streamed anywhere.
* The completion manifest is written **last**. A backup is listed as restorable
  only when its manifest and its archive both exist and match.
* Integrity is your own SHA-256, recorded in object metadata and in the
  manifest. An S3 ETag is never treated as a checksum.
* A retry of the same bytes is idempotent; a different object under the same key
  is a hard failure and nothing is overwritten.
* The queue is a durable journal on the data volume. An interrupted upload is
  pending again after a restart, not lost.
* Remote failures never stop the game, and remote work never runs on the
  lifecycle thread or holds the backup lock during a transfer.
* Encryption fails closed. If it is enabled and `age` or the recipient is
  unusable, the upload fails and **plaintext is never sent**.

## Setup

1. Create a bucket and a prefix unique to this server, for example
   `conan-legacy/prod`. The runtime never creates buckets, users or policies.
2. Give the container credentials with the smallest policy that works:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ListOnlyThisPrefix",
      "Effect": "Allow",
      "Action": ["s3:ListBucket"],
      "Resource": "arn:aws:s3:::YOUR-BUCKET",
      "Condition": {"StringLike": {"s3:prefix": ["conan-legacy/prod/*"]}}
    },
    {
      "Sid": "ObjectsOnlyThisPrefix",
      "Effect": "Allow",
      "Action": [
        "s3:PutObject",
        "s3:GetObject",
        "s3:DeleteObject",
        "s3:AbortMultipartUpload"
      ],
      "Resource": "arn:aws:s3:::YOUR-BUCKET/conan-legacy/prod/*"
    }
  ]
}
```

A restore-only host needs `s3:ListBucket` on the prefix and `s3:GetObject` on
the objects; it never needs `PutObject` or `DeleteObject`.

3. Configure the container:

```dotenv
BACKUP_REMOTE_ENABLED=true
BACKUP_REMOTE_ENDPOINT=https://s3.us-east-1.amazonaws.com
BACKUP_REMOTE_BUCKET=YOUR-BUCKET
BACKUP_REMOTE_PREFIX=conan-legacy/prod
BACKUP_REMOTE_REGION=us-east-1
BACKUP_REMOTE_RETENTION=7          # optional; unset means never prune remotely
```

Endpoints for other providers are the provider's S3 origin (no path, no
credentials in the URL), for example `https://s3.us-west-004.backblazeb2.com`,
`https://<account>.r2.cloudflarestorage.com`, or `https://minio.example.lan:9000`.
For a trusted local/test endpoint over plain HTTP you must also set
`BACKUP_REMOTE_ALLOW_HTTP=true`; HTTPS is required otherwise. A private CA can
be supplied with `BACKUP_REMOTE_CA_BUNDLE`.

### Credentials

Use one of:

* the standard AWS chain (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
  `AWS_SESSION_TOKEN`, `AWS_PROFILE`, `AWS_SHARED_CREDENTIALS_FILE`,
  web-identity variables);
* the explicit file inputs, which are read into the session object and never
  exported to child processes or printed:

```dotenv
BACKUP_REMOTE_ACCESS_KEY_FILE=/run/secrets/s3_access_key
BACKUP_REMOTE_SECRET_KEY_FILE=/run/secrets/s3_secret_key
BACKUP_REMOTE_SESSION_TOKEN_FILE=/run/secrets/s3_session_token
```

Setting both a `_FILE` input and the ambient variable is a configuration error,
not a silent precedence rule. Credentials never appear in argv, logs,
diagnostics or object names.

### Encryption

Encryption uses [age](https://age-encryption.org), a small maintained tool with
an authenticated, streaming, interoperable format. Generate one key pair per
server (or per fleet, if you accept shared-key blast radius):

```bash
mkdir -p secrets && chmod 700 secrets
age-keygen -o secrets/age_identity
age-keygen -y secrets/age_identity > secrets/age_recipient
chmod 600 secrets/age_identity secrets/age_recipient
```

```dotenv
BACKUP_ENCRYPTION_ENABLED=true
BACKUP_ENCRYPTION_RECIPIENT_FILE=/run/secrets/age_recipient
BACKUP_ENCRYPTION_IDENTITY_FILE=/run/secrets/age_identity
```

* The **recipient** is a public key. An upload-only host needs only this.
* The **identity** is the private key. Keep it off the server when practical;
  without it an encrypted backup cannot be restored by anyone, including you.
* The object name gets `.age`; the completion manifest stays plaintext metadata
  (sizes, checksums, build, public recipient fingerprint) so listing and
  verification work without the key.
* The manifest records the plaintext SHA-256. A restore decrypts, then proves
  the plaintext hash and the archive manifest before touching a volume.
* **Key loss is unrecoverable.** Rotation means: keep every old identity; give
  new backups a new recipient; old backups still need the old identity. Existing
  backups are not re-encrypted automatically.

`age` is present in the image. On a host that only runs `conand` outside the
image, install it and point `CONAND_AGE_BIN` at it.

## How an upload runs

```
backup created (SQLite snapshot, manifest, sidecar)
        │
        ├─ reason in BACKUP_REMOTE_QUEUE_REASONS? ──► journal entry (pending)
        │                                               │
        │                             worker thread ────┘
        │                                   ├─ optional age encryption
        │                                   ├─ PUT archive (If-None-Match)
        │                                   ├─ HEAD verify size + SHA-256
        │                                   └─ PUT manifest.json (last)
        └─ local retention protects pending archives until they verify
```

Defaults: `scheduled,manual,pre-update` are queued. `pre-restore` and `shutdown`
are local by default (a safety copy and a stop-time archive); opt in with
`BACKUP_REMOTE_QUEUE_REASONS=…` if you want them offsite too.

Retries use exponential backoff with jitter (5 s → 15 min, 8 attempts). A
permanent failure stays visible in the journal until you fix the cause and run
`conand backups remote sync`. `BACKUP_REMOTE_MAX_BACKLOG` bounds the queue;
`BACKUP_REMOTE_MIN_FREE_GB` pauses uploads (visibly) instead of filling the
volume. Neither ever deletes your last good backup.

## Commands

```bash
# configuration and queue depth (no network)
docker compose exec conan conand backups remote status

# completed backups, newest first (reads each completion manifest)
docker compose exec conan conand backups remote list

# metadata checks, or a full download-and-hash
docker compose exec conan conand backups remote verify 20260101T120000Z-1a2b3c4d
docker compose exec conan conand backups remote verify 20260101T120000Z-1a2b3c4d --deep

# retry failed uploads and drain due work now
docker compose exec conan conand backups remote sync
```

`status`, `list` and `verify` are read-only. `sync` performs network writes
(retries) and is safe to run while the daemon is up: a file lock makes one
transfer owner at a time.

## Remote retention

Remote pruning is independent of local retention and **off unless you set
`BACKUP_REMOTE_RETENTION`**. It is manifest-driven: only backups with a
completion manifest under your exact prefix are candidates.

```bash
# default: report only
docker compose exec conan conand backups remote prune
# delete
docker compose exec conan conand backups remote prune --yes
```

Protected: the newest N verified backups, every in-flight upload id, unknown
objects, and any manifest whose archive does not match (reported, never
deleted). An orphan manifest (archive already gone) is cleaned up. The archive
is deleted before its manifest, so an interruption is detectable rather than
silent. Bucket lifecycle rules, versioning and object lock are independent
provider-side safeguards; this runtime never creates or changes them.

## Restore

A remote restore is the existing offline restore with a verified download in
front of it. The server must be stopped; the restore refuses while the lifecycle
lock is held, and always writes a `pre-restore` safety archive when a world
already exists.

```bash
# 1. stop the server
docker compose stop

# 2. see what would happen, without downloading the archive
docker compose run --rm conan recovery plan 20260101T120000Z-1a2b3c4d

# 3. metadata verification (or --deep to download and hash)
docker compose run --rm conan backups remote verify 20260101T120000Z-1a2b3c4d

# 4. restore (requires an already verified install)
docker compose run --rm conan backups remote restore 20260101T120000Z-1a2b3c4d --yes

# 5. start normally
docker compose start
```

What `--yes` does, in order:

1. reads and validates the completion manifest, and checks the archive object's
   size and metadata checksum,
2. checks free space for download + decryption + extraction + safety copy,
3. downloads to a bounded, private directory on `/backups` and verifies the
   stored SHA-256,
4. decrypts (if encrypted) and verifies the **plaintext** SHA-256 and size,
5. writes the local `.sha256` sidecar and runs the existing archive verifier,
6. installs the Legacy depot if it is missing **and** `--install` was passed,
7. runs the existing restore: member validation, `quick_check`, pre-restore
   safety archive, atomic file replacement,
8. rehydrates the managed Workshop mods through the generation manager (unless
   `--skip-mods`, or a collection is configured and will be resolved at start).

### Restoring onto a new, empty volume

No original host is needed:

```bash
# Start from the compose file with fresh volumes; do NOT start the server.
docker compose run --rm conan backups remote restore <backup-id> --yes --install
docker compose up -d
```

`--install` runs the normal SteamCMD Legacy install (about 4.5 GB) before the
world is installed, so the first `up` does not create a new world. Without it,
the restore stops with an actionable message and changes nothing. The container
is not serving during this flow, so nothing can launch against a half-restored
volume.

### What is restored, and what is re-downloaded

| Item | Source |
| --- | --- |
| World databases, INI configuration, `modlist.txt`, generation metadata | archive |
| Managed Workshop `.pak` files | re-downloaded from Steam |
| Legacy server depot | Steam (first install, or `--install`) |
| Wine prefix | recreated by the runtime on first launch |
| Hand-managed mods and any file outside `Saved/`, `modlist.txt` and managed generations | **not** in the archive |

Do not expect an old Steam build or a Workshop item that has since changed or
been removed to be reproducible exactly. If you depend on manual mods that Steam
cannot serve, keep a copy outside the container; the archive deliberately does
not duplicate the whole install.

### If a restore fails

The world is only mutated after the archive verifies. A failure during
extraction or installation leaves the `pre-restore` archive on `/backups`; to go
back, restore that archive locally:

```bash
docker compose run --rm conan backups list
docker compose run --rm conan restore /backups/<pre-restore archive> --yes
```

A restore is idempotent: re-running it after fixing the cause is safe.

## Test the drill

A backup you have never restored is a hope. The repository ships an automated
drill against a real S3-compatible service, with no cloud account:

```bash
tests/integration/remote/run.sh
```

It starts a pinned local `adobe/s3mock` container, uploads a real archive,
verifies it deeply, checks idempotency and collision refusal, prunes, and proves
that a clean volume refuses to restore without an install. For a manual drill,
use a disposable project name and a copy of the prefix, never the live stack.

## Error states

| Symptom | Meaning | What to do |
| --- | --- | --- |
| `denied access` | bucket policy or credentials | check the policy above and the credential source |
| `redirected the request to another region` | region mismatch | set `BACKUP_REMOTE_REGION` and the provider's endpoint |
| `does not exist` | bucket or object missing | check `BACKUP_REMOTE_BUCKET`; the runtime never creates buckets |
| `already exists with different content` | a different object owns that key | never overwrite it; verify which backup is correct |
| `does not support conditional writes` | provider limitation | the runtime falls back to head-before/after checks (logged) |
| `age binary is not available` | encryption enabled, tool missing | install `age` or point `CONAND_AGE_BIN` at it; no plaintext fallback |
| `IDENTITY_FILE is not set` | encrypted restore without a key | mount the identity that matches the recipient |
| `checksum mismatch` | object corrupt or replaced | try another backup; do not force it |
| `the backlog is full` | queue bound reached | run `remote sync` or raise `BACKUP_REMOTE_MAX_BACKLOG` |
| `below BACKUP_REMOTE_MIN_FREE_GB` | backups volume pressure | free space or move `/backups`; pending uploads are kept |

## Compatibility and migration

* Nothing changes for an existing v1.1 deployment until you set
  `BACKUP_REMOTE_ENABLED=true` (or the metrics variables). Local backup formats,
  CLI behaviour, status keys and volumes are unchanged.
* Archives written by v1.0/v1.1 have no `backup_id` in their manifest; it is
  derived deterministically when they are read. They restore exactly as before.
* Removing the feature is safe: disable it, delete the queue journal if you do
  not want pending entries, and keep `age` for any encrypted backups you still
  need to restore.
* This runtime never deletes the last local archive, never changes bucket
  policies and never touches another server's prefix.
