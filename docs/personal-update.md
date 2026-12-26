# Updating a personal install: for the owner's agent

The owner only says "update DeedKit". You do everything below and report in plain words; give the owner no commands.
This page is for a server installed with [personal-install.md](personal-install.md), not for the maintainers' production.

No shell on that server, only the DeedKit tools? You cannot update it. Say that an agent with access to the server can,
and that a server whose daily update is turned on does it by itself at night.

With a shell, look first whether it updates by itself, and how the last run ended:

```sh
systemctl is-active deedkit-personal-update.timer; tail -n 2 /var/log/deedkit-update.log
```

## 1. Tell the owner what will happen

- Messages, accounts and access keys stay. Nobody signs in to Telegram or WhatsApp again.
- Settings stay, with one exception on the first update to a version with background processing: the download limits of
  the collectors start to follow the size of the disk. The earlier file stays beside it as `*.before-background`.
- Collection pauses while the services restart, then catches up.
- The first update from a version without background processing also starts it: voice notes become text, documents and
  pictures become searchable, and files that are no longer needed leave the disk. An existing archive takes days.
- What leaves the disk: files Telegram can send again, and, when space runs short, transcribed WhatsApp voice notes. The
  text stays. A Telegram file can be downloaded again while its message exists; WhatsApp keeps files for about 30 days,
  so an older voice note is then only text. WhatsApp photos, videos and documents stay.
- Files that must never leave, such as a passport or a contract: offer to mark them with `request_file_download` and
  `retention: "keep"` right after the update. The mark holds once the answer says `keep`; after `after_download` repeat
  the call when the file is ready.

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
| `result=ok` or `result=uptodate` | Read the rest of the line too: only without `FAILED` is it done. `no newer origin/main commit with green CI` means that a newer version is still being tested; try again in an hour. Then step 4. |
| `another update is running` | The nightly run is at work. Wait for its line. |
| `target … failed on an earlier run` | It waits for a newer version. Read `/var/backups/deedkit-local/last-error.log`. |
| `checkout has local changes` | Someone edited program files. Show the owner what differs (`git diff --stat`) and ask; do not discard it. |
| `less than … MB free` | No room for the update, although surplus dumps and old images are already gone. If the line also names `background:`, the cleanup is at work: try again the next day. If it does not, this version is older than the cleanup, or the space has not grown by the next day: the owner needs a larger disk at the provider, then repeat step 2. |
| `cannot read the GitHub CI status` or `git fetch failed` | A network problem. Try again later. |
| `image build failed` or `migrate failed` | The old version still runs. Read `/var/backups/deedkit-local/last-error.log`. |
| `not healthy after` | The new version is installed, but a service did not start. Find it with `docker compose ps -a` in `/opt/deedkit/deploy` and read its log. |
| `a service of an unfinished update does not start` | An earlier run stopped halfway and one service is still down. Read `/var/backups/deedkit-local/last-error.log`; every run tries again. |
| `needs more than … MB` | The database copy taken before an update does not fit. Nothing changed; as with `MB free` above. |
| `background FAILED: …` | The update is fine, one background step is not. The text says which; it is tried again every day. |

Never delete Docker volumes, dumps in `pinned` or `unfinished`, or anything in `deploy/private` to make room, and never roll back
without the owner: a rollback can need a database restore.

## 4. Check and report

```sh
cd /opt/deedkit/deploy && python3 personal_background.py --status
```

Tell the owner, without commands or file names: whether the update worked, whether messages arrive from every account,
how much disk is free, how much of the archive is processed, and anything they must do. If the timer is not active,
offer to turn it on ([personal-install.md, section 8](personal-install.md#8-updates-automatic-daily)): then the next updates need nobody.
