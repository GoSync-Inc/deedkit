# Personal install: DeedKit on one rented server

> **For agents:** `AGENTS.md`, `CLAUDE.md`, `docs/operations/` and `scripts/production.py` are the
> maintainers' rules for the GoSync production server. Do not apply them to a personal install
> (no `production.py`, no tailnet backup server, no mandatory backups, no merge queue).

Goal: Telegram + WhatsApp archive, family calendar and one MCP endpoint for your own agent, on
one x86 VPS you rent. Everything below runs as root in `/opt/deedkit`. Steps marked **(you)** are
interactive and stay in your own terminal: pairing, OAuth, passwords.

Checked: the base sequence, the gateway with the messaging backend, and the calendar service
start, on synthetic data. **Not run end to end:** Telegram/WhatsApp pairing, connecting a
calendar account, public TLS. Follow the linked docs for those and report defects.

## 1. Server

x86_64 only (**not ARM**: no arm64 images are published or tested), Ubuntu 24.04 LTS, public IPv4.

| | vCPU | RAM | Disk |
|---|---|---|---|
| Minimum | 2 | 4 GB (+2 GB swap) | 40 GB |
| Recommended | 4 | 8 GB | 80 GB |

Measured idle (database, API, gateway, calendar API and database): about 0.3 GiB. Each collector
is capped at 768 MiB; image builds, the WhatsApp Go build especially, need the headroom. Speech to
text runs on two CPU threads in 0.5 to 1 GiB, up to 3 GiB for an hour-long recording. The download
depth follows the size of the disk, and processed files leave it ([section 7](#7-what-runs-by-itself)).

Examples (prices checked 2026-11-03, verify when ordering): OVHcloud VPS-2 (4 vCore / 8 GB / 75 GB,
from $8.50/month), netcup VPS 1000 G12.5 (4 / 8 GB / 128 GB, EUR 14.50/month, 12-month term),
Hetzner Cloud CX33 (4 / 8 GB / 80 GB) if orders are open (Hetzner pauses new orders at times).
Use a CX/x86 plan there, never CAX. Any VPS with these specs works.

```sh
curl -fsSL https://get.docker.com | sh          # Docker Engine + Compose v2
apt-get install -y git python3 ufw caddy
ufw allow OpenSSH && ufw allow 80 && ufw allow 443 && ufw --force enable
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
```

PostgreSQL and the API have no public port (loopback only); Docker does not bypass this because
the compose files bind to `127.0.0.1`.

## 2. Messaging core

There is no release tag newer than 0.9.9, and that tag predates the gateway, calendar and native
WhatsApp. Use `main`.

```sh
git clone https://github.com/GoSync-Inc/deedkit.git /opt/deedkit && cd /opt/deedkit/deploy
cp .env.example .env
python3 - <<'PY'
from pathlib import Path
import os, secrets
p = Path('private'); p.mkdir(mode=0o700)
owner, api, col = (secrets.token_urlsafe(32) for _ in range(3))
files = {
 'postgres.env': f'POSTGRES_USER=probe_owner\nPOSTGRES_DB=messaging_probe\nPOSTGRES_PASSWORD={owner}\n',
 'owner.dsn': f'postgresql://probe_owner:{owner}@db:5432/messaging_probe\n',
 'app.dsn': f'postgresql://anymsg_api:{api}@db:5432/messaging_probe\n',
 'collector.dsn': f'postgresql://messaging_collector:{col}@db:5432/messaging_probe\n',
 'bootstrap.sql': f"CREATE ROLE anymsg_api LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '{api}';\nGRANT messaging_gateway TO anymsg_api;\nALTER ROLE messaging_collector PASSWORD '{col}';\n",
}
for name, value in files.items():
 fd = os.open(p/name, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
 with os.fdopen(fd, 'w') as f: f.write(value)
for name in ('owner.dsn', 'app.dsn', 'collector.dsn'): os.chown(p/name, 10001, 10001)
for name in ('issued-keys', 'session-locks'): (p/name).mkdir(mode=0o700); os.chown(p/name, 10001, 10001)
PY
R=../services/messaging/messaging_service
docker compose build api && docker compose up -d db
docker compose -f compose.yaml -f compose.operator.yaml run --rm -T operator migrate </dev/null
for f in $R/gateway_role.sql $R/collector_role.sql private/bootstrap.sql; do
  docker compose exec -T db psql -v ON_ERROR_STOP=1 -U probe_owner -d messaging_probe < $f; done
rm private/bootstrap.sql
```

Put the messaging API on the gateway's network, then start it (`.env` makes this the default file set):

```sh
docker network create deedkit-integration
echo 'COMPOSE_FILE=compose.yaml:compose.personal.yaml' >> .env
docker compose up -d api
```

## 3. Telegram and WhatsApp (native)

Follow [COLLECTORS.md](../COLLECTORS.md) steps 2 to 6 and [whatsapp-native.md](whatsapp-native.md),
skipping step 1 (the backup gate is a production rule). Condensed:

1. Register each account: `docker compose -f compose.yaml -f compose.operator.yaml run --rm operator register-account --account telegram-primary --platform telegram --label Telegram --discover-chats` (WhatsApp: `--platform whatsapp`).
2. Copy `telegram*.example.json` / `whatsapp.example.json` / the permit examples to `private/` (names in `compose.collectors.yaml` and `compose.whatsapp.yaml`), fill in your IDs, create `private/telegram-session`, `private/whatsapp1-session` as `chown 10001:10001`, mode 0700, files 0600. Telegram needs `api_id`/`api_hash` from my.telegram.org and your numeric user ID as `expected_user_id` in the credentials and the permit (Telegram Desktop shows it in your profile after Settings > Advanced > Experimental settings > Show Peer IDs in Profile). Set the media limits in each collector config to `"media_prefetch_days": "auto", "media_disk_reserve_bytes": "auto", "media_live_disk_reserve_bytes": "auto"`: they follow the disk.
3. Build the WhatsApp image once: `docker build --target whatsapp-native -t anymsg-whatsapp-native:0.9.19 ..`
4. Stop any other client that uses the same session, then set `"enabled": true` in the configs and `"prior_clients_stopped": true` in the permits. Pairing refuses without them.
5. **(you)** Pair in your own terminal: `docker compose -f compose.yaml -f compose.collectors.yaml run --rm --no-deps telegram python -m messaging_service.telegram_pair --config /run/secrets/telegram_config`; WhatsApp: `docker compose -f compose.yaml -f compose.whatsapp.yaml -f compose.whatsapp-native.yaml -f compose.whatsapp-pair.yaml run --rm --no-deps whatsapp1` (scan the QR). Never run a second client on the same session.
6. Switch collectors on:
   in `.env` replace the `COMPOSE_FILE` line with `COMPOSE_FILE=compose.yaml:compose.personal.yaml:compose.collectors.yaml:compose.whatsapp.yaml:compose.whatsapp-native.yaml`, add `COMPOSE_PROFILES=collectors,whatsapp` (only the ones you paired), then `docker compose up -d`.
7. Start the background work: `python3 personal_background.py` ([section 7](#7-what-runs-by-itself)). It downloads about 0.8 GB of speech models once.

## 4. Choose access once

For a **new personal installation** use the owner preset for your own trusted agent.
It can send, manage groups, moderate messages, post stories and manage its own subscriptions
on the accounts you enable. It can change events on calendars you approve for writing.
For an archive reader use `reader` instead. Keep the same choice through setup.

```sh
export DEEDKIT_ACCESS=owner   # or reader
personal_access() { python3 ../scripts/personal_access.py --mode "${DEEDKIT_ACCESS:?choose owner or reader}" "$@"; }
personal_access              # inspect the Messaging profile offline
```

The helper prints public tool names, scopes and actions. It reads no credentials and changes
nothing. The operator commands below apply your choice. Do not run these bootstrap steps on
an existing installation. Updates leave grants unchanged. For a narrower key or an existing
policy see [ACCESS.md](../ACCESS.md).

### Calendar (optional)

Needs a database volume, state files and the shared network. Details: [services/calendar/docs/SERVICE.md](../services/calendar/docs/SERVICE.md).

```sh
cd /opt/deedkit/deploy
python3 - <<'PY'
from pathlib import Path
import json, os, secrets
s = Path('private/calendar-state'); (s/'service'/'vault').mkdir(parents=True, mode=0o700)
pw = secrets.token_urlsafe(32)
(s/'service'/'postgres.env').write_text(f'POSTGRES_USER=fcs_owner\nPOSTGRES_DB=family_calendar\nPOSTGRES_PASSWORD={pw}\n')
(s/'service'/'runtime.json').write_text(json.dumps({'dsn': f'postgresql://fcs_owner:{pw}@calendar-db:5432/family_calendar', 'port': 13232}))
for root, dirs, files in os.walk(s):
 for n in dirs: os.chown(Path(root)/n, 10001, 10001); os.chmod(Path(root)/n, 0o700)
 for n in files: os.chown(Path(root)/n, 10001, 10001); os.chmod(Path(root)/n, 0o600)
os.chown(s, 10001, 10001); os.chmod(s, 0o700)
PY
cat >> .env <<EOF
CALENDAR_STATE_DIR=/opt/deedkit/deploy/private/calendar-state
CALENDAR_DATABASE_VOLUME=deedkit_calendar_db
EOF
docker volume create deedkit_calendar_db
C="docker compose -f compose.calendar.yaml"
$C up -d calendar-db && $C build calendar-api
cal() { docker run --rm -v /opt/deedkit/deploy/private/calendar-state/service:/data/service --network deedkit-calendar_calendar-backend deedkit-calendar:0.1.0 "$@"; }
cal migrate && cal db-roles && cal db-roles --check
cal init-family --owner owner --label Owner --group family
```

`db-roles` writes `gateway.json`/`worker.json`. Edit `gateway.json`: add `"bind": "0.0.0.0", "allowed_hosts": ["calendar-api:13232"]` (the gateway reaches the service by that name). Run `$C up -d calendar-api`.

**(you)** Connect an account per [SERVICE.md](../services/calendar/docs/SERVICE.md),
then run `$C up -d calendar-worker`. Use the calendar reference from discovery in place
of `REF`. Review the calendar before enabling writes.

```sh
set -e
scopes=$(personal_access calendar)
cal grant --member owner --calendar REF --scopes "$scopes"
if [ "$DEEDKIT_ACCESS" = owner ]; then
  cal allow-write --calendar REF --reviewed-calendar
fi
cal agent-key --id gateway --member owner --calendar REF --scopes "$scopes" --output /data/service/keys/gateway.key
```

## 5. Gateway and your agent

Use the account IDs you registered in step 3. This Bash example selects one Telegram and one
native WhatsApp account. Remove a pair of settings if you only connected one. Wait for the
native collector to report its provider before selecting WhatsApp operations.
Account switches affect **every** key that already has the corresponding rights on that account.

```sh
set -e
declare -A providers=([telegram-primary]=telegram [whatsapp-owner-1]=whatsapp)
messaging_operator() { docker compose -f compose.yaml -f compose.operator.yaml run --rm operator "$@"; }
test ! -e private/gateway-policy
test ! -e private/agent-gateway.token
test ! -e private/gateway-keys
permissions=$(personal_access messaging)
accounts="${!providers[*]}"
messaging_operator issue-key --new-principal --principal gateway --accounts $accounts \
  --permissions $permissions --days 90 --key-file /operator-private/gateway-messaging.token
if [ "$DEEDKIT_ACCESS" = owner ]; then
  for account in "${!providers[@]}"; do
    operations=$(personal_access "${providers[$account]}")
    messaging_operator set-messenger-operations --account "$account" --operations $operations
    messaging_operator set-sending --account "$account" --enable
  done
fi
python3 - <<'PY'
import hashlib, json, os, secrets, sys
from pathlib import Path
sys.path.insert(0, '../scripts')
from personal_access import access
os.umask(0o077)
priv = Path('private')
def h(text):
    return hashlib.sha256(text.strip().encode()).hexdigest()
sources = {'messaging': priv/'issued-keys'/'gateway-messaging.token', 'calendar': priv/'calendar-state'/'service'/'keys'/'gateway.key'}
backends = {'messaging': {'url': 'http://anymsg-api:8080', 'host_header': '127.0.0.1:18940'}, 'calendar': {'url': 'http://calendar-api:13232'}}
mods = [m for m, f in sources.items() if f.exists()]
preset = access(mods, os.environ['DEEDKIT_ACCESS'])
keys, pdir = priv/'gateway-keys', priv/'gateway-policy'
for d in (keys, pdir): d.mkdir(mode=0o700)
creds = {}
for m in mods:
    text = sources[m].read_text(); (keys/f'{m}.key').write_text(text)
    creds[m] = {'key_file': f'/run/deedkit/keys/{m}.key', 'key_sha256': h(text)}
agent = priv/'agent-gateway.token'
with agent.open('x') as f:
    f.write(secrets.token_urlsafe(48) + '\n')
live = pdir/'policy.json'
policy = {'version': 1, 'revision': 1, 'deployment': {'modules': mods, 'backends': {m: backends[m] for m in mods}},
  'profiles': {'default': preset['profile']},
  'principals': [{'id': 'my-agent', 'key_sha256': h(agent.read_text()), 'profile': 'default', 'enabled': True,
    'expires_at': '2099-01-01T00:00:00Z', 'grants': preset['grants'], 'actions': preset['profile']['actions'], 'credentials': creds}]}
live.write_text(json.dumps(policy, indent=1))
(priv/'gateway.env').touch(mode=0o600)
for path in [keys, pdir, *keys.iterdir(), live]: os.chown(path, 10001, 10001); os.chmod(path, 0o700 if path.is_dir() else 0o600)
print('policy revision', policy['revision'], 'modules', mods)
PY
echo 'DEEDKIT_PUBLIC_URL=https://agents.example.com' >> .env     # your domain
docker compose -f compose.gateway.yaml up -d --build gateway
```

The gateway starts only with a valid policy; `--check` shows why not. `private/agent-gateway.token` is your agent's Bearer key. Check the effective permissions in `messages_capabilities`, including account actions. The gateway intersects both action lists with the key and account policy.

**Webhook delivery** requires the subscription matcher (section 7 starts it), isolated dispatcher, host policy and
delivery switch in [SUBSCRIPTIONS.md](../SUBSCRIPTIONS.md#self-service-webhook-endpoints-schema-49).
The owner preset includes webhook and wake management. Check `messages_list_delivery_endpoints`
for the effective per-key limit. Self-registration on public hosts requires the operator's
`self_registration` policy. No receiver URL, key or allowed host is copied from another installation.

**Other modules.** Run `personal_access --calendar --calls` to inspect the combined owner profile.
Add calls only with a configured backend and a dedicated credential, following the
[calls guide](../services/calls/README.md). The helper grants no access to device bindings,
recordings, agent runners or other agents' feedback.

## 6. HTTPS and MCP

Point a DNS A record at the server, then `/etc/caddy/Caddyfile`:

```
agents.example.com {
    reverse_proxy 127.0.0.1:13240
}
```

`systemctl reload caddy`. Your agent connects to `https://agents.example.com/mcp` (Streamable HTTP, Bearer = the contents of `private/agent-gateway.token`). Test: `curl -s -H "Authorization: Bearer $(cat private/agent-gateway.token)" -H 'Content-Type: application/json' -d '{}' https://agents.example.com/v1/messages_capabilities`. Do not log request bodies in Caddy.

## 7. What runs by itself

`python3 deploy/personal_background.py` (as root) prepares and starts the services below. It is safe to repeat, and the daily updater runs it, so an older install gets the same setup within two daily runs. Nothing leaves the server, and no cloud key, R2 bucket or backup server is needed.

| Service | What it does |
|---|---|
| `indexer` | text of documents, OCR of pictures (Russian and English) |
| `enricher-local` | speech to text on the CPU at the lowest priority: GigaAM v3 for Russian, Whisper small for other languages |
| `file-lifecycle` | removes originals that are no longer needed |
| `subscriptions` | matches new messages to your agent's subscriptions |

**Download depth** follows the disk: one day of files per 10 GiB, from 3 to 30 days. A tenth of the disk (3 to 10 GiB) is never filled with originals. An agent can still request an older file.

**What leaves the disk.** The message, transcript and extracted text always stay. The original goes only when its processing has finished and either

- it is audio with a complete transcript, or
- it came from Telegram, which can send it again (`request_file_download`).

WhatsApp photos, videos and documents stay, because WhatsApp may no longer have them. With enough free disk only transcribed Telegram audio and Telegram documents with extracted text leave, after 7 days without a request; a WhatsApp voice note stays playable while there is room. When less than a fifth of the disk (6 to 20 GiB) is free, everything allowed above leaves after 1 day, until that much is free again.

**Your agent decides about single files.** `request_file_download` fetches an original again when it is needed; WhatsApp keeps files for about 30 days, so an older voice note that has left may not come back. With `retention` the agent marks one file: `keep` for a passport or a contract (it never leaves), `normal` to take that off, `discard` for a file nobody needs any more (it leaves at the next cleanup, unless it is an only copy). Kept files may take a tenth of the disk together. When that is full, the agent gets the list and has to free something first.

**An existing archive** is processed newest first and may take days. One command shows how far it is, and is the first thing to run when something looks wrong: which accounts receive messages, access keys that end soon, free disk, files, services and the result of the last update.

```sh
cd /opt/deedkit/deploy && python3 personal_background.py --status
```

On its first run the script also sets the collectors' media limits to `auto` and turns Telegram's older-file backfill on. Your file is kept beside it as `*.before-background`; a limit you change later is left alone. It keeps a DSN or enrichment config you made yourself, and renews the gateway's messaging key before its 90 days end. With less than 6 GiB free it starts only the cleanup and the matcher, and adds the rest on a later run. If the disk filled up before processing ever ran, Telegram files leave unprocessed, oldest first, until there is room to start; Telegram can send them again. With WhatsApp alone there may be nothing the cleanup can remove: then add disk space. It also sets `ANYMSG_SESSION_SINGLE_HOST=1`, so a collector recovers after a crash of the server; never run a clone of this server beside it.

To opt out, put `DEEDKIT_BACKGROUND=off` into `private/personal-update.env` and stop the services with `docker compose stop indexer enricher-local file-lifecycle subscriptions`.

## 8. Updates (automatic, daily)

**Asked to update an install, or to find out why it did not update?** Follow [personal-update.md](personal-update.md): one procedure for any older version, also with a nearly full disk, and what to tell the owner.

`deploy/personal-update.sh` follows `origin/main` (there is no newer release tag), but only to a commit whose GitHub `CI gate` is green. Each run: refuses if tracked files in the checkout were edited (keep settings in `.env` and `private/`); takes a local `pg_dump` of each database into `/var/backups/deedkit-local` (newest 3 kept, or 1 on a disk below 160 GB, plus one pinned dump per database from before the last successful update that never rotates; this is the only backup in this lite path, a rollback for a bad migration, media files are not included); builds; runs migrations and re-applies the SQL of every role you have; `docker compose up -d` for the services that already exist; waits for health; removes this install's own replaced images; runs the background step of section 7; writes one line to `/var/log/deedkit-update.log`. A failure before the containers are replaced leaves the old ones running. A commit whose update failed is not retried (no new dump) until a newer one appears or 7 days pass; the log says so, and deleting `/var/backups/deedkit-local/failed-sha` forces a retry. Collectors restart on an update, so their sessions reconnect.

```sh
cp /opt/deedkit/deploy/deedkit-personal-update.{service,timer} /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now deedkit-personal-update.timer
/opt/deedkit/deploy/personal-update.sh      # run once by hand to see the result line
```

**An older install on a nearly full disk** refuses the update with `less than 2048 MB free`, so the cleanup never arrives. Run the current updater once instead; it removes surplus local dumps and its own replaced images before it looks for room:

```sh
cd /opt/deedkit && git fetch origin main && git show origin/main:deploy/personal-update.sh > deploy/update-now.sh
bash deploy/update-now.sh; rm deploy/update-now.sh
```

The same command is a shortcut for any older install: it updates and starts the background work of section 7 in one run.

The timer runs at about 03:30 server time. Settings (`DEEDKIT_TRACK=tag` to follow release tags later, dump directory, keep count) are at the top of the script. Rollback instructions are in the same header. Read the release notes in [SETUP.md](../SETUP.md) when an update fails: some releases need extra steps.

## 9. Optional later

- **Backups are off by default.** When you hold data you cannot lose, read [BACKUP.md](../BACKUP.md) (encrypted dumps to storage you choose). Your VPS provider's snapshot or daily backup is a cheap extra layer.
- Not installed here, add when needed: calls (`services/calls`), recordings (`services/recordings`), picture descriptions or a cloud model ([ENRICHMENT.md](../ENRICHMENT.md)).
