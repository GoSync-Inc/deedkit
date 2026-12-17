# Messaging backup and restore

An operator mechanism, not available through MCP/REST. It does not preserve the personal Core,
other applications or provider history that has not been received yet. The automatic job,
encrypted delivery to a second VM and retention are configured. The receiver VM is reachable
only over the private tailnet and relays to object storage at a separate provider. The owner keeps
an offline copy of the recovery key outside every provider account: when the only copy lived on
the receiver, losing that VM (2026-10-22) left every earlier backup undecryptable.

Backups run in the background and gate no release (owner 11-04: «только какие-то быкапы, только в
критических случаях»). The latest verified daily backup is the restore point of every release; a fresh
backup is taken only before a critical migration, a restore or a data deletion
(docs/operations/production.md "Migration risk tiers"). A failed or late daily backup is a backup
follow-up and holds no deploy.

## Contents and consistency

`snapshot` without `--recovery-config` keeps the previous format 1: a consistent PG dump,
a manifest of all tables of this version and all referenced immutable originals.
With a private recovery config it creates format 2: additionally settings,
provider sessions and the durable spool. Absolute source paths are not written to the manifest;
inside the encrypted tar, state files are named by SHA256.

Before a cold snapshot the operator cleanly stops **only the running collectors**
of their own deployment. After the snapshot only those are resumed. The API and database stay available.
A running provider's SQLite/LevelDB must not be copied as an ordinary directory.
The code takes the same session flocks, checks that no DB lease is active and that
a session+spool exists for every real account, including temporarily disabled ones.
The lock file must exist after pairing/first start; backup opens it
read-only and never creates it as root. The cold lock is released after the state
and the PG dump are copied; immutable originals are copied and encrypted after the
collectors resume. `captured_at` shows the time of the DB snapshot, not of the end of delivery.
The completeness of the account list is checked again inside the exported PG snapshot.
The lock also applies to pairing. An external client that ignores these locks
breaks the single-owner condition and must be stopped separately.

### Online Messaging capture (ANYM-1009)

For Telethon and native WhatsApp with SQLite in DELETE journal mode, a Messaging
runner using `stream_v2` can set `"online_sqlite": true` at the top level of
`runner.json`. Omitting this option keeps the cold path above. The worker reads
the existing session files through the [SQLite backup API](https://sqlite.org/backup.html)
on read-only mounts. It never authenticates a provider. The job leaves the original
collectors running, including on retry after an interrupted capture.

For Telegram, `session_path` names the .session file. For each native WhatsApp it
names the directory containing auth.sqlite and capture.sqlite. Unsupported formats,
extra databases, unsafe paths and incomplete account coverage fail the capture.
The worker records SQLite versions and file metadata, exports the [PostgreSQL snapshot](https://www.postgresql.org/docs/18/functions-admin.html#FUNCTIONS-SNAPSHOT-SYNCHRONIZATION)
and checks the source tree again. It pins matching SQLite read transactions for
the local copy only. These can briefly delay commits. Copy progress checks a
750 ms deadline. The worker releases readers before copying and syncing the
ordinary files, checking integrity, hashing the copies and dumping PostgreSQL.

Only entries present in both matching inventories belong to the snapshot.
A new batch can create files or a rollback journal after the cut. The worker
does not enumerate them into the earlier snapshot. It checks directory and
database identity on open and compares ordinary files with the agreed metadata
before and after reading. A missing or changed ordinary file discards the
entire cut before the dump. Up to eight attempts share a 120-second admission budget.
If a journal invalidates a cut, the worker rolls back and discards that cut.
While a known session database has a rollback journal, the worker checks
for its presence every 100 ms within the same budget. It holds no SQLite
read transaction or exported PostgreSQL snapshot while waiting. It never
removes a source journal. The same wait applies if an exclusive writer
blocks the initial SQLite read and a rollback journal exists. For a session
file configured as a source, both inventories check its adjacent journal.
Once the journal disappears, the next attempt
rechecks the full source tree, SQLite versions and snapshot boundary.
Exhaustion fails the job with no automatic stop of a collector. Format 2's
`quiesced` describes the stable recovery set at the cut. The original processes
may still have live leases in the dump. The receiver verifies the original
manifest before expiring leases and quarantining the restore as usual.

For this change, ship the host runner with the profiles module and backup image.
The installer moves the module first and the runner last. If only the module
changes, an interrupted install can appear complete before all image pins move.
After an interruption, compare every installed profile's image with the attested
release image before accepting the change. Keep the previous files for rollback.

On a failed online capture the worker can leave a private `capture-error.json`
for that job. The runner copies only a known reason into `status.json` as
`error_detail` and the service log as `detail` before the next job replaces
the status. For an unstable snapshot this describes the last failed attempt.
`online_journal_timeout` means a known session rollback journal was still
present when the wait budget expired. `online_journal_present` records an
inventory rejection, which can also be due to another SQLite side file.
`online_materialization_changed` means a source disappeared or failed the
metadata check while copying the agreed inventory after the SQLite reads.
For a valid note, the runner also saves the exited container's image ID from
Docker in private `status.json` as `error_image` when available. The service
log omits it. The next status update clears it along with the failure detail.
A missing, stale or invalid note leaves the generic failure in place. The worker
keeps its public error code and never includes exception text in the note.

Activation and rollback require an idle backup runner without a journal. Follow
[Backup runner](docs/operations/production.md#backup-runner) to install the matching
attested image and runner first. Keep the previous configuration, set the option
under the runner lock, check the configuration with `--check`, then verify the
next scheduled receipt, unchanged collector start times and connection identities,
and the receiver's isolated restore. To revert, remove the option under the same
conditions before rolling back the runner or image. The next cold job will stop
its collectors for capture. Never change modes on an unfinished job.

In the configuration below, paths refer to the filesystem of the **backup process**. When
running in a container the operator mounts the needed directories explicitly. `session_path` must
match exactly the file/directory the collector uses for its session lock.
Each additional account gets its own entry and its own sources. Sources
must not overlap or contain the destination directory.

```json
{
  "accounts": [
    {"account": "telegram-primary", "session_path": "/state/telegram/telegram.session"}
  ],
  "sources": [
    {"name": "telegram-session", "kind": "session", "account": "telegram-primary", "path": "/state/telegram"},
    {"name": "telegram-spool", "kind": "spool", "account": "telegram-primary", "path": "/spools/telegram"},
    {"name": "settings", "kind": "settings", "account": null, "path": "/settings"}
  ]
}
```

The config file has mode 0600. Settings may be a single file or a directory;
include the needed account config, permits, DB/bootstrap settings and the pinned
code/compose for recovery. The private age key is stored separately from the source.
An empty accounts list is allowed only when the DB has no real accounts;
such a snapshot is explicitly not declared to contain provider sessions.

```sh
python -m messaging_service snapshot --snapshot-dir PRIVATE_NEW_DIRECTORY \
  --dump-command '["pg_dump", "-U", "OWNER_ROLE", "-d", "DATABASE"]' \
  --recovery-config PRIVATE_RECOVERY_CONFIG
```

The dump command is a trusted operator argv, without a shell and without a password in arguments.
[`pg_dump --snapshot`](https://www.postgresql.org/docs/18/app-pgdump.html) is used.
The snapshot checks for files changing during the read, SHA256/size, free disk,
and the limits of 100000 state items and 20GiB. Symlinks, hardlinks, FIFOs and other special
files are rejected. If Chromium Singleton links remain after a crash, first
check that the profile has stopped; backup neither deletes them nor ignores the error.

`backup_crypto.encrypt_snapshot` verifies the whole bundle and encrypts it as a stream with the pinned
[age 1.3.2](https://github.com/FiloSottile/age/releases/tag/v1.3.2). The final ciphertext appears only after
successful completion. The encrypted file is what is transferred to the target storage;
its presence on the same VPS does not count as an independent backup.

Since 0.9.4 the operator worker enables `consume_staged_blobs=True`: after the
full snapshot check it deletes only its own temporary copy of each
original right after it has been read into the tar/age. The ciphertext takes the freed space,
so two full copies of the originals do not have to be held at once. The source volume is
mounted read-only. On failure the staging may already be partly consumed:
the runner deletes only that job's directory and starts a new capture. A capture interrupted before
delivery (timeout, SIGTERM, Docker error) is deleted entirely, including a
partial `.encrypt-*` and an unsent `bundle.tar.age`; directories with `delivery.json`
and a package waiting for redelivery are left alone. Directories of interrupted jobs
left over from versions before this fix are not deleted by the runner: the operator removes
by hand only directories without `delivery.json` whose ID is not listed in `journal.json`. A manual call to
`encrypt_snapshot` keeps the snapshot by default; the opt-in accepts only a bool
and rejects hardlinks in staging before encryption starts.

Free space must be enough for the full snapshot, the largest original,
metadata and downloads that continue after the cold capture. The receiver additionally
needs space for the new ciphertext **before** the old confirmed copies are deleted.
Before the archive grows, the operator explicitly raises `--max-bytes`/`--quota-bytes` in the
restricted forced command, keeping the disk reserve and the ban on shell/read/delete.
To restore a package larger than 20GiB, explicitly set a suitable `decrypt_snapshot(max_bytes=...)`
and check the free space in quarantine. The decryption key is not moved to the source VM.

For local ASR, recovery settings must include the profile, its separate DSN,
the compose overlays and the pinned model revision/SHA256. The model can be downloaded again
by provenance instead of copying the weights into every backup. `pg_dump --no-owner --no-acl`
does not preserve global PostgreSQL roles: the operator separately creates the restricted
ASR login/grants and agrees the DSN **before** starting the worker in the restored environment.

## Restore drill

1. Decrypt into a **new** private directory with `decrypt_snapshot`. It checks
   age authentication, allowed tar members, the size limit, and the manifest/dump/blobs/state
   hashes. No `extractall`, symlinks, absolute paths, `..`, duplicates or extra
   unaccounted files. An interrupted restore does not publish the destination directory.
2. Create an empty separate DB with a name ending in `_restore_test`.
   Restore with `pg_restore --exit-on-error --no-owner --no-acl`. Do not mount the
   production DSN and do not connect provider workers or provider networks.
3. `verify-restore` compares all table counts/hashes and referenced file bytes/hash.
   Check **before** a migration or quarantine, which intentionally change data.
4. `quarantine-restore` revokes all old API keys, disables policies, expires
   leases and sets coverage unknown. Principals/consumers remain. An old backup must
   not bring back revoked access.
5. `recovery_state.materialize_recovery(bundle, NEW_QUARANTINE_DIRECTORY)` creates a
   separate `alias/root/...` tree, files 0600, directories 0700. It never writes to the
   source paths and does not start sessions/permits. A stored `enabled=true` inside a
   configuration is historical data: before moving it into a runtime, disable collection and
   run handover/reconciliation again. Send conditions and the outbox, once added,
   must be included in quarantine separately.
6. For an upgrade, compare all immutable data tables before/after and run the migration
   twice. Keep a runnable old version and a verified encrypted pre-upgrade
   snapshot. Clean up only your own restore DBs, plaintext staging and temporary processes.

The checks in `tests/test_recovery.py` use fictional sessions. The transport test
with a stub age checks framing, not cryptography. Real pg_dump/pg_restore,
age encrypt/decrypt and the migration drill are recorded as separate results.

## Automatic run without a Mac

For an archive that no longer fits in the extra plaintext/ciphertext
staging on the source VM, an opt-in `stream_v2` is prepared: [streaming delivery,
compatibility and verification order](BACKUP_STREAMING.md). The old mode below remains the
default; switching requires updating the receiver, host runner and backup image and
checking restore. The formats of stored backup packages do not change.

A separate opt-in [R2 receiver](BACKUP_R2.md) is available for closed object storage:
the same upload-only SSH and `stream_v2`, R2 keys only on the receiver, and an independent
restore before the protected copy is replaced.
An optional root verifier on the independent receiver keeps the recovery key
separate from the upload user and performs restore/rotation without daily Mac involvement;
its configuration and service/timer are described in the [enablement order](BACKUP_R2.md#automated-independent-restore-on-the-receiver).
Installation does not switch the delivery route by itself and does not enable the timer.

`backup_runner.py` is a separate stdlib operator program on the source VM. Its
recordings and calls profiles live in `backup_profiles.py`, installed beside it, which it loads from its
own directory (production.md, Backup runner). Its example configuration is in `deploy/backup-runner.example.json`.
The operator sets up the scheduler (for example a systemd timer) and the cleanup of the
source runner separately; service/timer examples for it are not shipped. The examples
in BACKUP_R2.md concern verification on the receiver and do not start a capture.
This is infrastructure backup; it does not move user Codex routines
and does not send notifications. The configuration is 0600, directories 0700; in the working configuration
the image is pinned by digest. The example with `accounts: []` is meant
only for a stand with no real accounts. Before registering each account,
add its session, spool, credentials/config/permit to the RO mounts/recovery sources.
The coverage check stops the backup if a real account is missing.

On start the job saves a journal and the exact container IDs of the collectors that are already running; the operator chooses the scheduler frequency. The job
stops only those and resumes them after the cold capture. Disabled collectors are not
started. A second process is rejected by a local lock, without interfering with
the work of the first. After a failure the journal lets the existing container continue;
a Docker inspect error is not treated as the container being absent. When setting up the scheduler, provide a call to the runner cleanup after an interruption,
to finish the container owned by the job and restore the state of the collectors.

The `backup` target container has pinned PostgreSQL 18.6/Python 3.13/age 1.3.2.
It has 384MiB/0.75 CPU, a read-only rootfs and sources, is writable only for staging/tmpfs,
and has no Docker socket, SSH key or private decryption key. The only additional
capability `DAC_OVERRIDE` is needed to read the collector UID's private files through RO
mounts. The PG password is passed through a 0600 PGPASSFILE in tmpfs, with no password in argv.
After successful encryption the plaintext staging is deleted before sending.

The worker's `pg_dump` writes the custom format with `--compress=zstd:1`. Restore it with `pg_restore` from
PostgreSQL 18 built with zstd, as the backup image and the receiver's verifier are (or run `pg_restore` in a
`postgres:18` container). zstd in custom format needs PostgreSQL 16 or newer, but PostgreSQL 18 writes archive
version 1.16, which `pg_restore` 16 already refused for the gzip dumps before (`unsupported version (1.16) in
file header`), so on the owner's own machine install the 18 client tools. The dump has its own limit inside the capture: `dump_timeout_seconds` in
`runner.json` (optional, a whole number 300–7200, at most the capture `timeout_seconds`; anything else is
refused as `invalid_backup_timeout`). Without it the limit is 1800 s, or `timeout_seconds` if that is lower,
so every `runner.json` valid before stays valid. A dump past the limit fails the capture as before (the worker
reports `backup_worker_failed`, the fence is released, the collectors resume). Trade-off: a slow dump now keeps
the messenger collectors paused for up to 30 minutes instead of failing the backup at the former fixed 10
minutes. The paused collectors catch up on resume, as after the usual daily pause; a verified daily point is
worth more than a failed run.

Upgrade order: the runner now always writes the limit into `worker.json`, and an older worker refuses keys it
does not know, so a newer runner with an older backup image fails every capture; a newer worker accepts
`worker.json` with or without the key (without it, `pg_dump` keeps 600 s), so an older runner with the newer
image works. The install is the one step of [production.md, Backup runner](docs/operations/production.md#backup-runner),
with the timer and the backup service idle and no capture started until it ends: first set the `runner.json`
`image` pin to the release's backup image and read it back, then install the runner, then add
`dump_timeout_seconds` if wanted. Undo, in the same kind of idle step: remove `dump_timeout_seconds` from
`runner.json` (an older runner refuses unknown keys), install the `.before-<sha>` runner, then put back the
image pin it ran with (the new runner with the old image is the pair that fails).

Schema follow (ANYM-589 B1): an unattended migration whose target the pinned image's `backup.py` does not
read moves the messaging `runner.json` `image` pin itself, before the copy, to the release's attested backup
image, under the runner lock with both backup services idle, keeping `runner.json.before-<sha>` byte for
byte ([production.md, Unattended migrations](docs/operations/production.md#unattended-migrations), phase 2).
It moves only the image, never the runner: it needs the installed runner to be the release's already.
Undo only before the migration applied (the old image refuses the newer schema, so afterwards it would fail
every capture): under the same lock and idle services, `cp -p runner.json.before-<sha> runner.json`.

Delivery uses a separate SSH key created on the source VM. The key does not give
shell/SFTP/forwarding/read/delete: the target VM runs only
`backup_receiver.py` through [`restrict,from=...,command=...`](https://man.openbsd.org/sshd.8#AUTHORIZED_KEYS_FILE_FORMAT).
The receiver code, SSH home and authorized_keys belong to root; the closed archive directory belongs to the
unprivileged upload user. The host key is pinned through an already verified admin
channel. Password login and SSH agent are not used. The receiver checks framing,
the age header, size and SHA256, writes with fsync and does not replace an existing ID.
Redelivery of the same ID/hash returns the earlier receipt. It checks
the integrity of the ciphertext but cannot check decryption without the recovery key.

The receiver has no public SSH: its provider firewall has no inbound rules, `from=` in each
authorized_keys line holds the producer's tailnet address, and `runner.json` `transfer.host`
and the pinned `known_hosts` name the receiver's tailnet address. When one receiver serves
several projects, each gets its own upload user, forced-command config, state directory,
recovery key and R2 bucket (R2 tokens are scoped to buckets, not prefixes). Exception: DeedKit's
messaging and family calendar, both the owner's, share one bucket and its token under separate
prefixes (ANYM-607; owner 10-29 «почему у нас не может быть один и тот же токен Р2 для всех
бэкапов»). What that gives up: one leaked receiver token reads and deletes both prefixes; each
prefix's objects stay age-encrypted to its own
recovery key, and the receiver, its rotation and each verifier list and delete only inside their own
prefix (`tests/test_backup_r2_shared_bucket.py`).

On a delivery error the same encrypted package and journal are kept; a retry
does not take a new snapshot and does not stop the collectors again. The error
is saved in `backups/status.json`; the last successful ID/hash/delivery and
`last_snapshot_at` are there too. Staleness must be counted from the snapshot, not from a late retry.
A bind source that is gone refuses the job before any collector stops: `error_code: backup_source_missing`, with
the mount names in `error_mounts`. A failed Docker command keeps `docker_operation_failed` and adds `error_detail`, a fixed
category of its stderr such as `bind_source_missing` or `other`; no text of stderr is kept.
The receiver's own verifier holds the upload lock for a whole restore (about an hour). A delivery it
refuses as `receiver_busy` before it stores anything (stream_v2: before the stream started; staged_v1: the
receiver checks its lock before it stores a byte, though the runner may already have sent part of the bundle
to it) is offered again, same ID, after 60 seconds. A new offer starts only within `busy_wait_seconds` of
the first (optional in `runner.json`, default and maximum 7200, 0 turns the wait off), and each offer keeps
its upload timeout; a wakeup past the bound starts none. Every busy answer prints one line to the unit's
journal (`{"status":"waiting","code":"receiver_busy","id":…,"attempt":n,"retry_seconds":60}`, the last one
`"status":"refused"`); a line that cannot be written is dropped, never the delivery. Any other error, or a busy answer
after the stream started, is not retried. The collectors already run again during that wait, the capture
timeout does not count it, `status.json` stays `uploading`, and the runner lock stays held, so a deploy skips
meanwhile. A SIGTERM during the wait takes the usual stop recovery and keeps the stream_v2 capture. A run lasts
at most capture `timeout_seconds` + the wait + upload `timeout_seconds` (21600 s at the maxima), which must
fit the backup unit's `TimeoutStartSec`. Install a runner that knows this key before adding it, and remove
the key before installing an older runner: a runner refuses keys it does not know.
systemd repeats a failed job after 5 minutes. A separate operator record
`backup-config/last-restore.json` shows the last actual restore check.

The default template keeps one confirmed copy locally. This does not give the
upload key the right to delete remote backups. For one verified copy on the
receiver, use a separate root rotation after an independent restore,
described in [BACKUP_STREAMING.md](BACKUP_STREAMING.md); the earlier shared prune timer
must be disabled or replaced before this policy is enabled. While the
replacement is being verified, both copies are temporarily kept. The old daily rotation mode keeps
the last 24, all copies younger than 24 hours, daily ones for 7 days, weekly ones for 4 weeks and the protected
verified recovery point. The root-owned `protected.json` contains its ID/size/hash;
without it, or if the hash does not match, **nothing is deleted**. The upload key cannot
change this file or start retention. The protected point is unprotected only
by a separate operator decision after the replacement has been verified.

The default receiver is limited to 30GiB/4096 packages, 20GiB per package, with a 1GiB reserve. The operator sets the working values. These are full
copies: sizes and frequency must be reviewed before a large media archive is loaded.
For example, 48 full copies a day would quickly exhaust the quota; the limit gives an explicit error
but does not solve the capacity problem. Measuring growth, moving to incremental/object backup
if needed, an independent provider/account, a separate key copy, delivery of
visible errors through a channel chosen by the owner and a regular restore drill are still
part of M18. A 30-minute frequency does not prove RPO≤1h on live volume; a synthetic
restore likewise does not prove live RTO/session recovery.

### Schema 5: permissions and access log

Since Messaging 0.5 the manifest includes 23 tables, among them `audit_log`,
chat/operation permissions and public key UUIDs. Before migration 005 the pinned
backup image must be updated: 0.4 rejects schema 5. Image 0.5 stays
compatible with backups of schemas 2–4, so it can be installed and verified before
the live DB is updated. When proxy configuration is added, include it in the explicit
list of settings sources; this does not replace a backup of the previous application and its DB.

Restore first checks all hashes, then revokes the stored keys and disables
the collectors. It also holds every provider-session claim (`session_claims.restore_hold`, schema 78; a pre-claim backup is
held by its `restored_disabled` status): before re-enabling collectors on a restored database, stop the original
environment's session services, then run `deedkit admin session-claim release` per account (COLLECTORS.md, ANYM-914). The old gateway 0.4 must not be run over a restored schema 5: it
ignores the new chat/operation restrictions. Code, schema and role grants versions
are restored consistently. Policy details: [ACCESS.md](ACCESS.md).

## Reviews: schema 6

Messaging 0.6 adds reviews, review_sources and review_counter to the manifest: 26 tables.
Install backup image 0.6 before migration 006; it reads schema 2–6. The old image 0.5
does not accept schema 6. In a restored copy, check that authors,
request UUIDs, revisions/provenance and the counter are preserved, then run the standard quarantine.
Review marks do not turn into send permissions or ACK changes.

## Schema 32: event delivery and private feedback

The manifest includes 63 tables, adding subscription consumption, hashed page
receipts, registered receiver metadata, receiver bindings, the durable hint
outbox and key-owned local feedback, original residency, eviction journals,
durable backup fences and independent file-understanding artifacts/profiles.
Supported schema versions are 2–34. Install
the matching backup runtime before applying schema 32; older pinned runtimes
must reject newer schemas rather than silently omit the delivery state.

Receiver signing bytes remain in separate private operator files, never in the
DB tables or packages. Include those files and the dedicated dispatcher DSN in
the explicit encrypted recovery-state configuration. Verify table hashes before
quarantine. Quarantine then disables receivers, cancels pending/leased hints and
removes page receipts, while preserving consumed positions, historical hints
and feedback. Closed subscriptions, revoked API keys and disabled collectors
still require explicit reviewed reconfiguration before any restored runtime
may resume work. The dispatcher must stay stopped during a restore drill.
From schema 40 quarantine also sets `retention_hold` on every closed definition, so
subscription pruning never touches restored matches or consumption until the
operator runs `release-retention-hold` ([SUBSCRIPTIONS.md](SUBSCRIPTIONS.md#event-retention)).
An older restore quarantined at its own schema has no hold after migration 40, but its
definitions are closed and acknowledged-event retention never prunes closed ones; rerun
quarantine after migrating it to set the hold for later pruning paths.

Schema 41 adds `reply_snoozes`, `reply_mutes` and the `reason`/`note` columns of
`reply_dismissals` to the manifest; backups of schemas 2-40 still restore.

Schema 42 adds `owner_message_reads`, the receiving-period columns of
`collector_health` and the read-source columns of `chat_read_observations`;
backups of schemas 2-41 still restore.

Schema 43 adds `person_links` (owner-made person links, ANYM-283) to the manifest;
backups of schemas 2-42 still restore.
Schema 44 adds `api_key_operations` (repeatable key issue, ANYM-495) to the manifest;
backups of schemas 2-43 still restore.

## Family calendar

The backup image also captures the family calendar (ANYM-605): `python -m
messaging_service.backup_worker` with `"profile": "calendar"` and the keys `id`, `dsn_file`,
`vault_directory`, `profile_directory`, `recipient_file`, `work_directory` (read-only
mounts of `${CALENDAR_STATE_DIR}/service/vault` and `${CALENDAR_STATE_DIR}/service`). It
writes `bundle.tar.age`, `result.json` and `captured.json` like a staged messaging run;
without `profile` the worker behaves as before. Receiver verification is ANYM-606, the
daily schedule and the data-policy line ANYM-607 (below and docs/DATA-POLICY.md), the restore
procedure ANYM-610 ([Restore the family calendar](#restore-the-family-calendar)).

The host runner takes it with its own `runner.json` (ANYM-608; example:
`deploy/backup-runner-calendar.example.json`: the production paths, with the receiver host and
the image as placeholders) and its own `directory`,
journal and lock. Keys: `profile: "calendar"`, `directory`, `project`, `network`, `image`,
`dsn_file`, `recipient_file`, `state_mounts` (`vault` and `profile`: the host paths of
`${CALENDAR_STATE_DIR}/service/vault` and `${CALENDAR_STATE_DIR}/service`, mounted read-only at
`/sources/vault` and `/sources/profile`), `transfer`, `timeout_seconds`, `keep_local` and
`host_lock` (messaging's runner lock, `/opt/personal-os-probe/backups/.runner.lock`); optional
`delivery_mode` (`staged_v1` only: the calendar worker stages) and `busy_wait_seconds`.
`files_volume`, `mounts`, `recovery` and `dump_timeout_seconds` are refused, and so is a
`host_lock` that is the profile's own lock. Without `profile` (or with `"messaging"`) a
`runner.json` is read as before.

A calendar run never lists, stops or starts an application container: its journal records
`stopped: []` and names only its own worker, `deedkit-calendar-backup-<id>`, labelled with its
project; a journal naming anything else is refused before any Docker call. Recovery
(`--recover-stop`) stops and removes only that worker. A capture that failed before its
`result.json` is abandoned (the job directory goes, no fence action: the calendar capture
opens none) and the next run takes a new snapshot; an encrypted bundle and a lost receipt are
delivered again under the same ID, with messaging's journal, `receiver_busy` wait and resume.
The calendar delivers to the [R2 receiver](BACKUP_R2.md), which speaks only the v2 wire: the runner
sends its staged `bundle.tar.age` over `backup-put-v2` (header `max_bytes` = the file's size and
`snapshot_sha256` = the sha256 of the bundle's `manifest.json`, which the worker writes into
`result.json` and the verifier's proof must equal; then 1 MiB frames and the footer), and a stored
duplicate answers the header (ANYM-607). A `result.json` without `snapshot_sha256` (a backup image
from before this) is refused `invalid_backup_result` before any upload, so this runner needs a backup
image with the same change; messaging's delivery is unchanged.
The worker deletes the plaintext staging right after encryption.

Exclusion: a calendar run, a `--recover-stop` and a `Persistent=` catch-up first take the
profile's own `<directory>/.runner.lock` (held: `backup_job_already_running`), then wait up to
5400 s for `host_lock`, polling every 5 s; at the bound the run ends `host_lock_busy` (the
status file says so) with no journal and nothing started. It holds both until it ends.
Before it creates its worker it writes `<host_lock>.unsettled`, and removes it only once that
worker is verified absent or stopped (the run's end, `--recover-stop` or the next run): while
it exists, `production.py deploy` (with or without `--auto`) returns `busy`
(`backup_running`), so a worker left running by a failed recovery or a killed runner never
overlaps a deploy. While
it holds `host_lock`, autodeploy skips (exit 75), messaging's runner refuses
`backup_job_already_running` and systemd retries it, and a manual `production.py deploy`
returns `busy` (`backup_running`) before any change. `backup_runner.py --config <file>
--check` is read-only (no Docker call, no lock, nothing created): it prints
`{"status":"idle"}` and exits 0, or prints the unfinished journal's `id`, `phase` and the
number of stopped collectors and exits 3.

The bundle holds:
- `database.dump`: `pg_dump --format=custom --no-owner --no-acl` of `family_calendar`,
  taken from the snapshot exported by one REPEATABLE READ READ ONLY transaction;
- `manifest.json`: `profile: calendar`, `schema_version` (`max(version)` of
  `fcs.migrations`), `tables` and `type_warnings`, `dump_sha256`, `state_files` (bytes and
  sha256 each), `vault_warnings`, `vault_staging_skipped` and
  `restore_mode: verify_only_no_provider_calls`;
- `state/vault/`: the Fernet `key` and every `<connection>.enc` token;
- `state/profile/`: `postgres.env`, `gateway.json`, `worker.json` and `runtime.json` when
  present. `gateway.json` and `worker.json` hold the two service roles' passwords and are kept
  because the restore reuses their `bind`, `allowed_hosts` and `allowed_origins`.

The table manifest needs no table list: in the snapshot, with `TimeZone=UTC`, `DateStyle=ISO`,
`IntervalStyle=postgres`, `extra_float_digits=3`, `search_path=pg_catalog`, `lc_monetary=C` and
`bytea_output=hex` set locally, every ordinary table outside `pg_catalog` and
`information_schema` gets its row count and the sha256 of its sorted per-row sha256 digests of
the row's text form. A table a later migration adds is picked up from the catalog. A column
type outside the tested set (built-in base types, arrays, enums, domains over those) is still
hashed and listed in `type_warnings`; the backup is never refused for it.
`backup_calendar.calendar_manifest` rebuilds the same manifest from a restored database.

State files are read after the snapshot export, each opened with `O_NOFOLLOW` and read
through the held descriptor; a symlink or non-regular file refuses the capture
(`calendar_state_unsafe`). The writer's `.tmp-*` staging files are skipped and counted. Each
token's Fernet HMAC is checked under the copied key. Refusals, which build no bundle and leave
the previous protected point as it is: an enabled connection without its token
(`calendar_vault_incomplete`), a token under another key (`calendar_vault_key_mismatch`),
tokens without a key (`calendar_vault_key_missing`), a missing `postgres.env`, `gateway.json`
or `worker.json` (`calendar_profile_incomplete`). The worker prints only the code; the
connection or file it names is in `refused.json` in the private work directory. A disabled
connection without a token, a token without a connection row, a missing `runtime.json` and an
unknown vault entry are `vault_warnings`; the bundle is still built. An empty calendar (no
connections, a vault with only `key`, or no vault directory yet) builds a valid bundle.

Not in the bundle: agent key files (the database keeps their hashes; recovery:
[Restore the family calendar](#restore-the-family-calendar), Agent keys),
calendar logs, the container image and the raw provider data outside the database.
`backup_crypto` accepts `state/` members only in a bundle whose first member is a manifest with
`profile: calendar`, and such a bundle accepts no `files/` or `recovery/` member; messaging's
member rules are unchanged.

Retention: the calendar keeps one protected point plus room for one candidate
(`max_objects` = 2, and rotation keeps `protected: 1`, backup_r2_receiver.py:870), so
calendar data edited later is recoverable only as of the last protected point.

### Daily run and freshness (ANYM-607)

On the production host `deploy/deedkit-calendar-backup.service` runs the installed host runner
(`/opt/personal-os-probe/ops/backup_runner.py`, the same file as messaging's) with
`/opt/deedkit/calendar-backup/runner.json`, and `ExecStopPost` runs the same config's
`--recover-stop`. `deploy/deedkit-calendar-backup.timer` fires daily at 16:00 UTC with
`Persistent=true`; the runner's 5400 s wait for messaging's lock (or a running deploy's) ends before
messaging's 18:00 run. The hour only schedules; the lock excludes (above).
Its `ExecCondition` admits a start only up to 16:02 UTC (a `Persistent=` catch-up after a reboot or a
late manual start is skipped; an unreadable clock skips too; the timer fires within 16:00:31,
`AccuracySec=1s`). `TimeoutStartSec=6300s` plus the main process's stop and `ExecStopPost`, each with
its own `TimeoutStopSec=180s`, ends every admitted run, its lock wait and recovery included, before
18:00; a skipped start runs no recovery (`SERVICE_RESULT=exec-condition`), and the unit has no
`Restart=`, so the calendar never holds messaging's lock into messaging's run. A skipped or failed day
is made up the same night by the catch-up below (before ANYM-694 it stayed in `status.json` until the next day's run); a journal an earlier recovery left waits for the next
admitted run, and its `.unsettled` marker keeps deploys out meanwhile. The unit may write only its job directory and messaging's
backup directory (the shared lock and its `.unsettled` marker). The capture limit is
`timeout_seconds` 900 and the receiver busy wait `busy_wait_seconds` 1800.

The calendar's bundle goes to its own receiver project on the shared backup server: its own upload
user, forced-command line, state directory, recovery key and prefix in messaging's private R2
bucket (BACKUP_R2.md,
Calendar verifier instance), verified there by the calendar verifier, which takes turns with
messaging's ([Two verifiers on one receiver](BACKUP_R2.md#two-verifiers-on-one-receiver)).

Freshness at a glance, read-only, one command per host. Production host: the state, error code,
time and age of the last successful capture (`status.json` `last_snapshot_at`) of each side:

```sh
sudo python3 -I -c '
import json
from datetime import datetime,timezone
for name,path in (("messaging","/opt/personal-os-probe/backups/status.json"),("calendar","/opt/deedkit/calendar-backup/backups/status.json")):
    try:s=json.load(open(path))
    except OSError:print(name,"no status");continue
    at=s.get("last_snapshot_at");age=str(datetime.now(timezone.utc)-datetime.fromisoformat(at)).split(".")[0] if at else "-"
    print(name,s.get("state"),s.get("error_code") or "-","last capture",at or "never","age",age)'
```

Backup server (root): the verifier status and the time and age of the last protected proof
(`last-success.json` `verified_at`) of each side:

```sh
python3 -I -c '
import json
from datetime import datetime,timezone
for name,directory in (("messaging","/srv/backups/deedkit/verifier"),("calendar","/var/lib/deedkit-calendar-backup-r2/verification")):
    def read(file):
        try:return json.load(open(directory+"/"+file))
        except OSError:return {}
    s,p=read("status.json"),read("last-success.json");at=p.get("verified_at")
    age=str(datetime.now(timezone.utc)-datetime.fromisoformat(at)).split(".")[0] if at else "-"
    print(name,s.get("status","no status"),s.get("error") or "-","last proof",at or "never","age",age)'
```

What alerts (ANYM-694). `deploy/calendar-backup-freshness.py` (stdlib only, read-only: no lock, no docker, no
network; installed as `/opt/deedkit/calendar-backup/freshness.py`) reads `last_snapshot_at` and prints one JSON line:
`fresh` (exit 0), `stale` (exit 4: older than the limit, or no `last_snapshot_at`) or `unknown` (exit 5: no file, an
unreadable or corrupt one, a time that cannot be parsed or more than 5 minutes ahead; up to 5 minutes ahead counts as
age 0). The age counts from the snapshot, never from a delivery retry.

- **29 h, the alert.** `deedkit-calendar-backup-fresh.timer` runs `deedkit-calendar-backup-fresh.service` hourly with
  `--max-age-hours 29`; the unit fails on stale or unknown and writes `backups/freshness.json` (mode 0644:
  `checked_at`, `last_snapshot_at`, `max_age_hours`, `status`, `exit_code`, `age_hours`). `scripts/production.py status`
  prints one line from it on stderr, beside the JSON:
  `calendar backup: fresh|STALE|UNKNOWN age=12.3h (checked <time>)`; an absent file or one older than 3 hours prints
  `calendar backup: no recent freshness check`, an unreadable one `calendar backup: freshness file unreadable (<reason>)`.
  29 h because the daily snapshot is 16:00, the catch-up runs by 19:15 and its lock wait is at most 5400 s, so a day
  the design repairs is made up before 16:00 + 29 h = 21:00 the next day: STALE means the catch-up also failed or
  could not run. This is a status line and a failed unit, not a message to the owner (that would be a send, a named
  follow-up).
- **22 h, the catch-up.** `deedkit-calendar-backup-catchup.timer` fires at 19:15 UTC (`Persistent=true`) and
  `deedkit-calendar-backup-catchup.service` runs the same runner, recovery, sandbox and budget as the daily unit, but
  starts only when two `ExecCondition` lines pass: the clock is between 19:00 and 23:59 (an unreadable clock skips),
  and the freshness script with `--max-age-hours 22` exits 4 or 5. On a healthy day it is a no-op, so there is never a
  second snapshot: a normal snapshot is at most 8 h old at 23:59. The window stops at midnight because the morning is
  the daily unit's: after downtime across 16:00, its own `Persistent=true` boot run is admitted until 16:02, and both
  timers fire at boot, so a morning catch-up would make a second snapshot (the runner's lock orders two runs, it does
  not stop the second). The latest admitted start (23:59:59) plus `TimeoutStartSec` plus 2 x `TimeoutStopSec` ends at
  01:50, long before the next 16:00. It repairs a failed 16:00 run as well as a skipped one. Exclusion with
  messaging's 18:00 run and a deploy is the runner's host lock, as for the daily run. Residual: a 16:00 run that
  failed, followed by a host that is down at 19:15 and up the next morning, waits for the next 16:00 run: the newest
  snapshot is then about 48 h old at that run, so `status` shows STALE from 29 h until that run makes it up.

A skipped 16:00 start no longer waits for the next day. The daily unit, its 16:02 admission and the 16:00 timer are
unchanged. Host install: `docs/operations/production.md`, "Calendar backup freshness and same-night catch-up".

A corrupt `status.json` is an operator case: the freshness line says `unknown`, and a catch-up cannot repair it (the
runner reads the previous file when it writes status). Steps: stop both calendar timers
(`systemctl stop deedkit-calendar-backup.timer deedkit-calendar-backup-catchup.timer`); under the runner lock
(`/opt/personal-os-probe/backups/.runner.lock`) rename `/opt/deedkit/calendar-backup/backups/status.json` to
`status.json.corrupt-<date>` in the same directory; start the catch-up service once
(`systemctl start deedkit-calendar-backup-catchup.service`; it is admitted only 19:00-23:59, otherwise start the daily
service before 16:02); read `fresh` from the freshness command; start both timers again.

### Restore the family calendar

A restore (ANYM-610) is not only `pg_restore`: the worker has provider egress, `pg_dump` does not carry the two
service roles, `db-roles` would mint new passwords and rewrite the profiles without `bind`, `allowed_hosts` and
`allowed_origins`, and agent keys exist only as hashes. `deploy/calendar-restore.sh` restores the protected point into
the scratch project of `deploy/compose.calendar-restore.yaml`: the database and the API, no worker, no vault mount, one
internal network, no published port, so restored tokens cannot reach Google or iCloud. Docker publishes no port for a
container whose only network is internal; the read below goes to the API's own loopback through `docker compose exec`.

Before you start, on the backup server as root: Compose v2 (`apt-get install --no-install-recommends
docker-compose-v2`), and both files of the release copied into one root-only directory. `DIGEST` is the calendar image's
digest, of the release whose highest migration equals the bundle's `schema_version` (normally production's: `docker
inspect --format '{{.Image}}' deedkit-calendar-calendar-api-1`), verified first from a machine with `gh`: `gh attestation
verify oci://ghcr.io/gosync-inc/deedkit-calendar@<digest> --repo GoSync-Inc/deedkit --signer-workflow
GoSync-Inc/deedkit/.github/workflows/ci.yml --source-ref refs/heads/main --source-digest <sha40>
--deny-self-hosted-runners`. Then:

```sh
DIGEST=sha256:<verified digest> bash calendar-restore.sh
```

It stops at the first failure, and on every exit, success, failure or signal, it tears down. Its steps:

1. Take the verifiers' host lock (`/var/lib/deedkit-backup-verify/host.lock`, one heavy restore at a time, waiting at
   most an hour) and hold it to the end; a run that cannot get it creates nothing. Check free disk against the
   verifier's bound with the plaintext added: twice the point's bytes plus `postgres_headroom_bytes` and
   `reserve_bytes`. Resources an interrupted run left are removed and the run ends: run it again.
2. Decrypt the protected point into a new 0700 directory under `/srv/backups`, after its download and sha256 check. The
   verifier's pinned backup image does the decrypting, with no network and the verifier's bounds.
3. Copy the four bundled profile files into the scratch state directory, owned by the API's user; the vault stays out.
   Check that each profile's DSN host is the Compose service `calendar-db`, which resolves inside the scratch project;
   rewrite only this copy when it names another host. Production's bundles hold `runtime.json`; the format allows a
   bundle without it, which stops at this copy. The owner DSN it would hold is
   `postgresql://fcs_owner:<POSTGRES_PASSWORD>@calendar-db:5432/family_calendar`, port 13232.
4. Start the scratch `calendar-db` with the bundled `postgres.env`. Create `fcs_gateway` and `fcs_worker` with the
   passwords in the bundled `gateway.json` and `worker.json` (never `db-roles`, which would mint new ones),
   `pg_restore --exit-on-error`, then apply `roles.sql` read from the release's image. The roles come first, as in the
   verifier, so a policy naming one still restores. A failed restore prints only the verifier's fixed phrase for it.
5. Start the scratch `calendar-api`. Prove: no vault and no route out from inside the API (a connection to a public
   address, never a provider, must fail), `schema-status`, the read-only `db-roles --check` (it mints nothing), and the
   bundle's table manifest (ANYM-605) rebuilt from the restored database, printing only booleans and counts.
6. One read through the API by a temporary read-only principal, created in the scratch database with a key given on
   stdin and deleted after. It prints only the HTTP status and a count of calendars. An empty calendar has no grant to
   read with and stops here.

Teardown works by the project's label and the directory's prefix, so it needs no Compose config and no earlier step. It
removes the scratch containers, the helpers (which carry the same label), the volume, the network, the state directory
and the decrypted files, lists each, and fails if anything is left or if Docker cannot say. The pulled image and the Compose package stay, and
neither holds data; delete your copy of the two files. Stderr that can quote a password or a row goes to a private file
removed with the rest, and the scratch containers log nothing.

A production restore runs the same steps only as a section 2 gated restore (AGENTS.md section 2): an Astra-reviewed
plan, a fresh verified backup and an undo. It uses production's own Compose file and volume names, and starting the
worker, which reaches the providers, is a step of that plan.

Agent keys. Restored principals keep their key hashes, so an agent that still holds its key works unchanged. An agent
that lost its key gets `deedkit admin key issue <new-id> --like <old-id> --days N` (docs/operations/production.md,
"Issue a key like an existing one"; ANYM-496), its client is rebound to the new key, and the old principal is revoked
(ANYM-497). No hash recreates a key.

## Recordings archive bundle (ANYM-714)

The recordings archive (one SQLite file with transcripts and summaries, including other people's speech) is
backed up as its own profile, never as a member of the messaging or calendar bundle. This section is the
format and the host runner's plumbing (part 1 of 5); staging the snapshot and the units are ANYM-727, the
receiver, verifier, restore helper and protected point ANYM-728, installation ANYM-731, deletion ANYM-730.
Nothing runs it yet and no production config carries it.

Bundle: manifest `"profile": "recordings"`, `format` 1, and exactly two members, `manifest.json` and
`state/archive.sqlite` (any other member, a second state file or a path escape is refused when sealing,
encrypting and decrypting). The manifest records `user_version` (accepted: 1 to 5, every schema this package
supports; a newer one is refused `recordings_schema_unsupported`, so a helper older than the archive fails
closed), `bytes`, `sha256` and `archive`: `archive_id`, `incarnation`, the highest event `sequence` and the
record `records` count, all read from the snapshot's `meta` (key/value rows `archive_id`, `incarnation`)
and tables. A schema 1-2 archive has no `meta` and is refused until ANYM-724's schema 3 has run. The messaging
and calendar validators refuse this bundle, and this one refuses theirs; a runner or reader from before this
change refuses it by its `profile` value (`invalid_backup_config`, `unsupported_backup`).

Worker (`python -m messaging_service.backup_worker`, `"profile": "recordings"`, keys `id`, `snapshot_directory`
(read-only, holds `archive.sqlite`), `recipient_file`, `work_directory`; no network, no database): it checks the
staged file in place: a regular file (no symlink), non-empty, SQLite header, the archive's `application_id`, a
supported `user_version`, `PRAGMA integrity_check` and a `meta` identity that is unambiguous (exactly one text
`archive_id`, one integer `incarnation` >= 1; integer `sequence`). It writes only `manifest.json` into
`<work>/snapshot` (identity facts, no speech) and streams the archive from its read-only staging into the
encryption, so no second plaintext copy exists; that directory is removed on every exit. Otherwise the job
ends with one fixed code in `refused.json` and the status file and creates no bundle: `recordings_snapshot_absent`,
`_empty`, `_unsafe`, `_corrupt`, `_foreign`, `recordings_schema_unsupported`, `recordings_identity_missing`.
A valid archive that lost data (emptied, re-initialized) is not decided here: the worker only records the
identity facts, and the continuity decision against the protected point is ANYM-728.

Host runner config (`profile: "recordings"`): `directory`, `project`, `image`, `recipient_file`, `transfer`,
`timeout_seconds`, `keep_local`, `host_lock` and a `recordings` object `{staging_directory, state_directory,
capture_timeout_seconds}` (60-7200 s, the worker's deadline); optional `delivery_mode` (`staged_v1`) and
`busy_wait_seconds`. Unknown keys, the calendar's `network`/`dsn_file`/`state_mounts` and overlapping paths (the
staging or state directory equal to, inside or holding another, the runner `directory`, `host_lock`,
`recipient_file` or a transfer key file; the runner empties staging, so none may live there) are refused. The run follows the calendar's rules: no application container is listed, stopped or started, the
worker is `deedkit-recordings-backup-<id>`, the same lock order and `host_lock` wait, the v2 wire, the journal
and resume. Its worker has `--network none` and sees only its job's staging directory read-only.

Plaintext hygiene: the snapshot is staged in `<staging_directory>/<job id>` (0700), the only place the archive's
plaintext exists. The runner empties the staging directory (never the directory itself) at the start of every
new job, when the worker has exited, when a job fails, when an `upload`-phase journal resumes, and in
`--recover-stop` (after the owned worker is stopped; a failed cleanup does not undo the stop and sets
`staging_cleanup_failed`). It refuses (`staging_mount_refused`) before deleting anything when the mount table
shows a mount inside staging or a directory is on another device.
The marker `<state_directory>/.unsettled` records the worker until it is verified stopped, like the calendar's
`<host_lock>.unsettled`; `production.py` does not read it (the run holds `host_lock` throughout; a deploy check
for it is for ANYM-727/731 to decide).

### Staging, slot and admission (ANYM-727)

The recordings job runs from `deedkit-recordings-backup.timer` daily at 21:30 UTC, with a catch-up at 23:15 UTC
(`deedkit-recordings-backup-catchup.timer`; it acts only from 23:00 and when `freshness.py` reports the last good
bundle older than 22 hours). 21:30 follows messaging (18:00), the calendar run (16:00) and the calendar catch-up's worst
case (19:15 + 6300 s + two 180 s stops = 21:06 UTC). Polling the archive and this timer are independent: if the
archive is off (not enabled in the recordings config, or the container is stopped), the job ends `skipped` with
`recordings_skipped_archive_disabled` or `recordings_skipped_container_down`, exit 0, and nothing is staged.

Staging directory: `/opt/deedkit/recordings-backup/staging` on the host (override `RECORDINGS_BACKUP_STAGING`), mounted
at `/run/deedkit/backup-staging` in the recordings container; owner 10001:10001, mode 0700, created by hand at installation
(ANYM-731). The runner refuses any other owner or mode (`recordings_staging_unsafe`). The snapshot is taken by
`docker exec deedkit-recordings ... --backup-to /run/deedkit/backup-staging/<job id>/archive.sqlite` (SQLite Online Backup, one
consistent file); the worker reads it in place, so there is no separate copy deadline: the copy runs inside the exec
deadline, the hash has its own deadline, and the worker refuses `recordings_snapshot_changed` when the file differs from
the recorded size or sha256.

Admission (before anything is staged): the runner reads the other profiles' timer files, and starts only when its
whole bound ends at least 15 minutes (900 s) before the next scheduled start of another profile; otherwise it ends
`skipped` with `recordings_skipped_window` (an unreadable timer file: `recordings_skipped_schedule_unknown`). The bound
is the unit's, for every phase including a resumed `upload`: the worst case of all deadlines plus the two stop budgets
(180 s each) the service may use after its TimeoutStartSec. A start of another profile that is already due, within its
`RandomizedDelaySec` plus 120 s, is a veto too (that run may be waiting for the shared lock). While running it yields at
checkpoints and in the capture poll loop when the guard time arrives (`recordings_skipped_yielded`). The worker's capture
budget starts after the staging work, not at the journal's creation. Disk: free space must cover `min_free_bytes` plus
the expected archive size (`expected_archive_bytes`, default 1 GiB, or the last recorded `archive_bytes` of the status
file when larger), else `recordings_skipped_disk`.

Locks and cleanup: the recordings run never waits for the host lock (`recordings_skipped_lock_busy`; see the retry
below), but when it gives up it first empties what a crashed earlier job left in staging, under the runner's own lock alone. `--recover-stop`
takes only the runner's own lock (it touches nothing of messaging or calendar), so it is never blocked by another
profile. A `docker exec` that hits its deadline is not trusted to have stopped the snapshot producer: the runner finds
the processes in the container whose arguments carry this job's snapshot path (`docker top`), kills them and checks that
none is left (`recordings_exec_unverified` otherwise; staging is then not emptied under a live writer, and the recovery
looks again). A cleanup that fails is an error (`staging_cleanup_failed`, exit 1), also after a skip. A skipped job
leaves the freshness clock alone, so the catch-up timer decides.

Retry on a busy lock (11-09: automatic deploys held the lock over both calls slots and the calls state went 37 hours
without a backup): a recordings or calls run that skips with `_skipped_lock_busy` inside its own unit (its cgroup names
`deedkit-<profile>-backup[-catchup].service`; a hand run schedules nothing) asks systemd for one transient timer,
`deedkit-<profile>-backup-retry-<UTC date>`, that starts `deedkit-<profile>-backup.service` 1200 s later and prints
`{"retry":<name or null>,"in_seconds":1200}` before its skip line. The retry is an ordinary run (same admission, lock
and unit time limit). The timer stays loaded after it fires (`RemainAfterElapse=yes`), so systemd refuses a second one
that UTC day; a failure to schedule changes nothing about the skip. No unit file changes. Undo: `systemctl stop
'deedkit-*-backup-retry-*.timer'` (a reboot also drops them); the runner change itself rolls back with the release.

### Recordings archive: freshness and size (ANYM-728)

`deploy/recordings-backup-freshness.py --verifier-directory /var/lib/deedkit-recordings-backup-r2/verification
--max-age-hours 30 --state /var/lib/deedkit-recordings-backup-r2/freshness-state.json` is read-only on the verifier
directory and prints one JSON line: `status` (`fresh`, `stale`, `unknown`), the last verified success and its ages
(`age_hours` is the snapshot age from the manifest's capture time, `verified_age_hours` the verification's), read from
the proof of exactly that verification, `last_error` and `last_error_at` (the verifier's last failure, for example
`archive_content_lost`, kept across idle ticks), `bytes` of the protected point, the archive identity (`archive_id`, `incarnation`,
`sequence`, `records`; no title, no text) and `unchanged_days` with the hint `unchanged_for_7_days` when the counters
have not moved for a week, which means a healthy archive that stopped collecting. Exit 0 fresh, 4 stale, 5 unknown.
The collector's own last success and error are the recordings service's `POST /v1/archive_status` (read scope); the
script never calls it.

Expected size and retention: the backup server and the R2 prefix hold one protected point and room for one
candidate, no older history; with `expected_archive_bytes` of 1 GiB that is about 2 GiB of ciphertext plus the
verifier's scratch for one plaintext copy during each verification. A deleted record leaves the backup at the next
verified replacement of the protected point (ANYM-730): the deletion command raises the archive incarnation, writes tombstones
(`tombstones(provider_hash)`, SHA-256 of namespace NUL provider id) and vacuums the file, services/recordings/README.md "Schema 5 and
owner-requested deletion".

Installation, activation, the first protected snapshot and the restore drill are one reviewed operation plan: [docs/operations/recordings-archive-activation.md](docs/operations/recordings-archive-activation.md) (ANYM-731).

## Calls state (ANYM-778)

The calls state (`voice.sqlite3`) is backed up as its own profile. This section is the producer; the backup server's
proof is [Calls verifier instance](BACKUP_R2.md#calls-verifier-instance) (ANYM-781: an isolated restore recomputes
`PRAGMA integrity_check`, the per-table row counts and the row digests against the manifest, any difference is
`restore_mismatch` and the previous protected point stays) and the schedule, freshness and installation are ANYM-782 (below).
On prod the calls service runs as container `personal-os-voice-voice-1` with its state under `/opt/personal-os-voice/data`;
this daily backup is the calls state's release restore point (`docs/operations/production.md` "Migration releases").

What the bundle holds: the whole database: briefs, calls and results, events, learning tables, decision journals and the
single-use media-handshake tokens (`outbound_attempts`), encrypted to the recipient file. It goes only to the receiver the
`transfer` section names, which delivers to the object storage the R2 receiver requires. It does not cover the
container image, logs, or keys the database never held (services/calls/README.md "Storage and MVP limits").

Config (`profile: "calls"`, deploy/backup-runner-calls.example.json): `directory`, `project`, `image` (the pinned backup
image, for the worker), `recipient_file`, `transfer`, `timeout_seconds`, `keep_local` (1 only), `host_lock`, optional
`delivery_mode` (`staged_v1`) and `busy_wait_seconds`, and a `calls` object: `staging_directory`, `state_directory`,
`capture_timeout_seconds`, `data_mount` (the host path of the calls state directory), `calls_container` and `timers`. An
unknown or missing key is `invalid_backup_config`. Staging is never inside the runner root, its lock, a credential or a
timer file, and `data_mount` never overlaps staging, the state directory or the runner root.

Capture: a helper container, never a process in the calls container, from the image that container runs at this start
(`docker inspect`, so no pinned image can be removed by image retention): `--network none --read-only --cap-drop ALL`,
64 MiB memory without swap, 16 processes, half a CPU, user 10001, the state directory read-only and this job's staging
directory (owner 10001, 0700) writable. It opens the database `mode=ro`, copies it with the online backup API in steps of
64 pages with a 20 ms pause, runs `PRAGMA integrity_check` on the copy, then `VACUUM INTO` a second file, so pages of
deleted rows are not in the bundle, and removes the first copy. Writer bound: a commit returns within 250 ms during the
copy (measured by tests/test_backup_calls.py). Rollback-journal SQLite restarts a copy when a writer commits, and a restart
waits 1 s, so writes during a call delay the copy until they pause; the copy gives up with `calls_snapshot_busy` after 120
busy answers in a row, or `calls_helper_timeout` at `capture_timeout_seconds`. On a timeout the runner removes the helper
and reads back that it is gone before it cleans staging; unverified is `calls_helper_unverified`, staging stays, and the
recovery looks again. An absent calls container is `no_calls_container` and starts nothing. Disk: admission needs
`min_free_bytes` (1 GiB) plus three times the largest of the live file's size, the last snapshot and 256 MiB in staging (the
copy, the vacuumed file and SQLite's temporary files) and once more for the ciphertext, else `calls_skipped_disk`; while it
writes, the helper stops with `calls_no_space` when free space on staging falls below `min_free_bytes`.

Bundle: `bundle.tar.age` with exactly two members, `manifest.json` first and `state/voice.sqlite3`. The manifest holds
`profile: calls`, `schema_version` 1 (the bundle format), `user_version` (SQLite's, separately), `captured_at` (when the
copy began; the content is never older), `created_at`, `tables` (per table `rows` and the sha256 of its sorted row
digests), `voice_events_max_seq`, `bytes` and `sha256`. Any other member is refused when encrypting and decrypting. The
worker runs in the pinned backup image with no network and sees only staging read-only.

Exclusion: the same as recordings: the profile's own `.runner.lock`, then messaging's `host_lock` with no wait
(`calls_skipped_lock_busy`, with the one retry a day of "Retry on a busy lock" above), the other profiles' timer files read at every start (`calls_skipped_window`,
`calls_skipped_schedule_unknown`, `calls_skipped_yielded`), `calls_skipped_disk`, and a deadline per phase. Its unsettled
marker is `<state_directory>/.unsettled`. A failure at any phase ends with a fixed code, removes staging and leaves the
previous protected point, the other profiles' journals and the calls container untouched; the next run takes a new snapshot.

Plaintext exists only in the helper's memory and the staging directory, which is emptied after encryption and on every
failure. Logs and the status file hold codes and counts only.

### Calls state: slot and units (ANYM-782)

`deedkit-calls-backup.timer` runs the job daily at 02:15 UTC; `deedkit-calls-backup-catchup.timer` at 04:15 UTC acts only
between 04:00 and 04:59 and when the runner's status file reads the newest snapshot over 22 hours old or unknown. 02:15 follows
the latest evening catch-up a clock condition admits (23:59:59 + 6300 s + two 180 s stops = 01:50:59, plus the 15 minute guard).
Each unit's `TimeoutStartSec` is 5400 s: the run's 5395 s from the example's budgets, inside the admission bound of 5875 s
(worst case 5515 s, two stops). The calls and recordings configurations name each other's timers; the calendar configuration
rejects unknown keys and has none, so it stays apart by the shared lock and the calls-side admission. On the host, install the
timer files before a configuration names them: a missing file is `_skipped_schedule_unknown`. `deploy` pins the image in
`/opt/deedkit/calls-backup/runner.json` once it exists and waits for the calls units as for the others.

Host install: `/opt/deedkit/calls-backup/runner.json` (root `0600`) from the example, recipient file, transfer key, known hosts,
`freshness.py` (a copy of `deploy/calendar-backup-freshness.py`), staging owned by 10001 mode `0700`, the four units. Undo:
`systemctl disable --now deedkit-calls-backup.timer deedkit-calls-backup-catchup.timer`, remove the calls timers from the
recordings configuration and then the unit files, the instance's line in the instances file, its restricted SSH command and
delivery key, and the new configurations. Revocation is a step: restoring earlier files does not undo new access. Protected
data stays.

### Calls state: freshness

On the backup server, one command away (`ssh root@backup-1 ...`; proofs are root `0600`), installed as
`/opt/deedkit-backup-r2/calls-backup-freshness.py` (root, `0755`):

```sh
python3 -I /opt/deedkit-backup-r2/calls-backup-freshness.py --verifier-directory /var/lib/deedkit-calls-backup-r2/verification --max-age-hours 36
```

Read-only. It follows `last-success.json` to `proof-<verification_id>.json` and prints one JSON line: `status` (`fresh`, `stale`,
`unknown`), `captured_at`, `age_hours` from that capture, and the verifier's `last_error`. Exit 0 fresh, 4 stale, 5 unknown; the
limit defaults to 36 hours, so one missed day shows. A rejected candidate leaves the old proof current and a retried old
snapshot keeps its capture age. No timer runs it, as for recordings. The catch-up's `status.json` check on the host is delivery
state, not a proof: it only decides whether the catch-up starts.

## Backup alerts (ANYM-807)

A failed, undelivered or unverified daily backup raises a Tiden issue within an hour, and `production.py status` prints
one line per backup. `deploy/deedkit-backup-health.timer` runs `deploy/deedkit-backup-health.service` hourly at :37 on
both hosts. The service runs the standard-library checker `services/messaging/messaging_service/backup_health.py`
(host copy `/opt/deedkit/backup-health/backup_health.py`) with `/etc/deedkit-backup-health/config.json`. Host install
and undo: `docs/operations/production.md`, "Backup alerts". On the production host each healthy `apply` installs the
release's copy and sets the config's `release_sha` to the release, so an issue names the deployed release.

- **Production host** (`side: producer`, the four runners):
  - `backup_failed.<profile>` when `status.json` reads `error`, or when one of the profile's units is `failed` at or
    after its `last_success_at`. A catch-up that repaired the day ends the episode; a skipped catch-up is no failure.
  - `backup_stale.<profile>` when `last_snapshot_at` is older than the limit, missing, unreadable or more than 5
    minutes ahead.
- **Backup server** (`side: verifier`, the four verifiers):
  - `backup_verify_failed.<profile>` when `last-failure.json` is newer than `last-success.json`, or when the verifier
    unit is `failed`.
  - `backup_unverified.<profile>` when the last verified backup's capture is older than the limit. Recordings and
    calls read `captured_at` from the proof. Messaging and calendar read the `backup_id` time, which is the job's
    creation time and which a resumed job keeps. That is conservative: the age can only read too large.
- **Receiver behind** (backup server only, component `backup`): `backup_receiver_behind` when the messaging or
  recordings verifier's newest failure is `restore_schema_failed` (its pinned helper refuses a well-formed bundle
  newer than itself; calendar's code of that name is a restored-schema mismatch and does not count), or, with
  `"follow": true` in the configuration, when the receiver update follow's `follow-status.json` in messaging's
  verifier directory is missing, unreadable, `refused`, older than 26 hours, or only `waiting` for 26 hours since it
  last read `current` or `switched` (a retry journal it cannot pass; the checker keeps that time in its own
  `follow.json`). See BACKUP_R2.md, Receiver update follow. `--print` then adds `backup receiver: following|BEHIND`. Incident 11-11: the follow was never enabled, the helper stayed at schema 67
  while production moved to 84, and two days of dailies failed verification under `restore_decryption_failed`.
- **Autodeploy halts** (production host only): `deploy_halted.<code>` while `/etc/deedkit/autodeploy.pause` names
  a halt code `deploy` wrote (`deploy_halted.other` for a code this copy does not know), component `deploy`. A
  hand-written pause raises nothing; removing the pause ends the episode. Only the code leaves the host
  (TELEMETRY.md, Autodeploy halts).
- **Limits**, measured from capture, are policy rather than every timeout's worst case: messaging 30 h, calendar 32 h,
  recordings 30 h, calls 30 h (36 h until 11-09, when a missed night would have shown only at 14:15 the next day;
  the calls freshness command keeps its own 36 h default). A slow verification inside its budgets can raise one
  `backup_unverified` event; resolve it.
- **Episodes**: one event per code per episode, and again every 24 h while it lasts, kept in
  `/var/lib/deedkit-backup-health/state.json`. A send that fails stays due for the next hour. The event carries only
  the code (TELEMETRY.md); details stay in the host's files and journal.
- **Status**: `production.py status` prints `backup <profile>: delivered|FAILED|STALE|UNKNOWN last capture <time>
  age=<h>h (checked <time>)` from `result.json`. When the checker has not run for 3 hours it prints
  `UNKNOWN (no recent check)`. A last line points to the verified side, on backup-1:
  `python3 -I /opt/deedkit/backup-health/backup_health.py --config /etc/deedkit-backup-health/config.json --print`.
- **Isolation**: the checker has no dependency on any backup or verifier unit, takes no lock and starts no container.
  It runs one `systemctl show` (10 s), reads files, and makes at most 8 posts under one 45 s deadline. Nothing in a
  backup, a verifier or a deploy waits on it.
- **Assumptions and limits**:
  - Both hosts' clocks are NTP-synced.
  - A failure cleared with `systemctl reset-failed` before the next check, with no `error` in `status.json`, is not
    reported.
  - Nothing reports a stopped checker except the `UNKNOWN (no recent check)` lines.
  - The Tiden sweep reads component `backup`. A new event reopens a resolved issue: the production drill on 11-08
    resolved `backup_failed.messaging` (`local-synthetic`) and then started a new episode, and the issue read
    `unresolved` again. So resolving an issue after the fix is safe, and a later failure shows again.
