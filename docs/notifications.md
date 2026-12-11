# Optional Discord notifications

Notifications are **off by default**. Nothing is sent, and nothing is contacted,
until a Discord webhook URL is configured. There is no bot, no external process,
no extra container and no mandatory dependency.

## Setup

1. In Discord: **Server Settings → Integrations → Webhooks → New Webhook** (or a
   channel's **Edit Channel → Integrations → Webhooks**).
2. Pick the channel and copy the webhook URL.
3. Prefer a file, not an environment variable, so the URL does not appear in
   `docker inspect`:
   ```dotenv
   DISCORD_WEBHOOK_URL_FILE=/run/secrets/discord_webhook
   ```
   Mount the secret read-only, for example:
   ```yaml
   services:
     conan:
       secrets:
         - discord_webhook
   secrets:
     discord_webhook:
       file: ./discord_webhook.txt
   ```
   The file contains the URL on one line. The environment form
   (`DISCORD_WEBHOOK_URL`) is also accepted; setting both is an error.
4. Start the container and check the configuration:
   ```bash
   docker compose exec conan conand notify status
   ```

The URL must be an official Discord webhook: HTTPS, host `discord.com`,
`discordapp.com`, `canary.discord.com` or `ptb.discord.com`, path
`/api/webhooks/<id>/<token>` (an optional `/v10` segment is accepted). Anything
else is refused at configuration time. Redirects are not followed.

## Events

`DISCORD_EVENTS` is a comma list of categories. The default is all categories:

| Category | Events |
| --- | --- |
| `ready` | server answered its query port |
| `maintenance` | planned, deferred, requeued, skipped, completed, failed, cancelled |
| `countdown` | one message per announced threshold |
| `update` | game update detected, applied, failed |
| `mods` | collection/content change detected, generation activated, update failed |
| `backup` | scheduled/pre-maintenance backup created or failed |
| `restore` | restore completed or failed (manual CLI restore) |
| `crash` | crash loop detected, automation stopped |
| `stopped` | clean or unconfirmed shutdown |

```dotenv
DISCORD_EVENTS=ready,maintenance,countdown,update,mods,backup,crash,stopped
```

Set `DISCORD_EVENTS=` (empty) to keep the webhook configured but silent. Health
ticks and per-player activity are never sent.

Each message is a small embed with a title, a short description, the server name,
a local/UTC timestamp, an optional player count and a short error summary.
Colors are restrained: bronze for information, amber for warnings, iron red for
errors. `allowed_mentions` is always `{"parse": []}`, and `@everyone`/`@here` in
untrusted game or mod names are neutralised as a second line of defence.

## Behaviour under failure

* Every request has a 5 second timeout.
* `429` honours Discord's `Retry-After`, capped at 30 seconds.
* `5xx` and network errors are retried up to three attempts with backoff.
* Other `4xx` responses are permanent: the event is dropped and the error is
  logged without the URL.
* The queue is bounded (64 events). A full queue drops events and increments a
  counter; it never blocks a restart, a backup or a shutdown.
* Shutdown closes the worker within a 5 second deadline. The game is never held
  up by a webhook.
* The webhook URL is never logged, never stored in `status.json`, and never
  included in an error message. `conand status` shows only the destination host.

## Manual test

```bash
docker compose exec conan conand notify test          # dry run, prints what it would send
docker compose exec conan conand notify test --yes   # sends exactly one message
```

CI never sends a real message; the unit tests use a fake transport.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `DISCORD_WEBHOOK_URL is invalid: ...` | wrong host, scheme, path, query or credentials in the URL | recreate the webhook URL; use the official Discord one |
| `DISCORD_WEBHOOK_URL and DISCORD_WEBHOOK_URL_FILE are mutually exclusive` | both set | keep one |
| `cannot be read` | secret file missing or not mounted | check the mount and `PUID`/`PGID` readability |
| `notifications are not configured` | no URL | set one, or use `notify status` only |
| Messages stop with `HTTP 401/404` | webhook deleted or token rotated | create a new webhook and update the secret |
| Messages stop with `HTTP 429` | channel rate limit | the runtime backs off; reduce `DISCORD_EVENTS` if it persists |
| `queued` never appears in Discord | network egress blocked; check `last_error` in `conand status` | allow outbound HTTPS to discord.com |
