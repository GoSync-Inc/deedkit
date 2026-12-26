# Updating a personal install: for the owner's agent

The owner only says "update DeedKit". You do everything below and report in plain words; give the owner no commands.
Installs with the daily timer update by themselves, so often you only check the result. This page is for a server
installed with [personal-install.md](personal-install.md), not for the maintainers' production.

No shell on that server, only the DeedKit tools? You cannot update it. Say that it updates itself every night, and
that an agent with access to the server can do it sooner.

## 1. Tell the owner what will happen

- Messages, accounts, access keys and settings stay. Nobody signs in to Telegram or WhatsApp again.
- Collection pauses while the services restart, then catches up.
- The first update from a version without background processing also starts it: voice notes become text, documents and
  pictures become searchable, and files that are no longer needed leave the disk. An existing archive takes days.
- What leaves the disk: transcribed voice notes, and files Telegram can send again. The text stays, and you can
  download a file again when it is needed. WhatsApp photos, videos and documents stay.
- Files that must never leave, such as a passport or a contract: offer to mark them with `request_file_download` and
  `retention: "keep"`.

## 2. Update

As root on the server. It always runs the newest updater, so it also works for an old install and for a disk that is
nearly full. The first run builds images and downloads about 0.8 GB, so start it detached:

```sh
cd /opt/deedkit && git fetch origin main && git show origin/main:deploy/personal-update.sh > deploy/update-now.sh
nohup bash deploy/update-now.sh > /dev/null 2>&1 &
```

It is finished when `/var/log/deedkit-update.log` has a new last line. Then remove `deploy/update-now.sh`.

## 3. Read the result

| The last line says | Meaning and next step |
|---|---|
| `result=ok` or `result=uptodate` | Done. Go to step 4. |
| `another update is running` | The nightly run is at work. Wait for its line. |
| `target … failed on an earlier run` | It waits for a newer version. Read `/var/backups/deedkit-local/last-error.log`. |
| `checkout has local changes` | Someone edited program files. Show the owner what differs (`git diff --stat`) and ask; do not discard it. |
| `less than … MB free` | No room for the update, although surplus dumps and old images are already gone. If the line also names `background:`, the cleanup is at work: try again the next day. If it does not, this version is older than the cleanup, or the space has not grown by the next day: the owner needs a larger disk at the provider, then repeat step 2. |
| `cannot read the GitHub CI status` or `git fetch failed` | A network problem. Try again later. |
| `image build failed` or `migrate failed` | The old version still runs. Read `/var/backups/deedkit-local/last-error.log`. |
| `not healthy after` | The new version is installed, but a service did not start. Find it with `docker compose ps` in `/opt/deedkit/deploy` and read its log. |
| `background FAILED: …` | The update is fine, one background step is not. The text says which; it is tried again every day. |

Never delete Docker volumes, dumps marked `pinned`, or anything in `deploy/private` to make room, and never roll back
without the owner: a rollback can need a database restore.

## 4. Check and report

```sh
cd /opt/deedkit/deploy && python3 personal_background.py --status
systemctl is-enabled deedkit-personal-update.timer
```

Tell the owner, without commands or file names: whether the update worked, whether messages arrive from every account,
how much disk is free, how much of the archive is processed, and anything they must do. If the timer is not enabled,
offer to turn it on ([personal-install.md, section 8](personal-install.md#8-updates-automatic-daily)): then the next updates need nobody.
