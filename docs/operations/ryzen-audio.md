# Optional Linux speech worker for DeedKit (ANYM-1010)

The existing worker keeps admission, account scope, integrity checks, leases, receipts
and budgets. Only the audio profile changes. The route is off by default.
No change to providers, database, image analysis, documents, Docling, the mini,
firewall or tailnet ACLs. Roll back the profile before rolling back code.

## Stage on Linux x86-64

For production use a verified green main commit and the [promotion procedure](production.md).
Record the source SHA, Linux image ID and model verification privately. Never deploy
an experimental build. Set `BASE` to a dedicated absolute path on disk. Run as a
non-root user with Docker, uv and Python 3.13 from `services/inference`.

```bash
umask 077
mkdir -p "$BASE"/{config,link,state,store}
docker build -f cpu/Dockerfile -t "deedkit-audio:$SHA" .
uv sync --project cpu --locked --no-dev
cpu/.venv/bin/deedkit-inference pull --cpu-audio --model-dir "$BASE/store"
cpu/.venv/bin/deedkit-inference verify --cpu-audio --model-dir "$BASE/store"
cp cpu/service.example.json "$BASE/config/service.json"
```

Set the service JSON `release` to the SHA. Create one expiring `audio` principal with
concurrency one and a daily limit matching the worker's budget. Use the policy format,
revision and rotation procedure from [mini setup](inference-mini-setup.md).
Generate a separate random bearer credential. Keep only its SHA-256 in
`config/policy.json` (0600). Deliver cleartext once via a private channel to
`private/inference/ryzen.key` (0600, UID 10001), outside the socket directory.
Never reuse the mini credential or put keys in arguments, images, commits or logs.

Supervise `cpu/run.sh "$BASE" "deedkit-audio:$SHA"` with restart backoff and allow
150 s for container drain. Confirm only loopback inside the container, private socket
parent (0700), read-only config and models, 6 GiB memory without swap and four CPUs.
Scratch is tmpfs. Quota state persists. The Linux admission check uses available
memory, load and kernel memory pressure. Missing pressure or a 10 s average of at
least 1% blocks admission. The Mac process pause manager stays on the Mac.

Whisper Base detects language unless supplied. Russian uses the same GigaAM v3
and Silero as on Mac. Other languages use large-v3-turbo. Both Whisper phases use
verified CTranslate2 files and CPU int8. When Base selects a non-Russian language
with confidence below 0.8, the CPU worker checks the first 30 seconds again with
the Turbo model already selected for transcription. Only a Russian result at or
above 0.8 redirects the job to GigaAM, under its own admission. An explicit
language skips both checks. Monitor the tail latency of short notes and compare
Russian and non-Russian samples before promotion.

## Private link

Verify access and host identity. Back up SSH settings, ACLs, account state and
the worker profile privately with owners and modes. Verify the backups. Coordinate
with the release owner, check for active calls and releases, retain an independent
recovery session. Never reuse a root, deployment or developer key for forwarding.

Use a dedicated unprivileged no-login account with a key restricted to the source
tailnet address (`restrict,port-forwarding,from="..."`). Allow only traversal on the
necessary parents, no credential reads. Create an empty `private/ryzen-audio`
directory owned by that account, group 10001, mode 2710. Keep it outside the worker
group. Verify group inheritance and actual access. The optional mount carries
the socket to the worker. Only disposable sockets belong in this directory.

Validate the complete effective configuration with `sshd -t` and `sshd -T -C` for both
the new identity and an existing administrator before reloading. Verify original
access again afterwards. The tested OpenSSH server required the remote forwarding
switch even for a Unix socket. With `PermitListen none` it refused TCP listeners.

```text
Match User deedkit-audio
    AuthenticationMethods publickey
    AllowTcpForwarding remote
    PermitListen none
    AllowStreamLocalForwarding remote
    StreamLocalBindMask 0117
    StreamLocalBindUnlink yes
    MaxSessions 0
    PermitTTY no
    PermitTunnel no
    AllowAgentForwarding no
    X11Forwarding no
Match all
```

On Ryzen supervise one outbound connection over the existing private SSH route
with reconnect backoff. Pin the host key independently and configure only the
dedicated identity for this alias. Keep both socket paths short.

```sh
ssh -NT -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
    -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
    -R "$REMOTE_DIR/audio.sock:$BASE/link/audio.sock" deedkit-audio-link
```

## Activate, verify and undo

1. Verify CI, Tiden sync B and serving SHA. Use [production](production.md) for all
   server promotion and call checks. Verify confinement and socket access as the worker.
   Missing credentials and TCP forwarding must fail. Use synthetic Russian and English
   clips, an explicit Russian hint and a clip over 60 s. Check segments and recognizable
   words. Disconnect and reconnect the isolated test link to prove deferral and recovery.
2. In the agreed slot save the current enrollment and add
   `deploy/compose.ryzen-audio.yaml` after the existing enrichment overlay using the
   [enrollment procedure](production.md). This mount holds only runtime state. The
   worker group has traversal but no directory write access. The host hashes the
   separate read-only credentials directory, which must never contain a socket.
   Check that a render adds just this one bind to the existing worker. Change only `profiles.audio.base_url` to
   `unix:///run/deedkit/audio/audio.sock` and `profiles.audio.api_key_file` to
   `/run/secrets/inference/ryzen.key`. Validate unchanged non-audio profiles. Inspect old
   failed and unsupported jobs that a new profile hash may requalify. Daily caps span
   profiles. Coordinate the single worker drain and promotion. A file bind retains its old
   inode after atomic replacement. Check the mounted candidate before accepting work.
   Never start a duplicate worker. Leave the original profile in place if promotion
   cannot remount the file.
3. Check the running image, profile and CPU service release, successful audio, unchanged
   mini routes and clean scratch. Over 48 h count completed, pending and failed private
   live voices. Measure attachment.ready to transcript p50 below 60 s and p90 below
   180 s per ANYM-838, separately from downloads. Report sample size, refusals,
   exhausted retries, restarts and memory pressure. Never retain payloads.
4. On disclosure, invalid output or sustained failures, stop new audio traffic,
   drain and restore the exact saved profile via the same worker procedure. Restore the original enrollment and verify mini
   audio and other routes. Stop the link and service, revoke dedicated keys, restore
   SSH and ACLs after checking for intervening changes, validate and reload. Verify
   original access and serving state. Remove only newly provisioned identities, sockets
   and keys after checking ownership. No replay of completed jobs or provider restart.
