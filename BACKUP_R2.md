# Private R2 backup destination (operator-only, opt-in)

This receiver sends the existing age-encrypted `stream_v2` transport to a
dedicated Cloudflare R2 Standard bucket. The source keeps its upload-only SSH
key; it receives no R2 credential or list/delete interface, and its backup key
cannot read. A separate cold-archive key can only store and read encrypted
originals by digest under `cold/` ([Cold archive](#cold-archive-of-originals)).
R2 credentials stay on the separate receiver. An optional root-only verifier on that receiver
holds the age recovery key and performs independent restores and verified-point
rotation. Normal scheduled operation requires no Mac or other operator computer.
The producer never receives that recovery key.

The [filesystem receiver](BACKUP_STREAMING.md) remains available. Installing the
module does not change an SSH forced command, switch a producer, enable a timer
or authorize production changes. Enable the server verifier explicitly after its
synthetic and operational enrollment checks below. Follow
[verified promotion](docs/operations/production.md) for an exact current main SHA
with successful required CI. Never install feature-branch source, a copied source
patch or an ad hoc application image overlay on a host.

## Account and bucket preparation

1. The owner signs into Cloudflare and activates R2 through **Storage & databases
   → R2 → Overview**, accepting the checkout and payment terms. This is
   usage-based billing; a domain transfer or paid website plan is not part of
   this setup. [Cloudflare activation instructions](https://developers.cloudflare.com/r2/get-started/).
2. Create one dedicated **Standard** bucket. Keep public access, the public
   development URL and custom domains disabled. Do not add CORS rules: this
   server-to-server backup route needs none. Record its jurisdiction and matching
   S3 endpoint privately.
3. In the R2 API token controls, create **Object Read & Write** access restricted
   to that bucket. Do not grant account administration or all-bucket access.
   Save its Access Key ID and Secret Access Key directly in a private receiver
   credential file. The secret is shown only once; do not put it in chat, shell
   arguments, Git, examples or CI artifacts. A jurisdictional bucket requires its
   corresponding endpoint, such as `https://<ACCOUNT_ID>.eu.r2.cloudflarestorage.com`
   for EU. [Cloudflare R2 authentication](https://developers.cloudflare.com/r2/api/tokens/).
4. Do not add lifecycle expiration or storage-class transition rules for committed
   backups, receipts or `cold/` copies. Cleanup of **incomplete multipart uploads** is allowed;
   it does not replace root-controlled verified-point rotation. Check that no
   existing broad bucket policy expires the protected object.

The bucket-scoped credential can access objects within that bucket. The
upload-only boundary is enforced by the receiver's restricted SSH account and
fixed command, not by giving the producer this credential. Root on the receiver
remains trusted. Keep receiver credentials out of producer recovery settings.

## Cost and capacity

Prices checked on 2026-10-16: Standard storage is **$0.015/GB-month**, with
10 GB-month free per account, shared with its other Standard use. The request
allowances are one million Class A and ten million Class B operations monthly;
excess requests are billed. Direct R2 egress is free. Storage billing averages
each day's peak, so temporary old-plus-new overlap counts even when brief.
For a generic 35 GB daily replacement, budget about 70 GB at the daily peak:
`(70 - 10) × $0.015 ≈ $0.90/month` for storage if the allowance is available.
Taxes, growth, request charges and other account use can increase the bill.
This is an estimate, not a spending cap. Infrequent Access has a 30-day minimum
and retrieval fees, making it a poor fit for daily replacement.
[Cloudflare pricing and billing units](https://developers.cloudflare.com/r2/pricing/).

One retained verified point still requires room in R2 for the previous point
and one candidate. Configure a conservative maximum wire size and a quota that
admits both. The receiver counts committed and unresolved physical objects,
allows at most two full objects, and refuses accumulation after an unresolved
attempt. A quota refusal never authorizes deletion of the only recovery point.
Application admission limits do not cap the Cloudflare account's bill or other
clients' writes.

## Receiver installation and private configuration

Use a reviewed wheel built from the exact CI-verified current main revision and
the [receiver-only SDK lock](services/messaging/requirements-backup-r2.lock) from
that same revision. Install into a dedicated Python 3.13 environment. Set
`REVIEWED_WHEEL` to the inspected wheel and `REVIEWED_SOURCE` to the verified
clean revision; check their provenance before these generic installation steps:

```sh
python3.13 -m venv /opt/deedkit-backup-r2/venv
/opt/deedkit-backup-r2/venv/bin/python -m pip install --no-deps "$REVIEWED_WHEEL"
/opt/deedkit-backup-r2/venv/bin/python -m pip install --require-hashes \
  -r "$REVIEWED_SOURCE/services/messaging/requirements-backup-r2.lock"
```

The wheel's `--no-deps` installation deliberately avoids installing messaging
provider dependencies on this receiver. The module needs its sibling
`messaging_service.backup_receiver` helpers; copying one Python file is not an
installation. The SDK is optional and is not added to ordinary application
dependencies or images. Importing the application does not resolve AWS
credentials or connect to R2.

The upload receive process has no need for a messaging DSN, provider session,
original file tree, Docker socket or age private key. A host Python installation
and the receiver's explicit SDK dependencies suffice for delivery. The separate
root verifier below uses Docker and a root-only recovery key; the restricted
upload process cannot access them. Do not activate the application or collectors
to install either tool. Inspect wheel/sdist contents and test the installed wheel
outside the checkout before host enrollment.

Copy [the generic configuration](deploy/backup-r2.example.json) to a private
operator path and replace every deployment-specific value. The endpoint must be
the account's explicit HTTPS R2 S3 endpoint; the client uses region `auto`,
signature v4 and explicit credentials. It does not fall back to ambient AWS
profiles or instance metadata. The credential JSON contains only these keys:

```json
{
  "access_key_id": "REPLACE_WITH_BUCKET_SCOPED_ACCESS_KEY_ID",
  "secret_access_key": "REPLACE_WITH_SECRET_ACCESS_KEY"
}
```

This is a shape example, not a usable credential. Files must be private, regular,
single-link and owned by their process user or root; symlink paths are refused.
Use mode `0600` for files and `0700` for private state directories. The receive
process uses its own private config and credential file, owned by the restricted
upload user. Root maintenance uses separate **root-owned** config and credential
copies: root does not accept an upload-owned configuration or credential. The
operator config must select the same endpoint, bucket, prefix and shared upload
state directory; only its `credentials_file` path changes to the root-owned copy.
The private upload-state leaf may belong to the upload user. Keep its ancestor
directories, root control and proof paths root-owned without group/other write
access. Control and proof paths must be outside upload state. Shared temporary
directories are unsuitable. Do not weaken these checks to fit a deployment.

Before root maintenance, let the first receive initialize `.receiver.lock` in
the shared upload-state directory, or provision that regular single-link file
as the upload user with mode `0600`. Root maintenance refuses a missing lock in
upload-owned state (`uploader_lock_initialization_required`) and never creates
a root-owned lock that would prevent later uploads. Preserve the existing lock;
replacing it while a process holds it would break shared exclusion.

The example uses 40 GiB/object, 80 GiB/total, two objects and 64 MiB parts. These
are explicit example limits, not measured deployment settings. Size the receiver
deadline, producer `timeout_seconds` and scheduler deadline together from
end-to-end capture, encryption, hashing, upload and full cloud readback time.
A receive deadline begins before the first data frame. Preserve a finite timeout
and enough RAM for the bounded part buffer; the receiver does not stage a
complete ciphertext locally.
Do not mount R2 as a POSIX filesystem: upload durability uses the object API,
receipts and journal, not filesystem rename assumptions.

Configuration version is `v: 1`; unsupported/duplicate fields fail closed.
Optional defaults are 64 GiB `max_bytes`, 128 GiB `quota_bytes`, two
`max_objects`, 64 MiB `part_bytes` and 7200 `timeout_seconds`. `max_objects` must
be exactly two. Part sizes may be 5–64 MiB; the object bound must fit both the
10,000-part limit and the backend's maximum. Deadlines may be 60–21600 seconds.
Set explicit values appropriate to the measured deployment rather than relying
on defaults. This implementation accepts the default and EU R2 endpoints.

Optional `upload_concurrency` (whole number 1-4, default 1) sets how many parts
upload to R2 at once while `receive` keeps reading the stream (ANYM-628). At 1
each part uploads inline before the next is read, as in earlier receivers. Above
1 at most that many parts upload, one more waits, and the reader blocks only at
that bound, so part memory stays within (`upload_concurrency` + 2) ×
`part_bytes` plus one 1 MiB frame: 320 MiB at 3 with 64 MiB parts. Completion
still lists every part in order after all uploads finished; a failed part,
stream error, deadline or stop joins every running upload before the abort, and
the attempt journal keeps its rules. After the deadline no part starts another
attempt; a part request still running 300 seconds after the stop ends the
receiver process, and its `uploading` journal is reconciled by the same ID. The example sets 3. Undo: set 1 for serial uploads. Remove the key
before installing an older receiver: an older parser refuses unknown keys.

## SSH boundary and producer enrollment

Use a dedicated upload key with a root-owned SSH home and `authorized_keys`.
Pin the receiver host key through an already trusted administration route. The
fixed forced command invokes only `receive`, for example:

```text
restrict,from="SOURCE_ADDRESS",command="/opt/deedkit-backup-r2/venv/bin/python -m messaging_service.backup_r2_receiver --config /etc/deedkit-backup-r2/receive.json receive" ssh-ed25519 REPLACE_WITH_UPLOAD_PUBLIC_KEY
```

The addresses and key above are placeholders. Preserve restrictions against
shell, SFTP, forwarding and agent access. The receiver never executes or selects
maintenance from `SSH_ORIGINAL_COMMAND`; stdin cannot choose a control/proof path.
Only the configured module invocation is run. Inspect the actual key restrictions
and file ownership before changing the existing upload route.

The producer keeps its existing host/user/key/known-hosts transfer configuration.
Messaging uses `delivery_mode: "stream_v2"`; this backend does not accept the `staged_v1` wire.
The calendar runner keeps `delivery_mode: "staged_v1"` in its `runner.json` (its only mode) and sends
its staged bundle over the same v2 wire (ANYM-607; BACKUP.md, Family calendar).
No R2 key or endpoint is added to the producer. Do not switch an in-flight job
without reconciling its journal and exact prior destination: retrying a stale
capture is not taking a fresh pre-migration snapshot.

Before enrollment, use a separate synthetic prefix and configuration to deliver
an age-encrypted synthetic fixture through the real forced SSH route, download
it, compare its complete SHA256/size and decrypt/restore it in quarantine.
Exercise duplicate-ID delivery without producing a second logical backup. Use
no real accounts, sessions or production database in this synthetic probe.
Remove only its exact owned test objects/state after inspection; never run a
bucket-wide delete. Keep its evidence separate from actual backup acceptance.

## Commit, download and independent restore

The receiver accepts the same bounded v2 framing as the existing runner. It
uploads bounded multipart parts, but completes the multipart object only after
validating age framing, input EOF, size/hash and the producer's final encoder
confirmation. R2 supports multipart uploads for large objects; parts except the
last must satisfy the service's minimum size.
[Cloudflare upload documentation](https://developers.cloudflare.com/r2/objects/upload-objects/).

Each attempt has a random immutable physical key under
`<prefix>/objects/<backup-id>-<token>.tar.age`. A logical receipt at
`<prefix>/receipts/<backup-id>.json` binds that key to ciphertext size/SHA256 and
snapshot manifest SHA256. Its conditional `If-None-Match: *` publication cannot
replace a committed ID. A matching logical retry returns the committed receipt;
a conflicting ID fails. Multipart ETags are never treated as full-file SHA256.
Atomic conditional publication is an R2 API contract;
negative reads do not establish that an earlier unknown write cannot still
finish. [Cloudflare S3 compatibility](https://developers.cloudflare.com/r2/api/s3/api/).

For a manual drill or one-time offline bootstrap, download by logical ID into a
**new** private output file. Scheduled server verification uses the direct
streaming path below instead of a complete ciphertext spool:

```sh
/opt/deedkit-backup-r2/venv/bin/python -m messaging_service.backup_r2_receiver \
  --config /etc/deedkit-backup-r2/operator.json download \
  --id BACKUP_ID --output /PRIVATE_NEW_DIRECTORY/candidate.tar.age
```

Download verifies the entire ciphertext's size and SHA256 before atomic output
publication. For an offline drill, securely transfer that ciphertext to the
isolated restore machine and verify the complete hash there again, or use
separately authorized private operator download configuration there. This manual
path remains available for recovery; it is not a daily dependency of the server
verifier. Never give the producer download authority or assume that HEAD/ETag or
upload success proves recoverability.

Follow the [backup restore drill](BACKUP.md#restore-drill) with an explicitly
sufficient decryption bound, matching PostgreSQL tools/runtime and enough private
disk. Verify authenticated decryption, bundle integrity, restored database/table
inventory, original hashes and cold recovery objects. Quarantine restored
collectors, sessions, keys and outbound work; do not start a provider client.
Record the actual schema, backup ID/size/hash/manifest hash, verification ID and
timezone-aware verification time in the private proof described in
[the independent proof contract](BACKUP_STREAMING.md#retention). All seven checks
must reflect the actual independent restore. An upload receipt, successful unit
test or browser subscription checkout is not this proof.

## Automated independent restore on the receiver

`messaging_service.backup_r2_verifier` is an opt-in root coordinator on the
independent receiver. It uses the root operator R2 configuration and a recovery
key stored there as a root-owned, single-link regular `0600` file outside the
upload subtree. Keep its private configuration, working directory, proofs,
status and protected marker under trusted root-owned ancestry. The producer
retains only its existing forced-command upload key. A backup upload cannot
select the verifier's command, recovery key, helper image or proof path.

This deliberately changes the earlier manual/offline-key operation: the receiver
can now decrypt backups without an operator computer. Compromising root on that
receiver can expose the recovery key and backup plaintext, and root already
holds its bucket credentials. The restricted upload account receives none of
this authority. Keep an independent offline recovery-key copy for loss of the
receiver; the daily job does not depend on that copy or a Mac being online.

Copy [the verifier configuration](deploy/backup-r2-verifier.example.json) to a
private root-owned `0600` file. Its `receiver_config_file` references the root
operator config, not the upload user's config. `directory` is separate from
upload state and root proof/control paths are separate from the helper's writable
payload. `identity_file` points to the root-only age key. `helper_image` must be
an immutable image ID built from reviewed exact current main with successful CI;
`helper_revision` is that exact source revision. `postgres_image` is the official
PostgreSQL 18 digest pinned by the reviewed messaging Dockerfile. Replace the
example helper ID/revision; the placeholders are not runnable images. Build and
inspect these candidates before installing or enabling the service.

Run one coordinator invocation using the private config:

```sh
/opt/deedkit-backup-r2/venv/bin/python -m messaging_service.backup_r2_verifier \
  --config /etc/deedkit-backup-r2/verifier.json
```

The coordinator skips an already protected current ID. With no new committed
candidate it is idle; exactly one unprotected committed candidate may be
selected. Orphan objects, multipart uploads, unresolved attempts or ambiguous
candidates block new work. It streams the full cloud GET directly into an
isolated `backup_restore_worker` helper and hashes/counts the exact consumed
ciphertext, without staging a complete encrypted file on receiver disk.
A body read that breaks mid-stream (a connection reset or read timeout on a
multi-gigabyte object) resumes at the next byte with a ranged GET of the same
ETag, at most five times per object with 2-30 s backoff; the full SHA256 still
covers every byte. After that the run fails with `storage_unavailable`. A
deadline, a service stop or a failed write to the helper is never retried:
the signal handlers record the deadline or stop, and a first-priority botocore
`needs-retry` hook and a check after every cloud call re-raise it, so an SDK
request retry cannot swallow it and continue the run.

The helper receives the recovery key read-only and plaintext workspace access,
with no R2 credentials, producer DSN, delivery key, shared application volumes or
Docker socket. PostgreSQL and helper containers use an exact owned internal
network with no egress and no published host ports. Their images and resource
limits are explicit: the helper has 512 MiB and PostgreSQL 1 GiB (`shared_buffers`
and `maintenance_work_mem` 256 MB each), both capped at one CPU. The messaging
helper restores with two jobs (`pg_restore --jobs=2`); the calendar helper streams
its dump to `pg_restore` and keeps one. These container bounds still require host headroom; this is not application
startup or permission to disturb existing services on a 4 GiB receiver.

Successful verification requires authenticated age EOF and exact full cloud
ciphertext size/SHA256, bundle/manifest integrity, actual PostgreSQL restore,
table inventory and hashes, original file hashes, cold recovery objects and
quarantine. Database verification precedes quarantine changes. Record the actual
restored schema without running application initialization or migrations. Only
after all seven proof checks are true may the coordinator call initial `protect`
or exact-marker `rotate`. It never substitutes upload/HEAD success for restore.

**Binding sidecar (ANYM-641).** The restore's stream is the full read of the
candidate, so promotion does not repeat it. After the hash and the restore pass,
the coordinator writes `<proof file>.binding.json` next to the proof, in the
verifier's root-owned `directory` (`0600`, never in upload state, whose unknown
names block a run):

```json
{"v":1,"backup_id":"<id>","sha256":"<receipt sha256>","etag":"<ETag>","bytes":123,"verification_id":"<proof verification id>"}
```

`etag` and `bytes` come from the response of the GET that was hashed; a ranged
resume asks `If-Match` on that ETag, and an answer naming another one fails the run
with `stored_backup_corrupt`. The proof file and its checks do not change. `protect`
and `rotate` read the sidecar only after the proof passed every check, and use it
only when it names the proof's backup ID, verification ID and SHA256. Then one HEAD
must answer the sidecar's ETag and length, and the length must be the receipt's;
otherwise they refuse with `stored_backup_corrupt`, deleting nothing, and the marker
stays. A missing, malformed or non-matching sidecar, or one that could not be
written, takes the full GET as before. A sidecar stays with its proof.

Reads of the candidate's body per backup ID, counted by object key: two on a fresh
chain (the receiver's check after upload and the restore's stream), and three with
no sidecar. The receiver's check stays: the
[capability probe](docs/quality/backup-chain-2026-11-05.md) showed R2 accepts a
multipart completion with wrong or missing part checksums and returns no composite.

Install order: free, any order. An older receiver or verifier never reads the
sidecar and never lists that directory; a newer one with no sidecar reads in full.
Undo: `production.py deploy` does not reinstall the receiver venv, so reinstall the
previous reviewed wheel into `/opt/deedkit-backup-r2/venv` by
[Receiver installation](#receiver-installation-and-private-configuration). Sidecars
may stay: they are ignored, and no state changes.

Two wheels can carry one version, and pip then skips the second as already
installed, leaving the code in place. So in either direction, on a hand-installed
venv, install with `--force-reinstall` and compare what landed with the reviewed
revision; every line must match:

```sh
/opt/deedkit-backup-r2/venv/bin/python -m pip install --force-reinstall --no-deps "$REVIEWED_WHEEL"
for name in backup_r2_receiver backup_r2_verifier; do
  sha256sum "$REVIEWED_SOURCE/services/messaging/messaging_service/$name.py" \
    /opt/deedkit-backup-r2/venv/lib/python3.13/site-packages/messaging_service/$name.py
done
```

Plaintext originals, dump and restored database still need disk space. When work
and Docker share a filesystem, preflight reserves the selected ciphertext's
wire size plus PostgreSQL headroom and the free-space reserve. With a candidate
up to the example's 40 GiB bound, 8 GiB headroom and 2 GiB reserve, plan for up to
**50 GiB free**. Separate filesystems must each pass their respective work or
database requirement with reserve. These are planning bounds, not a filesystem
quota or a guarantee about future database growth.

**Scratch database on the local disk (ANYM-634).** By default the scratch
PostgreSQL keeps its data in an owned Docker volume, on Docker's data root. With
`postgres_data_directory` (verifier config, optional) it keeps it in a run
directory under that path instead: put it on the receiver's local disk, not on
network block storage. The path is absolute, a root-owned `0700` directory the
operator creates (`install -d -m 0700 -o root -g root <path>`), walked from `/`
through root-owned, non-writable ancestors (a symlink is refused), outside the
verifier `directory`, the upload state directory and `host_directory`. Both
verifier configs may name the same path: run directories carry the profile. Each
run records `<path>/deedkit-verify-<profile>-<run>-data` in `admission.json`
before it creates it (`0700`, owned by the image's `postgres` user, uid 999,
inside the root-only parent), bind-mounts it at `/var/lib/postgresql`, and
removes exactly that path on success and failure; after a SIGKILL the next
holder removes it from the record. The record holds the path, the run and the
data root's device and inode. A retry after its proof whose own record a crash
left (or an invalid record) clears it under the host lock, so a run directory
recorded before the key was removed or changed is still removed; with no record
or another run's valid record it does not wait for the host lock. Removal from a record refuses a path that is not the
record run's name directly in the data root it was admitted under (same device
and inode, root-private), or whose leaf is not a directory of root or uid 999 (a
symlink is never followed); such a path, like one it cannot remove, ends
`verifier_cleanup_unconfirmed` with nothing new created and the record kept. The disk preflight
checks the database share (headroom plus reserve) on that directory's
filesystem and the payload share on the working directory's (one shared
filesystem: their sum), and the reserve monitor watches both during the run. The
plaintext restored database then sits on the local disk instead of the Docker
volume: same host, root-only, removed after each run. The follow's self-test keeps
a Docker volume for its small synthetic fixture.

Install order: the verifier wheel that knows the key (installed by hand,
[Receiver installation](#receiver-installation-and-private-configuration); the
follow does not update it) and the helper with
`--jobs=2` (the pin step, [Two verifiers on one receiver](#two-verifiers-on-one-receiver)),
then the key in each verifier config, each with no upload or proof running. A run
journaled by an older verifier (Docker volume, no data-directory record) is
retried and cleaned by the new one. Undo, in this order: remove
`postgres_data_directory` from every verifier config, wait until no verifier
`active.json` exists and `host_directory/admission.json` is gone (a recorded
directory would be left for a holder that cannot read it), then install the
older wheel or helper. An older verifier refuses the key in its config and a
`directory` resource in `admission.json`.
Measure available disk and RAM alongside the host's other projects. On a small
receiver, leave memory for the host and existing applications; do not increase
helper/PostgreSQL limits or delete shared data to make admission pass.

The coordinator keeps root-owned `active.json`, `status.json`, `last-success.json`
and proof evidence outside the helper's writable payload. A failed run's
`status.json` (and `last-failure.json`, which later busy, idle or verified runs
keep) adds `diagnostic`: the exception class chain (cause/context, at most four)
with code frames as `[file, line, function]`, never messages, arguments or
locals. The service prints the same code and diagnostic as one JSON line to
stderr (the journal). Two facts make a run's stream and helper visible (ANYM-633).
`stream_resumes` counts the ranged-GET attempts the full cloud stream used, failed
ones included. It appears in a verified `status.json` and `last-success.json`, and
in a failure after the stream completed. It is absent when no stream completed in
this invocation: for example `storage_unavailable` after the last resume, or a
retry from its proof. `helper_state` is the run's own helper container as Docker
records it, read just before cleanup stops it: `status` (a Docker state word or
`unknown`), `exit_code` and `oom_killed`. It never holds the attach client's
return code. It appears on any failure while the helper exists: `running` means the
verifier failed while the helper still ran; `exited` gives the helper's own end.
Both reach the journal too, because later runs overwrite the files: the failure line
carries them, and a verified run prints `status`, `verification_id` and
`stream_resumes` to stdout. A failed `pg_restore` also adds `detail`: its first
`pg_restore: error:` line as one fixed phrase (the kind of a missing or existing schema
object, a COPY failure, a resource category) or `unclassified pg_restore error`,
never a name, message text or row value. The helper writes
it to `failure-detail.json` beside the unchanged `failure.json`. Before the restore
the helper creates the fixed roles the schema names (`RESTORE_ROLES`) as NOLOGIN in
the isolated cluster only;
`--no-acl` skips grants but not row-level security policies. A failed download,
decryption, restore, quarantine, promotion or cleanup remains a failed job.
Verification failure never authorizes discarding the previous point. If a
failure follows marker promotion, the newly verified point may already be
protected; inspect the durable phase before retrying. Preserve candidate, receipt,
proof, prior marker digest and journal for retry. After interruption, reconcile
the owned attempt before another candidate. Stop/remove only the exact labelled
helper, PostgreSQL container, network and volumes created by that attempt;
never prune shared Docker objects or another project's data. Private plaintext
and restore credentials must not remain in logs, Git or packaged artifacts.

## Scheduling and enrollment

The generic [oneshot service](deploy/deedkit-backup-r2-verifier.service) and
[timer](deploy/deedkit-backup-r2-verifier.timer) run the receiver coordinator as
root. They do not schedule source captures or deploy services. Install them only
after adapting paths and reviewing configuration and image provenance. The
timer waits 2 minutes after an invocation ends, plus up to 30 seconds of random
delay and 1 second of timer accuracy (`AccuracySec=1s`; the default would add up
to a minute), so a committed upload is picked up within about 2.5 minutes and a
transient verification failure is retried without an operator Mac.
An idle run (no candidate) creates nothing and holds the receiver lock only for
its inventory; an upload arriving in that moment is answered `receiver_busy`
before storage and retried by the producer after 60 seconds (ANYM-489).

A new run that meets an upload's receiver lock before it journals anything
retries the non-blocking lock every 15 seconds for at most `busy_wait_seconds`
(verifier config, optional, 0-900, default 300), holding no receiver or host lock
while it waits; the restore deadline pauses meanwhile. If the upload still holds
it, the run writes `status.json` as
`{"v":1,"status":"busy","code":"receiver_busy","checked_at":...}`, leaves
`last-failure.json` unchanged, prints that line and exits 0: the unit does not
fail. A run started while another invocation of the same profile holds its
verifier lock prints `{"v":1,"status":"busy","code":"verifier_busy"}`, writes no
status file (the holder owns it) and exits 0. A run that already journaled (a
retry in progress) or a promotion that meets the receiver lock still fails
with `receiver_busy`.

Install order: the verifier wheel that waits for the receiver lock goes in
together with both service files (`TimeoutStartSec=26400s`) and keeps them while
it is installed, whatever the timers say: its waits pause the deadline, so
21600 + 3600 + 900 seconds no longer fit the old 25500-second limit. Install the
2-minute timers only after the production host backup runner carries ANYM-489's
busy retry; until then the timers stay at 15 minutes.

Undo of the 2-minute timers alone: install the previous timer files
(`OnUnitInactiveSec=15min`, `RandomizedDelaySec=1min`, no `AccuracySec`) and run
`systemctl daemon-reload`; the service files stay. Undo of the wheel: complete
or let fail any running verification, remove `busy_wait_seconds` from the
verifier configs (an older verifier's parser refuses it), install the older
wheel, then the previous service files (`TimeoutStartSec=25500s`) and timers,
and run `systemctl daemon-reload`.
Systemd does not start a second copy of the same oneshot service while it runs;
the coordinator's durable state/locking remains necessary for manual invocations
and crash recovery. The 26400-second service start limit covers the configured
21600-second job deadline, the host lock's 3600-second wait
([Two verifiers on one receiver](#two-verifiers-on-one-receiver)), the receiver
lock's wait (at most 900 seconds) and a cleanup margin. Match these values if
changing the deadline or the waits; do not shorten
the service timeout below the actual restore budget plus the wait.
See the [systemd timer contract](https://github.com/systemd/systemd/blob/main/man/systemd.timer.xml)
for monotonic timing and active-unit behavior.

Before enabling the timer, run a server-native synthetic drill with a dedicated
synthetic prefix/config, real age encryption, the pinned helper/PostgreSQL images
and no real accounts or production data. Verify all seven checks, protect/rotate,
repeat invocation, failure status/retry and exact owned cleanup. Inspect network
isolation, mounts, memory/disk peaks and private file ownership. This drill proves
the synthetic server path; an actual compatible snapshot and its independent
restore remain separate enrollment/release evidence.

For an initial capacity-constrained migration, an operator computer may perform
the **one-time** restore of the selected cloud bootstrap point. Verify the full
R2 ciphertext and independent restore proof before cloud protection; only then
remove exact obsolete local archives under a separate reviewed operation. This
frees local capacity for future server restores. Preserve the old protected copy
until cloud acceptance, and preserve its marker/proof/journal. Normal subsequent
captures, server verification and rotation do not require that computer. An old
bootstrap point does not satisfy the fresh pre-migration snapshot gate.

After synthetic acceptance and actual enrollment, install the reviewed examples
under `/etc/systemd/system/`, then explicitly enable the timer:

```sh
systemctl daemon-reload
systemctl enable --now deedkit-backup-r2-verifier.timer
systemctl list-timers deedkit-backup-r2-verifier.timer
systemctl status deedkit-backup-r2-verifier.service
```

Inspect private coordinator status and the actual protected point after the
first scheduled run. Enabling a timer or seeing an active unit is not evidence
of a completed restore. Source snapshot freshness, delivery and verifier failure
status need operational monitoring; these unit examples do not send alerts or
establish a live RPO/RTO. Disable only this timer if enrollment fails; retain its
private evidence and reconcile its exact owned resources.

## Calendar verifier instance

The family calendar's encrypted bundle (ANYM-605) goes through the same verifier
code as a second instance with `profile: calendar` (ANYM-606). Like every project
on a shared receiver it has its own upload user, receiver config, state directory,
recovery key, R2 prefix (DeedKit: in messaging's bucket, with its token; BACKUP.md, "Automatic run
without a Mac") and protected marker:
add `"profile": "calendar"` to its receiver config and copy
[the calendar verifier configuration](deploy/calendar-backup-r2-verifier.example.json)
to `/etc/deedkit-calendar-backup-r2/verifier.json` (root-owned `0600`). A config
without `profile` is messaging's and behaves as before. The profile comes only from
these root configs; the verifier config, its receiver config, the retry journal,
the helper result, the bundle manifest and the proof must all name the same one,
and any mismatch fails `verifier_profile_mismatch` and protects nothing.

The isolated helper (same pinned image, internal network, scratch database
`deedkit_verify_restore_test`) passes a calendar bundle only when all seven
checks hold; each failure has its own code in `status.json`:

| Check | Fails with |
|---|---|
| `decryption`: authenticated age EOF | `restore_decryption_failed` |
| `bundle_integrity`: `dump_sha256` and every `state_files` hash | `restore_bundle_failed` |
| `database_restore`: `pg_restore --exit-on-error` (the fixed `fcs_*` roles first, NOLOGIN) | `restore_database_failed` |
| `schema_version`: restored `max(fcs.migrations.version)` equals the manifest's | `restore_schema_failed` |
| `table_inventory`: the capture's catalog manifest of the restored database equals `tables` | `restore_inventory_failed` |
| `vault_complete`: every enabled connection has its `<id>.enc` | `restore_vault_incomplete` |
| `vault_decrypts`: every token decrypts with the bundled key (Fernet) | `restore_vault_decrypt_failed` |

Decrypted tokens stay in the helper's memory and are never written or logged; a
token whose plaintext is not a JSON object is a warning, not a failure. The proof
names `profile: calendar` and copies the manifest's `vault_warnings` (labels only,
at most 32). `protect` and `rotate` accept on a calendar receiver config only a
calendar proof with exactly these checks, and on a messaging one only messaging's
seven; a union or the other set is refused. A failed check keeps the previous
protected point and its object.

Units: the [calendar service](deploy/deedkit-calendar-backup-r2-verifier.service) and
[timer](deploy/deedkit-calendar-backup-r2-verifier.timer) run the same module with
the calendar config and the messaging units' limits; no path is shared with the
messaging instance. Installing them on the receiver is ANYM-607. Before the
calendar timer runs, list both configs in the instances file
([Two verifiers on one receiver](#two-verifiers-on-one-receiver)), so their
restores take turns and their helper pins move together.

DeedKit's calendar project on the shared receiver (ANYM-607): upload user `deedkit-calendar-backup`
with its own `Match User` block and `AuthorizedKeysFile /etc/ssh/authorized_keys.d/deedkit-calendar-backup`
(root `0644`), whose one line is
`restrict,from="<producer tailnet address>",command="/opt/deedkit-backup-r2/venv/bin/python -I -m messaging_service.backup_r2_receiver --config /etc/deedkit-calendar-backup-r2/receive.json receive"`;
upload state `/srv/backups/deedkit-calendar/state/receive`; under `/etc/deedkit-calendar-backup-r2/` the
upload-owned `receive.json` and its credentials, the root `operator.json` and its credentials (both configs
`"profile": "calendar"`, messaging's bucket and endpoint, the prefix `deedkit-calendar/egor-20261029`;
the two credential files copy messaging's token), `control/`, `restore/identity.agekey` (its
own age recovery key) and `verifier.json`; proofs in `/var/lib/deedkit-calendar-backup-r2/verification`.
It shares messaging's venv, bucket and token, but no user, SSH or recovery key, config, state directory
or prefix.

Age of the last proof, messaging and calendar side by side: BACKUP.md, Family calendar, "Freshness at a
glance" (the receiver has no `jq`).

Undo: `systemctl disable --now deedkit-calendar-backup-r2-verifier.timer`. Its
evidence, the protected calendar point and the messaging instance stay as they are.

## Recordings verifier instance

The recordings archive's encrypted bundle (ANYM-714, ANYM-727) goes through the same verifier code as an instance
with `profile: recordings` (ANYM-728), with its own upload user, receiver config, state directory, recovery key, R2
prefix and protected marker, exactly as the calendar's (above). Add `"profile": "recordings"` to its receiver config
and copy [the recordings verifier configuration](deploy/recordings-backup-r2-verifier.example.json) to
`/etc/deedkit-recordings-backup-r2/verifier.json` (root-owned `0600`). The profile comes only from these root
configs; a mismatch anywhere fails `verifier_profile_mismatch` and protects nothing. A recordings failure never
fails or rotates the messaging or calendar instances, and the reverse.

The isolated helper reads the archive in place (no database is restored) and passes a bundle only when all six
checks hold; each failure has its own code in `status.json`:

| Check | Fails with |
|---|---|
| `decryption`: authenticated age EOF | `restore_decryption_failed` |
| `bundle_integrity`: exactly `manifest.json` and `state/archive.sqlite`, manifest fields, size and SHA-256 | `restore_bundle_failed` |
| `archive_integrity`: SQLite `integrity_check`, application ID, identity equals the manifest's | `restore_archive_failed` |
| `schema_version`: `user_version` 1-5 (a newer archive than the helper is refused) | `restore_schema_failed` |
| `identity`: one `archive_id` and one `incarnation` in `meta` | `restore_archive_failed` |
| `search_readback`: the full-text index answers a synthetic query, and for the newest records holding text (not skipped or awaiting the indexer) it has their row and finds one of their own words for that record | `restore_readback_failed` |

The proof names `profile: recordings`, the archive's identity (`archive_id`, `incarnation`, `sequence`,
`records`) and the bundle's `captured_at` (the snapshot's time); `protect` and `rotate` accept on a recordings receiver only that proof with exactly these checks.

Continuity (zero tolerance, no percentage). A healthy SQLite file can still be an emptied or re-created archive, so
the helper also writes `continuity.json` into the verifier's scratch: hashes only, namely `(ref, part, revision,
SHA-256 of the part text)` for every non-empty transcript and summary, `(ref, provider-ID hash)`, the tombstone
hashes and the identity. The host validates it before use: one provider hash per ref and one ref per hash, every
part's ref is a record, and the record count is the archive's. The verifier compares it with the baseline it keeps beside its proofs
(`<verifier directory>/continuity.json`, root `0600`, hashes only, written only after the protected point moved and
bound to the run whose proof was promoted; a crash between the two is resumed by the retry, and facts that are neither
pending nor adopted fail closed with `continuity_unresolved`):

| Refusal (status code) | When |
|---|---|
| `archive_identity_changed` | another `archive_id` (a fresh or re-initialized archive) |
| `archive_incarnation_lower`, `archive_sequence_lower` | a lower incarnation, or a lower highest journal sequence in the same one (a restore onto a volume has a higher incarnation) |
| `archive_content_lost` | a baseline `(ref, part)` is missing or empty, has a lower revision, or the same revision with other text |
| `archive_tombstone_dropped` | a baseline tombstone is missing (tombstones are append-only) |
| `archive_baseline_missing` | a protected point exists but its baseline file does not |

The only permitted loss is a baseline record whose provider-ID hash is a tombstone in the candidate that the
baseline did not have (ANYM-730 writes tombstones before it deletes; `tombstones(provider_hash)` with the
SHA-256 of `namespace NUL provider_id`). A refused candidate never replaces the protected point, and the baseline
stays. To accept a new or deliberately restored archive, the operator re-baselines with a reason, then the next
verification takes its candidate as the baseline and records the reason in `last-success.json`:

```sh
python -m messaging_service.backup_r2_verifier --rebaseline --config /etc/deedkit-recordings-backup-r2/verifier.json \
  --reason "owner re-initialized the archive on 2026-11-10"
```

**Owner-requested deletion (ANYM-730).** `deedkit-recordings --delete` (services/recordings/README.md) removes the text from the live
archive, writes tombstones and a post-deletion snapshot, and raises the archive `incarnation` by one. A tombstone authorizes
only a record that is **gone** from the candidate: facts in which a provider hash is both a record and a tombstone are invalid
(`invalid_continuity`), and the judge still checks every retained record's parts. The operator procedure, in order:
1. Stop the recordings producer timers and wait until the recordings verifier is idle (`status.json` `idle` or `verified`, no
   `active.json`): no bundle is then pending, so none can carry the deleted text into the protected point.
2. Run the deletion with `--yes --snapshot-to <path>`; read the receipt's `incarnation`.
3. On `backup-1`: `python -m messaging_service.backup_r2_verifier --revoke-below <incarnation> --config
   /etc/deedkit-recordings-backup-r2/verifier.json`. It writes `deletion-floor.json` (root `0600`, only raises). From then on a
   bundle of an older incarnation is refused `archive_incarnation_lower` at verification and again at promotion (also a run whose proof
   was already ready), even under a re-baseline. A refused pending bundle leaves its journal like any refusal; moving it aside is
   an operator step under the evidence rules above (a card candidate: a verifier command to discard a revoked journal).
4. Start the producer timers. The next verified bundle (post-deletion incarnation, the tombstones in its facts) rotates the
   protected point and the old object leaves the backup server and the R2 prefix at that rotation (one protected point plus room
   for one candidate); the verifier's proof shows the new incarnation and the lower record count.

Scratch. The verifier decrypts into `payload-<run>` (0700, root) in its directory; for this profile it holds the
archive's plaintext, including other people's speech, for the verification only. It is removed after success,
after a failure, and at the start of any retry or restart (`status.json` says `cleanup_complete`). Nothing else
holds the plaintext (docs/DATA-POLICY.md).

The recordings instance still starts the throwaway PostgreSQL container and network of every instance (unused: the
helper reads the archive in place), and the follow's fixture container is not read-only; both are shared helper code
and unchanged here.

Helper updates. The follow and the pin step self-test the recordings profile on a synthetic archive of the image
under test, together with the other profiles; a helper that cannot read the recordings bundle holds the shared pin
move with the fixed code `recordings_helper_failed` and nothing else changes. List the recordings config in the
instances file ([Two verifiers on one receiver](#two-verifiers-on-one-receiver)) before its timer runs.

DeedKit's recordings project on the shared receiver (ANYM-731): upload user `deedkit-recordings-backup` with its own
`Match User` block and `AuthorizedKeysFile /etc/ssh/authorized_keys.d/deedkit-recordings-backup` (root `0644`), whose one line is
`restrict,from="<producer tailnet address>",command="/opt/deedkit-backup-r2/venv/bin/python -I -m messaging_service.backup_r2_receiver --config /etc/deedkit-recordings-backup-r2/receive.json receive"`;
upload state `/srv/backups/deedkit-recordings/state/receive`; under `/etc/deedkit-recordings-backup-r2/` the upload-owned
`receive.json` and its credentials, the root `operator.json` and its credentials (both configs `"profile": "recordings"`,
messaging's bucket and endpoint, the prefix `deedkit-recordings/egor-<date>`; the two credential files copy messaging's token),
`control/`, `restore/identity.agekey` (its own age recovery key, never copied to the producer) and `verifier.json`; proofs and
the continuity baseline in `/var/lib/deedkit-recordings-backup-r2/verification`. It shares messaging's venv, bucket and token, but
no user, SSH or recovery key, config, state directory or prefix. The ordered installation, its read-backs and undo are in
[the activation plan](docs/operations/recordings-archive-activation.md).

Units: [service](deploy/deedkit-recordings-backup-r2-verifier.service) and
[timer](deploy/deedkit-recordings-backup-r2-verifier.timer). Installing them, the first protected point and the
restore drill are ANYM-731. Undo: `systemctl disable --now deedkit-recordings-backup-r2-verifier.timer`.

## Calls verifier instance

The calls state's encrypted bundle (ANYM-778, BACKUP.md "Calls state") goes through the same verifier code as an instance
with `profile: calls` (ANYM-781), with its own upload user, receiver config, state directory, recovery key, R2 prefix and
protected marker, exactly as the recordings instance. The profile comes only from the root configs; a mismatch anywhere fails
`verifier_profile_mismatch` and protects nothing. A calls failure never fails or rotates another instance, and the reverse.

The contract (`CALLS_CHECKS`, `CALLS_SCHEMA_VERSION` in backup_r2_receiver.py). The manifest's `schema_version` is the bundle
format, 1, not SQLite's `user_version`, which the calls database leaves at 0. The helper's result is exactly:

```json
{"v":1,"status":"verified","profile":"calls","schema_version":1,"manifest_sha256":"<hex>","captured_at":"<instant>",
 "checks":{"integrity":"ok","row_counts":"ok","row_digests":"ok"},"tables":{"<table>":{"rows":1,"sha256":"<hex>"}}}
```

`tables` holds the name, row count and digest of each table, never row content. `captured_at` is when the producer's copy
began, as the verified manifest inside the bundle says, not the delivery or verification time: an old snapshot delivered late
is old. The helper also copies the manifest's bytes to `calls-manifest.json` in the scratch. `make_proof` holds that copy only
when its SHA-256 is the receipt's `snapshot_sha256`, and copies `captured_at` and `tables` into the proof only when they equal
the copy's; a time more than 5 minutes ahead is refused. `protect` and `rotate` accept on a calls receiver only that proof, and
another profile's receiver refuses it. The proof file is root `0600` in the verifier directory.

The isolated helper (no network, read-only inputs, the existing limits) decrypts the bundle and opens the snapshot read-only and
immutable, so it writes nothing beside it. No database is restored:

| Check | Fails with |
|---|---|
| decryption: authenticated age EOF | `restore_decryption_failed` |
| exactly `manifest.json` then `state/voice.sqlite3`, manifest fields, the manifest's hash is the receipt's, file size and SHA-256 | `restore_mismatch` |
| `integrity`: SQLite `PRAGMA integrity_check` is `ok`; `briefs`, `calls` and `voice_events` exist | `restore_mismatch` |
| `row_counts`, `row_digests`: every table's count and order-free digest, recomputed, equal the manifest's, and no table is added or removed | `restore_mismatch` |
| the bundle names another profile | `verifier_profile_mismatch` |

A refused candidate never replaces the protected point, and the previous proof stays the one `last-success.json` names. The
recordings continuity checks do not apply. Like every instance's, a refused candidate keeps its retry journal and its object, so
its retries keep failing, the receiver refuses the next delivery (`receiver_quota`) and the last proof's age keeps growing. The
way past it is one command, on this instance only, with the receipt's backup ID from `active.json`:

```sh
python -m messaging_service.backup_r2_verifier --discard-refused <backup id> --config /etc/deedkit-calls-backup-r2/verifier.json
```

It holds the verifier and receiver locks, or fails `verifier_busy`/`receiver_busy` having changed nothing. It refuses with
`discard_not_refused` unless the journal is that candidate's and still restoring, its prior marker digest is the current marker's,
the latest status is that same run's `restore_mismatch` with cleanup completed, and its upload is committed; and with
`discard_protected` when the marker names that ID. It writes `discarded-<run>.json` in the verifier directory (root, the journal
and the failure's code and time), then removes the journal's exact object key, and the receipt and attempt only while they are still
that object's: a retransmission under the same ID keeps its own and stays an ordinary candidate. It reads back that they are gone
(else `discard_unconfirmed`) and removes the journal last. A stop at any step is resumed by the same command from that record;
meanwhile a retry only fails. With no journal left there is nothing to discard, so repeating a finished discard refuses and touches no
later upload. The protected point is not touched, and the ciphertext of the discarded candidate is gone: copy it first if it must be
examined. The next run reads `idle` and the next delivery goes in. This is the exception to keeping a failed candidate for retry: a
`restore_mismatch` cannot pass on retry.
Other profiles have no such command (a card candidate).

Scratch. The verifier decrypts into `payload-<run>` (0700, root) in its directory; for this profile it holds the calls database's
plaintext for the verification only, and is removed like the recordings scratch above.

Helper updates. The follow and the pin step self-test the calls profile on a synthetic database made by the image under test; a
helper that cannot read the calls bundle holds the shared pin move with the fixed code `calls_helper_failed`. The pinned backup
image and the receiver wheel must carry this code before any configuration names `calls`, and the calls config must be in the
instances file ([Two verifiers on one receiver](#two-verifiers-on-one-receiver)) before its timer runs.

Examples: [receiver](deploy/calls-backup-r2-receive.example.json), [operator](deploy/calls-backup-r2-operator.example.json) and
[verifier](deploy/calls-backup-r2-verifier.example.json) configurations under `/etc/deedkit-calls-backup-r2/` (root `0600`, the
receiver's owned by its upload user), with the calls line in [the instances file](deploy/backup-r2-instances.example.json). Units:
[service](deploy/deedkit-calls-backup-r2-verifier.service) and [timer](deploy/deedkit-calls-backup-r2-verifier.timer).
Installing them is ANYM-782. Undo: `systemctl disable --now deedkit-calls-backup-r2-verifier.timer`.

## Two verifiers on one receiver

Both instances (ANYM-609) run on one host. Each restore can start a 1 GiB
scratch PostgreSQL and a 512 MiB helper and checks free disk on its own, so
they take turns, and their helper pins move only together.

**Host directory.** Every verifier config shares `host_directory` (optional,
default `/var/lib/deedkit-backup-verify`; root `0700`, created on first use
under a trusted parent). It holds the host lock `host.lock`, the holder's
`admission.json` and the pin step's `pins-switch.json`/`pins-previous.json`.
The lock is not in the world-writable `/run/lock`: every operator path is
walked from `/` through root-owned, non-writable ancestors.

**One heavy restore at a time.** Before a run creates any scratch container,
network or volume (and before it journals a new run), it takes the host lock.
It waits at most `verify_wait_seconds` (optional, default 3600, at most 21600),
then fails `verifier_host_busy` with nothing created and its journal unchanged;
the timer tries again. The run's deadline pauses while it waits, so the restore
keeps its whole budget; a service stop still ends the wait. Free disk is checked
after the wait. Under the lock the holder:

1. reads a previous `admission.json`, removes each resource it names by exact
   name and owner label, and confirms it gone. A holder killed by SIGKILL
   released the lock, but its containers may still run. When it cannot confirm
   them gone, the new holder fails `verifier_cleanup_unconfirmed`, creates
   nothing and keeps the record;
2. writes its own record (profile, run, the exact name of every resource it
   will create, for a messaging retry also its names from before ANYM-609, and
   with `postgres_data_directory` its run directory's exact path) before
   creating any;
3. removes its resources after success or failure and then its record.

Scratch names carry the profile: `deedkit-verify-<profile>-<run>-helper`,
`-postgres`, `-data` and `-net`. A messaging retry journaled before ANYM-609
also removes its old `deedkit-verify-<run>-*` names. The scratch database keeps
its name `deedkit_verify_restore_test` inside the profile's own container: the
pinned helper checks that name.

**Instances file.** `/etc/deedkit-backup-r2/instances.json` (root `0600`,
[example](deploy/backup-r2-instances.example.json)) lists every verifier config
on the receiver, messaging's first. The configs must have separate directories
and one `host_directory`.

**Pin step.** One run moves every listed config to one helper pair, or none:

```sh
/opt/deedkit-backup-r2/venv/bin/python -m messaging_service.backup_r2_verifier \
  --update-pins --helper-image sha256:<image ID> --helper-revision <40-hex commit>
```

It takes every instance's verifier lock (`verifier_busy` while one runs),
refuses while any instance has a retry journal (`verification_pending`),
preflights the pair for each config, then self-tests it under the host lock on
each profile's synthetic bundle (messaging's and a calendar bundle with an
enabled connection, its token and a disabled one), made and encrypted by the
image under test. Then it journals every config's old pair in
`pins-switch.json`, replaces each config atomically with only its two pins
changed, writes the old pairs to `pins-previous.json` and removes the journal.
Removing the journal is the commit point: a failure before it puts every config
back, nothing after it rolls back. After a stop or crash between two writes the
journal stays, and the first follow, pin step or verifier of a listed instance
that runs puts every config back on its old pair before any listed instance uses
a pin (a verifier that cannot fails `verifier_pins_unfinished`). A verifier the
journal does not list leaves it alone: its writer may still be running. It prints
`{"v":1,"status":"pinned","helper_revision":...}`, or the safe code on stderr
and exit 1.

Undo: run the pin step again with the previous pair (it self-tests it again):

```sh
jq -c .pins /var/lib/deedkit-backup-verify/pins-previous.json
```

With the instances file, the [update follow](#receiver-update-follow) is this
step: it holds every listed instance's lock, self-tests the candidate on
messaging's and every other profile's bundle, and moves all configs together.
A listed instance on another pair (newly listed, or pinned by hand) joins
messaging's pair once that pair passes its profile's self-test. `revert` moves
them all back to the kept pair, after the kept pair passes every other
profile's self-test (a helper older than 115a55d3 refuses a calendar bundle, so
such a revert changes nothing). Without the file the follow moves messaging's
config alone, as before.

## Receiver update follow

The verifier's pinned helper (`helper_image`, `helper_revision` in
`verifier.json`) follows main without a hand step (ANYM-597). The
[oneshot service](deploy/deedkit-backup-r2-follow.service) and its
[timer](deploy/deedkit-backup-r2-follow.timer) run
`python -m messaging_service.backup_r2_follow --config /etc/deedkit-backup-r2/verifier.json follow`
as root, an hour after the previous run ends. Each run:

1. takes the verifier's lock, so it never runs while a verification runs, and
   stops (`verification_pending`) while a verification retry journal
   (`active.json`) pins the current pair. A messaging or recordings run that
   the helper refused for the bundle's newer schema (`restore_schema_failed`)
   keeps no retry journal once its cleanup completes, so the follow can move
   the pair (incident 11-11: the journal and the follow waited on each other).
   Its `last-failure.json` names the candidate (`backup_id`) and the helper
   (`helper_revision`); until the pins move, a run for that candidate fails
   with the same code before any download. A verifier from before this rule
   keeps that journal, so the follow can still stop behind one until it has
   installed a release with the rule. If `follow-status.json` reads
   `verification_pending` while `last-failure.json` reads
   `restore_schema_failed` and `active.json` reads phase `restoring`, then
   with no verifier or follow running (`systemctl is-active` of both
   services) rename `active.json` to `active.json.held-<date>` and start
   `deedkit-backup-r2-follow.service` once. That is the incident 11-11 step:
   the journal holds no proof, and the next verification journals anew on
   the new pins. Undo, before the next verifier run: rename it back;
2. reads main's head with `git ls-remote` (no API quota) and fetches its
   history treeless into `follow-main.git` in the verifier directory; it moves
   only to a descendant of the pinned revision, never to an older commit
   (`follow_not_forward`);
3. verifies the head's `ghcr.io/gosync-inc/deedkit-backup` attestation with the
   pinned tokenless verifier `/usr/local/libexec/deedkit/attest-verify` (the one
   `production.py` runs, empty environment), pulls that image by digest and runs
   the verifier's own preflight: image ID equal to the attested digest the
   daemon uses as ID (the config digest; the manifest digest with the containerd
   image store, `docker info` driver-type `io.containerd.snapshotter.v1`; a pull
   the daemon does not list under it is `helper_pull_failed`), the source and
   revision labels, no unexpected volume;
   A pull needs the verifier's `reserve_bytes` plus 4 GiB free on the Docker
   data root (`follow_disk_capacity`); an image the follow pulled is recorded in
   `follow-candidate.json` first and removed by exact ID when it is refused or
   its run was interrupted, unless it is the installed or the kept pair's.
   While such an image cannot be removed (a container outside the follow uses
   it, or the Docker daemon does not answer), its record stays and no new
   candidate starts (`follow_candidate_unresolved`);
4. reads the image's `backup.SCHEMAS` in a networkless, read-only container and
   self-tests it: the image makes a synthetic PG18 bundle, encrypts it with
   `age` to a throwaway ed25519 identity, and the verifier's isolated restore
   runs it with that image as the helper. The proven schema must equal the
   image's last one. The receiver's identity is never mounted. Every self-test
   container is named and labelled before it exists, so a hung or interrupted
   one is stopped and removed by exact name, first thing in every run and in
   `revert`;
5. journals the switch (`follow-switch.json`: from, to, the image it drops),
   replaces `verifier.json` (and every config the instances file lists, through
   the pin step's journal) atomically with only the two pins changed, then
   writes the kept pair (`follow-previous.json`) and the proven installed pair
   (`follow-current.json`), drops the image of the pair before the kept one
   (by exact ID, never a prune) and removes the journal. The next run or
   `revert` first finishes or drops an interrupted switch, so the kept pair
   survives a crash at any step. The verifier reloads `verifier.json` under the
   same lock, so a verification started before a switch never journals the old
   pair;
6. publishes `capabilities.json` for the proven installed pair. It writes only
   its own file in `/var/lib/deedkit-backup-r2/published/` (root, mode 0755,
   created if missing, its parent `/var/lib/deedkit-backup-r2` too), refuses to replace a file that is not a publication or
   to share the directory with another file, and refuses a mount point.

Anything unproven keeps the current pair. The run records `follow-status.json`
(`current`, `switched`, `waiting` or `refused`, with a safe code and the
exception chain without messages) and prints the code to the journal. A wait
(main or GHCR unreachable, the head's image not published yet, a verification
running) exits 0; a refusal exits 1. A crash before the switch leaves the old
config; a crash after it leaves a stale publication (`capabilities_unavailable`)
until the next run proves and publishes the installed pair. A pair installed
before `backup.SCHEMAS` existed cannot be proven: no publication until the
follow moves to a newer one. The receiver's code moves with the pins once its
venv is a release link ([below](#the-receivers-code)); a hand-installed venv
keeps its code, and a schema beyond its `backup_r2_verifier.SCHEMAS` fails the
self-test and keeps the old pair until the venv is updated by hand.

Requirements: `git`, `ssh-keygen`, the pinned `attest-verify` build (SHA-256 in
`tools/attest-verify/attest-verify.linux-amd64.sha256`) and HTTPS to github.com
and ghcr.io. Install and enable:

```sh
systemctl daemon-reload
systemctl enable --now deedkit-backup-r2-follow.timer
systemctl status deedkit-backup-r2-follow.service
```

Undo: disable the timer first (`systemctl disable --now
deedkit-backup-r2-follow.timer`; otherwise the next run moves forward again),
then switch back to the kept pair:

```sh
/opt/deedkit-backup-r2/venv/bin/python -m messaging_service.backup_r2_follow --config /etc/deedkit-backup-r2/verifier.json revert
```

`revert` rewrites the two pins from `follow-previous.json` (the replaced pair
becomes the kept one), points `venv` back to the kept pair's release when it
names one (the other profiles' self-tests then run by that release's code), and
republishes it when it was proven. A kept pair from before the release link
leaves the code where it is. A corrupt `follow-main.git` reads as
`main_unreachable`; remove that directory and the next run fetches it again.

### The receiver's code

The receiver's code (receive, `capabilities`, both verifiers and the follow
itself) moves with the pins once `/opt/deedkit-backup-r2/venv` is a symlink to
a release, `releases/<revision>` (a venv), in the same directory. While `venv`
is a directory (a hand install) only the pins follow. With the link, the
follow takes a candidate when the pins or the linked release lag main's head
(a pin step can move the pins alone), and a candidate (step 3 above) also:

- moves only forward from the linked release (`follow_not_forward`);
- stages `releases/<head>` in `releases/.stage-<run>` (1 GiB free on
  `/opt/deedkit-backup-r2` first, `follow_disk_capacity`): a copy of the linked
  release without the wheel's `messaging_service`, `anymsg` and their record,
  plus the attested image's `/app/messaging_service`, copied out of a created,
  never started, networkless container (named and labelled before it exists,
  removed by exact name). The package, its root included, may hold only
  directories and regular files without set-ID bits (`verifier_code_invalid`);
  they become 0755/0644. The copy keeps the linked release's dependencies:
  every pin of the image's `/app/requirements-backup-r2.lock` (the commit's
  receiver lock, read as a regular file of at most 1 MiB, never through a link)
  must be installed at that version, else `verifier_dependencies_changed`. The
  lock may hold only `name==version` pins, their `--hash=sha256:` lines and
  comments, each name once; a distribution installed twice or without a
  readable record is refused too. A changed dependency needs a hand-installed
  release (below). The stage binds the release (its `.lease` and
  `deedkit-release.pth`, below) and fsyncs it file by file before it is
  renamed into place;
- runs every self-test (each listed profile's) by the staged code itself:
  `releases/<head>/bin/python -I -B -m messaging_service.backup_r2_follow self-test`
  with one JSON request on stdin, under the follow's locks and host admission,
  with its own deadline ending before the follow's. The child gets SIGKILL when
  the follow dies (`PR_SET_PDEATHSIG`), so it never outlives the locks; the next
  holder confirms its recorded resources gone. The child first loads receive's
  own imports (`boto3`, `botocore.config`, `backup_r2_receiver`). A failed or
  malformed answer is `staged_self_test_failed`; the child's own line goes to
  the journal.

A bound release's `deedkit-release.pth` runs at every start of its
interpreter, before any DeedKit import, for every verb (receive, cold copies
and downloads, `capabilities`, both verifiers, the follow): the process imports
from the release `venv` resolved to at that moment and holds a shared `flock`
on that release's `.lease` until it exits. A later switch therefore never
changes what a running process imports, and a release goes only when its lease
can be taken exclusively; a held one stays for a later run. The follow uses
only bound releases (`verifier_code_unbound`).

The switch records name each pair's release (`code`). Before the pins move the
follow writes `code-switch.json` in the shared host directory, naming its own
verifier directory (the one holding its switch journal). While the marker
exists no verifier instance starts a run (`verifier_code_unfinished`, no retry
journal written), since the pins and the code may differ. The link moves right
after the pins, in one rename, and the marker goes after it. A crash or stop in
between moves the link (or confirms the old one) and removes the marker first
thing in the next run or `revert` with the same `--config`; a follow run with
another instance's config refuses (`code_switch_foreign`) and leaves both. After
a switch only the linked and the kept release stay; a refused or interrupted
release is removed by the run that refused it or by the next one.

Enable it once, as root, with the follow stopped and no upload in flight, where
`REVIEWED_SOURCE` is the revision the hand venv was built from (40 hex digits,
a commit of main):

```sh
systemctl stop deedkit-backup-r2-follow.timer deedkit-backup-r2-follow.service
systemctl is-active deedkit-backup-r2-follow.service   # must print inactive
pgrep -f messaging_service.backup_r2_receiver          # must print nothing
install -d -m 0755 -o root -g root /opt/deedkit-backup-r2/releases
cp -a /opt/deedkit-backup-r2/venv "/opt/deedkit-backup-r2/releases/$REVIEWED_SOURCE"
"/opt/deedkit-backup-r2/releases/$REVIEWED_SOURCE/bin/python" -m messaging_service.backup_r2_follow bind --release "$REVIEWED_SOURCE"
ln -s "releases/$REVIEWED_SOURCE" /opt/deedkit-backup-r2/venv.link
mv /opt/deedkit-backup-r2/venv /opt/deedkit-backup-r2/venv.hand
mv -T /opt/deedkit-backup-r2/venv.link /opt/deedkit-backup-r2/venv
systemctl start deedkit-backup-r2-follow.timer
```

A release with a changed dependency is installed by hand as above into
`releases/<revision>` (after the same three checks) and bound the same way,
then `venv` is moved to it with `ln -s` on a new name and `mv -T` over `venv`. Undo of the layout: the same
three checks, remove the link (`unlink /opt/deedkit-backup-r2/venv`; a
directory cannot replace it in one rename), then `mv
/opt/deedkit-backup-r2/venv.hand /opt/deedkit-backup-r2/venv` (or copy one
release there as a directory); the follow then moves only the pins. A
`code-switch.json` left in the host directory while the follow is disabled
keeps verifications waiting: run `revert` (or one follow run) to finish it.

## First protected point and one-point rotation

Run maintenance locally as root with trusted configuration and credentials.
Keep the proof and protected marker in separate private root-controlled paths
outside uploader state. Their files must be regular, private and single-link;
every ancestor must be root-owned, nonsymlinked and not group/other writable.
Never accept an uploader-authored proof or marker. The R2 marker uses a
`v`/`destination`/`backups` envelope binding it to this configured destination;
do not copy the filesystem receiver's bare-list marker into it.

Initial enrollment requires an absent marker and an independently restored
committed cloud point. It deletes nothing:

```sh
/opt/deedkit-backup-r2/venv/bin/python -m messaging_service.backup_r2_receiver \
  --config /etc/deedkit-backup-r2/operator.json protect \
  --protected-file /etc/deedkit-backup-r2/control/protected.json \
  --restore-proof /etc/deedkit-backup-r2/proofs/initial-restore.json
```

If enrollment is interrupted, preserve its root-owned enrollment journal and
retry the same proof bytes. An existing marker is accepted only as a matching
journal-backed replay; do not remove or reseed it to force initial enrollment.

For each replacement, keep the previous cloud point while delivering and
independently restoring the candidate. Record the **exact existing marker
bytes' SHA256** privately before rotation. Then pass that digest, for example
using `PREVIOUS_MARKER_SHA256` supplied by the operator:

```sh
/opt/deedkit-backup-r2/venv/bin/python -m messaging_service.backup_r2_receiver \
  --config /etc/deedkit-backup-r2/operator.json rotate \
  --protected-file /etc/deedkit-backup-r2/control/protected.json \
  --restore-proof /etc/deedkit-backup-r2/proofs/replacement-restore.json \
  --expected-protected-sha256 "$PREVIOUS_MARKER_SHA256"
```

Rotation holds the shared receiver lock, checks destination, exact marker digest,
receipt/proof identities and the candidate (its [binding sidecar](#automated-independent-restore-on-the-receiver)
by one HEAD; a proof without a valid one, such as a manual proof, by its full
ciphertext hash), then fsyncs its
root-owned pending journal. It re-verifies the previous point's receipt and size
(one HEAD, before the journal and again before deletion) and never downloads it:
the point being replaced was proven when it was protected, and a corrupt old
object no longer blocks its proven replacement. It switches and fsyncs the marker
**before** deleting only the exact superseded ciphertext and logical receipt. It does not remove unrelated
candidates. Preserve the successful journal, proof and marker for audit/retry.
Serialize this procedure with new deliveries. Two occupied slots require
candidate reconciliation/rotation before another full upload, not higher limits
or automatic deletion to hide the failure.

Do not schedule `--prune --max-copies 1` on the old receiver or apply age/count
pruning to cloud objects. Disable the old scheduled count/daily/weekly prune
before enrollment of this policy. The upload receiver itself does not schedule
restores. The separately enabled root verifier and timer above establish the
independent proof before promotion; upload completion alone never rotates.

## Cold archive of originals

The same bucket also holds encrypted cold copies of CAS originals under
`<prefix>/cold/<sha256>.age`, written by the producer's cold archiver before an
original may be evicted ([MEDIA_STORAGE.md](MEDIA_STORAGE.md#cold-archive-of-originals-schema-35)).
The producer still receives no R2 credential. Add a **separate** key to the
restricted upload account, with its own fixed command:

```text
restrict,from="SOURCE_ADDRESS",command="/opt/deedkit-backup-r2/venv/bin/python -m messaging_service.backup_r2_receiver --config /etc/deedkit-backup-r2/receive.json cold" ssh-ed25519 REPLACE_WITH_COLD_PUBLIC_KEY
```

The `cold` mode reads one request line and accepts only `put` or `get` of a
64-hex digest. It derives the key itself; a request cannot name a path, prefix
or other verb. It never lists, deletes or overwrites: a `put` for an existing
key reports `exists` without reading the new ciphertext, and a single-request
write is conditional (`If-None-Match: *`). Cold state lives in a private
`cold/` subdirectory of upload state: a separate `.cold.lock`, so a long backup
upload does not block cold writes, and one `<digest>.json` journal per
multipart write. The next attempt for that key settles the journal first: an
upload whose completion was never sent is aborted; a sent completion is
settled only by its object (`exists`) or by aborting the still-open upload.
Otherwise the key answers `completion_outcome_unknown` and its original stays
resident, so an earlier completion can never replace a later object. An
operator resolves such a journal only after confirming, as root with the
receiver credential, that the key is still absent and no multipart upload for
it is open; then the journal file may be removed and the next pass retries. Backup admission and the verifier ignore the `cold/` directory.
Objects must be age ciphertext; the optional `cold_max_bytes` (default 5 GiB)
bounds each one and must exceed the archiver's `max_object_bytes` plus age
overhead. Larger objects use the configured multipart part size.

## Long text upgrade (schemas 100 and 101)

Install compatible code, helper, verifier environment and worker image on the
receiver before migration. Check that the installed pair accepts 2 through 101.
Confirm the existing runner and the new worker can be restored as a pair before
switching. Schema 100 adds two nullable outbox columns covered by the existing
whole-row manifest. Schema 101 adds the ordered release triggers. No tables are
added. After verifying the original manifest, quarantine must leave no queued,
dispatching or waiting parts. Never resume the text from the restored copy.

## Schema capabilities key

An automatic migration (ANYM-587) needs to know whether this receiver can verify
a backup at the new schema before production moves to it. A **third** key on
the restricted upload account answers that and nothing else:

```text
restrict,from="SOURCE_ADDRESS",command="/opt/deedkit-backup-r2/venv/bin/python -m messaging_service.backup_r2_receiver --config /etc/deedkit-backup-r2/receive.json capabilities" ssh-ed25519 REPLACE_WITH_CAPABILITIES_PUBLIC_KEY
```

The `capabilities` mode takes no argument (argparse refuses one; the forced
command fixes the argv anyway) and no input: a byte already waiting on stdin is
refused with `capabilities_takes_no_input`, and an open, silent stdin is never
read. It reads no archive or receipt and never contacts the object store. It prints one
line:

```json
{"v":1,"verifier_schemas":[2,50],"helper_schemas":[2,50],"helper_revision":"<40-hex>"}
```

`verifier_schemas` is the range the installed verifier accepts from its helper
(`backup_r2_verifier.SCHEMAS`). `helper_schemas` and `helper_revision` describe
the pinned helper image, which only root may inspect. They are read from a
root-published file at a path fixed in code, never configured:
`/var/lib/deedkit-backup-r2/published/capabilities.json`. The mode is enabled by
`verifier_config_file` in the receiver configuration: the absolute path of the
installed service's verifier configuration, outside `state_directory` (set the
same value in the root operator copy).

The receiver's update follow ([below](#receiver-update-follow), ANYM-597)
publishes that file. Until it has proven the pinned helper, `capabilities`
answers `capabilities_unavailable` and the deployer waits, as it does for every
answer it cannot prove. The reader accepts a file only when it is root-owned,
single-link, world-readable and not group/other-writable, under root-owned
ancestors that are not group/other writable, and exactly
`{"v":1,"verifier_config":{…},"helper_revision":"<40-hex>","helper_schemas":[first,last]}`.
`verifier_config` must name `verifier_config_file` and its current path, device,
inode, size, modification and change times. `capabilities` compares them with a
`stat` of that file, which needs only search permission on its directories,
never read access to the private file. Any edit, replacement, removal or symlink
of the verifier configuration after the publication makes it stale. A missing,
unreadable, malformed or stale file answers `capabilities_unavailable`. Keep the
verifier configuration's directories searchable by the upload account (as for
`receive.json`), or the answer is always `capabilities_unavailable`.

Undo: remove the capabilities key line from `authorized_keys` and
`verifier_config_file` from the receiver configuration; the upload and cold keys
and `receive` are unchanged by this key.

Backup quota inventory, verified-point rotation and the verifier only address
`<prefix>/objects/` and `<prefix>/receipts/`: cold copies never occupy a backup
slot and rotation never deletes them. Cleanup of incomplete multipart uploads
remains allowed for the whole bucket.

**Bucket lock (owner action).** Add an indefinite lock rule on the cold prefix
so that R2 itself refuses deletion and overwrite of archived objects, for
example `npx wrangler r2 bucket lock add <BUCKET> --name cold-originals --prefix <PREFIX>/cold/ --retention-indefinite`
([Cloudflare bucket locks](https://developers.cloudflare.com/r2/buckets/bucket-locks/)).
Do not add it to `objects/` or `receipts/`, which rotation must delete.
Retention of `cold/` after message deletion is a separate, future decision.

**Keys.** Every cold object is encrypted to two recipients: the backup recovery
recipient (the root-only verifier key and its offline copy can always restore
it) and a dedicated cold recipient created for the producer. Generate the cold
identity with `age-keygen` on the producer host, keep it outside Git, images
and logs as a private (`0600`), single-link regular file owned by the
archiver's runtime user (UID 10001), and keep an offline copy with the backup
recovery key.
Losing the cold identity does not lose data; the backup recovery key still
decrypts every object.

Before enabling the archiver, run a synthetic drill through the real forced
command: write a synthetic object, read it back, decrypt it and compare its
SHA-256, then confirm with the root operator credential that deleting it is
refused by the bucket lock. Under the locked prefix that small synthetic object
stays; record its digest with the drill evidence. Use no real originals.

**Rehydration and restore drill (ANYM-350).** The producer's `cold-restore`
service reads objects back through the same `cold get` and decrypts them with
the cold identity; it writes nothing to R2. A backup point names each evicted
original's object in `absent_blobs[].cold_object_key`. Drill: restore the point
into an isolated database and files directory, start `cold_archive --restore
--interval-seconds 10` against the isolated DSN and files, request one evicted
original there (a request without a running worker goes to the provider), and
compare the restored file's SHA-256 with its `absent_blobs` digest
([MEDIA_STORAGE.md](MEDIA_STORAGE.md#cold-first-rehydration-anym-350)). With
the cold identity lost, decrypt with the backup recovery identity instead.

## Unknown outcomes and migration from local archives

On an error or timeout, preserve private state, receipts, proof and journal.
Reconcile the same logical ID, attempt, snapshot and destination. A multipart
completion with an unknown result retains its exact attempt evidence and blocks
a new replacing attempt; a single negative HEAD is insufficient to discard it.
Conditional receipt publication can retry only its exact body. Do not erase a
journal, invent another backup ID or broadly abort/delete objects to get past an
uncertainty. Failed parts may be aborted only when their unpublished status and
ownership are established.

For an interrupted rotation, retry with the **same proof bytes and original
expected marker SHA256**. Keep the pending journal, including after the marker
has switched; the operator rechecks the new protected point before any remaining
exact deletion. Finish or explicitly reconcile that operation before another
rotation. A storage permission/timeout error is not evidence of absence.

When moving from local archives, retain both the old protected local anchor and
any existing candidate until the selected cloud copy has its complete ciphertext
hash verified and has been independently decrypted/restored from R2. Protect the
cloud point only after that proof. Preserve the old marker, proof and journals;
only then may a separate reviewed operation remove exact obsolete local archive
IDs and their receipts. Do not delete the sole anchor to fit the first transfer,
prune shared Docker data, touch another project's volumes, or treat a cloud copy
of an old snapshot as a fresh pre-migration backup.

Record these gates separately: exact-main source/CI and package checks; bucket
privacy and scoped credential enrollment; synthetic live-bucket transport drill;
actual fresh compatible snapshot delivery; independent quarantined restore;
protected-point enrollment/rotation; and approved application release. This
document and synthetic CI do not claim live acceptance for any deployment.
