#!/usr/bin/env bash
# Daily updater for a PERSONAL DeedKit install (docs/personal-install.md). Not the maintainers' production
# tool: no production.py, no tailnet, no backup server. Run as root from the checkout, normally via
# deploy/deedkit-personal-update.timer.
#
# Release policy: DEEDKIT_TRACK=main (default) follows origin/main, because no release tag newer than the
# 0.9.9 one exists, but only to the newest commit whose GitHub `CI gate` check is green and whose
# `checks / verify` did not fail (read from the public GitHub API, no token; unreadable = no update).
# DEEDKIT_TRACK=tag follows the newest v* tag once releases are cut again.
#
# Order, stopping at the first failure (before step 6 the old containers keep running untouched):
#   1 refuse a modified checkout (tracked files)   2 fetch, pick target, require a fast-forward
#   3 local pg_dump of each database (the only "backup" of this lite path: a cheap rollback for a bad migration).
#     One dump per database is pinned (dump/<name>/pinned/): the one taken before the last successful update, or
#     before the very first run; it never rotates. The other dumps rotate, newest KEEP kept. The dump taken before a
#     migration also stays in dump/<name>/unfinished/ until an update succeeds, however many attempts that takes.
#     A target SHA whose update failed is skipped (no retry, no new dump) until a newer one appears, or for
#     DEEDKIT_RETRY_DAYS (default 7); delete <dumpdir>/failed-sha to retry at once.
#   4 check out the target   5 build images   6 migrate + re-apply role SQL   7 docker compose up -d
#   8 wait for health   9 remove this install's own replaced images and surplus dumps (also before step 3)   10 background work (personal_background.py:
#     file processing, disk cleanup, key renewal; also when there is nothing to update). A failed step 10 is named in the
#     summary and never fails the update.  Exactly one summary line per run goes to the log.
#
# Settings (environment, or private/personal-update.env next to this script):
#   DEEDKIT_TRACK=main|tag  DEEDKIT_REMOTE=origin  DEEDKIT_DUMP_DIR=/var/backups/deedkit-local
#   DEEDKIT_DUMP_KEEP=3 (1 on a disk below 160 GB)  DEEDKIT_UPDATE_LOG=/var/log/deedkit-update.log
#   DEEDKIT_HEALTH_WAIT=180  DEEDKIT_MIN_FREE_MB=2048 (on top of the size of the newest dumps)  DEEDKIT_RETRY_DAYS=7
#   DEEDKIT_BACKGROUND=on|off
# Rollback after a bad update: git checkout <from-sha>; rebuild; docker compose up -d. If a migration ran,
# restore the matching dump first (pg_restore into a fresh database; see the log line for the dump path).
set -uo pipefail
# No global umask: git checkout and docker build must keep files readable (images run as uid 10001).

main() {
  local here repo conf
  here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd) || return 1
  repo=$(cd "$here/.." && pwd); REPO=$repo
  conf=$here/private/personal-update.env
  # shellcheck disable=SC1090
  [ -r "$conf" ] && . "$conf"
  TRACK=${DEEDKIT_TRACK:-main}; REMOTE=${DEEDKIT_REMOTE:-origin}
  DUMPS=${DEEDKIT_DUMP_DIR:-/var/backups/deedkit-local}; KEEP=${DEEDKIT_DUMP_KEEP:-}
  LOG=${DEEDKIT_UPDATE_LOG:-/var/log/deedkit-update.log}; WAIT=${DEEDKIT_HEALTH_WAIT:-180}
  MIN_MB=${DEEDKIT_MIN_FREE_MB:-2048}; RETRY=${DEEDKIT_RETRY_DAYS:-7}
  FROM=unknown; TO=unknown; SCHEMA=-; DUMPED=-; ATTEMPT=0; DUMPFILES=()
  mkdir -p -m 700 "$DUMPS" "$(dirname "$LOG")" 2>/dev/null
  [ -n "$KEEP" ] || KEEP=$(df -Pm "$DUMPS" 2>/dev/null | awk 'NR==2{print ($2 < 160000) ? 1 : 3}')
  KEEP=${KEEP:-1}
  ERR=$DUMPS/last-error.log   # output of the failing command of the latest update attempt
  for tool in git docker flock curl python3; do command -v "$tool" >/dev/null || { say failed "missing $tool"; return 1; }; done
  exec 9>"$DUMPS/.lock" || { say failed "cannot write $DUMPS"; return 1; }
  flock -n 9 || { say skipped "another update is running"; return 0; }
  rm -f "$DUMPS"/messaging/*.partial "$DUMPS"/calendar/*.partial   # of a run that was killed; this one holds the lock
  cd "$repo" || { say failed "no checkout at $repo"; return 1; }

  # 1. clean checkout (untracked files such as deploy/private and .env are fine)
  [ -z "$(git status --porcelain --untracked-files=no)" ] || { say failed "checkout has local changes to tracked files; update refused"; return 1; }
  FROM=$(git rev-parse HEAD) || { say failed "not a git checkout"; return 1; }

  # 2. target
  git fetch --quiet --tags --force "$REMOTE" || { say failed "git fetch failed"; return 1; }
  if [ "$TRACK" = tag ]; then
    local tag; tag=$(git tag -l 'v[0-9]*' --sort=-v:refname | grep -v -- '-' | head -n 1)
    [ -n "$tag" ] || { say failed "no v* tag found"; return 1; }
    TO=$(git rev-parse "$tag^{commit}")
    [ "$TO" != "$FROM" ] || { uptodate_check "already at the newest tag"; return $?; }
    git merge-base --is-ancestor "$FROM" "$TO" || { say failed "target is not a fast-forward of the checkout; update refused"; return 1; }
  else
    local tip c rc; tip=$(git rev-parse "$REMOTE/main") || { say failed "no $REMOTE/main"; return 1; }
    [ "$tip" != "$FROM" ] || { uptodate_check "already at origin/main"; return $?; }
    git merge-base --is-ancestor "$FROM" "$tip" || { say failed "origin/main is not a fast-forward of the checkout; update refused"; return 1; }
    TO=unknown
    for c in $(git rev-list --first-parent "$FROM..$tip" | head -n 20); do  # newest first
      green_ci "$c"; rc=$?
      [ "$rc" -ne 2 ] || { say failed "cannot read the GitHub CI status; no update"; return 1; }
      if [ "$rc" -eq 0 ]; then TO=$c; break; fi
    done
    [ "$TO" != unknown ] || { uptodate_check "no newer origin/main commit with green CI among the newest 20"; return $?; }
  fi
  # An update to this SHA already failed: do not retry it (nor take another dump) until a newer SHA appears.
  if [ -n "$(find "$DUMPS/failed-sha" -mtime -"$RETRY" 2>/dev/null)" ] \
     && git merge-base --is-ancestor "$TO" "$(cat "$DUMPS/failed-sha")" 2>/dev/null; then
    uptodate_check "target ${TO:0:12} failed on an earlier run (details in $ERR); skipped until a newer one appears, or ${RETRY} days, or delete $DUMPS/failed-sha" skipped; return $?
  fi
  : > "$ERR" 2>/dev/null
  cd "$repo/deploy" || return 1
  resume   # an earlier run may have stopped while it replaced containers: a missing service must not be forgotten below
  local msg gw cal
  msg=$(docker compose ps -aq db 2>/dev/null); gw=$(docker compose -f compose.gateway.yaml ps -aq gateway 2>/dev/null)
  cal=$(docker compose -f compose.calendar.yaml ps -aq calendar-api 2>/dev/null)
  [ -n "$msg$gw$cal" ] || { say failed "no DeedKit containers found in $repo/deploy"; return 1; }
  local free need=$MIN_MB name last
  free_own
  for name in messaging calendar; do   # the next dump is about as large as the last one
    last=$(ls -1t "$DUMPS/$name"/*.dump 2>/dev/null | head -n 1)
    [ -z "$last" ] || need=$((need + $(du -m "$last" | cut -f1)))
  done
  free=$(df -Pm "$DUMPS" | awk 'NR==2{print $4}')
  # The disk cleanup is part of the background work: without it a full disk would refuse every later update too.
  [ "${free:-0}" -ge "$need" ] || { background; say failed "less than ${need} MB free in $DUMPS (now ${free:-0})$BACKGROUND"; return 1; }

  # 3. local dumps
  if [ -n "$msg" ]; then dump messaging "" db probe_owner messaging_probe || return 1; fi
  if [ -n "$cal" ]; then dump calendar "-f compose.calendar.yaml" calendar-db fcs_owner family_calendar || return 1; fi

  # 4-5. new code, new images; a failed build restores the old checkout and touches no container
  git checkout --quiet --detach "$TO" || { say failed "checkout of target failed"; return 1; }
  ATTEMPT=1   # from here a failure marks $TO as failed
  cd "$repo/deploy" || return 1
  build_all "$msg" "$gw" "$cal" || { revert; say failed "image build failed; old containers untouched"; return 1; }

  # 6. migrations and roles run on the new image while the old containers still serve
  # A failure up to here reverts the checkout to the old commit and marks the target as failed (see the header).
  hold_dumps || { revert; say failed "cannot keep the dumps for a rollback; old containers untouched"; return 1; }
  if [ -n "$msg" ]; then migrate_messaging || { revert; return 1; }; fi
  if [ -n "$cal" ]; then migrate_calendar || { revert; return 1; }; fi

  # 7-8. replace containers, then wait for health (collectors restart: their provider sessions reconnect)
  # Only services that are running now are brought up: a calendar worker you never started, or a collector you stopped on purpose, stays off.
  remember messaging; remember gateway -f compose.gateway.yaml; remember calendar -f compose.calendar.yaml
  [ -z "$msg" ] || up_existing messaging || return 1
  [ -z "$cal" ] || up_existing calendar -f compose.calendar.yaml || return 1
  [ -z "$gw" ] || up_existing gateway -f compose.gateway.yaml || return 1
  [ -z "$msg" ] || wait_healthy messaging || return 1
  [ -z "$cal" ] || wait_healthy calendar -f compose.calendar.yaml || return 1
  [ -z "$gw" ] || wait_healthy gateway -f compose.gateway.yaml || return 1
  pin_success; rm -f "$DUMPS/failed-sha" "$DUMPS"/services-*
  free_own
  background
  say ok "updated$BACKGROUND"
}

revert() { git checkout --quiet --detach "$FROM"; }

uptodate_check() {  # uptodate_check <reason> [result]: nothing to update; still report a stack that is not running healthy
  cd "$REPO/deploy" || return 1
  resume || { say failed "a service of an unfinished update does not start; details in $ERR"; return 1; }
  local reason=$1 result=${2:-uptodate} WAIT=30
  free_own
  background
  if [ -n "$(docker compose ps -aq db 2>/dev/null)" ]; then wait_healthy messaging || return 1; fi
  if [ -n "$(docker compose -f compose.calendar.yaml ps -aq calendar-api 2>/dev/null)" ]; then wait_healthy calendar -f compose.calendar.yaml || return 1; fi
  if [ -n "$(docker compose -f compose.gateway.yaml ps -aq gateway 2>/dev/null)" ]; then wait_healthy gateway -f compose.gateway.yaml || return 1; fi
  rm -f "$DUMPS"/services-*
  say "$result" "$reason$BACKGROUND"
}

remember() {  # remember <stack> [compose args]: what runs before containers are replaced, until the update has succeeded
  local file=$DUMPS/services-$1; shift
  { docker compose "$@" ps --services; cat "$file"; } 2>/dev/null | sort -u > "$file.new"
  if [ -s "$file.new" ]; then mv "$file.new" "$file"; else rm -f "$file.new"; fi
}

resume() {  # start what remember() noted and an interrupted replacement took away
  local stack file services rc=0
  for stack in messaging calendar gateway; do
    file=$DUMPS/services-$stack
    [ -s "$file" ] || continue
    services=$(tr '\n' ' ' < "$file")
    case $stack in messaging) set -- ;; *) set -- -f "compose.$stack.yaml" ;; esac
    # shellcheck disable=SC2086
    docker compose "$@" up -d $services >>"$ERR" 2>&1 || rc=1
  done
  return $rc
}

background() {  # sets BACKGROUND, the summary's last words; roles are re-applied even with background work off
  local out rc args=()
  BACKGROUND=
  [ -n "$(docker compose ps -aq db 2>/dev/null)" ] || return 0
  [ -f personal_background.py ] || return 0   # update-now.sh in a checkout older than background work
  [ "${DEEDKIT_BACKGROUND:-on}" != off ] || args=(--roles)
  out=$(python3 personal_background.py "${args[@]}" 2>&1 </dev/null); rc=$?
  out=$(printf '%s' "$out" | tail -n 1 | cut -c1-400)
  if [ "$rc" -ne 0 ]; then BACKGROUND="; background FAILED: $out"; elif [ -n "$out" ]; then BACKGROUND="; background: $out"; fi
}

free_own() {  # dumps beyond KEEP, and untagged images that builds of this install's Compose projects left behind
  local id project
  rotate "$DUMPS/messaging"; rotate "$DUMPS/calendar"
  for id in "$(docker compose ps -aq db 2>/dev/null)" "$(docker compose -f compose.calendar.yaml ps -aq calendar-api 2>/dev/null)" \
      "$(docker compose -f compose.gateway.yaml ps -aq gateway 2>/dev/null)"; do
    [ -n "$id" ] || continue
    project=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$id" 2>/dev/null)
    [ -z "$project" ] || docker image prune --force --filter "label=com.docker.compose.project=$project" >/dev/null 2>&1
  done
}

say() {  # say <result> <detail>: the one summary line
  [ "$1" = failed ] && [ "$ATTEMPT" = 1 ] && printf '%s\n' "$TO" > "$DUMPS/failed-sha"
  printf '%s result=%s from=%.12s to=%.12s schema=%s dumps=%s %s\n' "$(date -u +%FT%TZ)" "$1" "$FROM" "$TO" "$SCHEMA" "$DUMPED" "$2" | tee -a "$LOG" >&2
}

green_ci() {  # green_ci <sha>: 0 green, 1 not green (yet), 2 status unreadable. Public repo, no token.
  local slug json
  slug=$(git remote get-url "$REMOTE" | sed -n 's#^.*github\.com[:/]\([^/]*/[^/]*\)$#\1#p' | sed 's#\.git$##')
  [ -n "$slug" ] || return 2
  json=$(curl -fsS --max-time 30 -H 'Accept: application/vnd.github+json' "https://api.github.com/repos/$slug/commits/$1/check-runs?per_page=100") || return 2
  printf '%s' "$json" | python3 -I -c '
import json, sys
try:
    runs = json.load(sys.stdin)["check_runs"]
    by = {}
    for r in runs: by.setdefault(r["name"], []).append((r["status"], r["conclusion"]))
except Exception:
    sys.exit(2)
gate, verify = by.get("CI gate", []), by.get("checks / verify", [])
ok = bool(gate) and all(x == ("completed", "success") for x in gate)
ok = ok and all(s == "completed" and c in ("success", "skipped") for s, c in verify)
sys.exit(0 if ok else 1)'
  return $?
}

dump() {  # dump <name> "<compose -f args>" <service> <user> <db>
  local name=$1 args=$2 svc=$3 user=$4 db=$5 dir out room
  dir=$DUMPS/$name; mkdir -p -m 700 "$dir"
  out=$dir/$name-$(date -u +%Y%m%dT%H%M%SZ)-${FROM:0:12}.dump
  room=$(( $(df -Pm "$dir" | awk 'NR==2{print $4}') - MIN_MB ))   # the first dump's size is unknown: it stops at the reserve
  [ "$room" -gt 0 ] || room=1
  # shellcheck disable=SC2086
  if ! (umask 077; docker compose $args exec -T "$svc" pg_dump -U "$user" -d "$db" -Fc 2>/dev/null | head -c "${room}M" > "$out.partial") || [ ! -s "$out.partial" ] \
     || [ "$(wc -c < "$out.partial")" -ge $((room * 1048576)) ] \
     || ! docker compose $args exec -T "$svc" pg_restore --list < "$out.partial" >/dev/null 2>&1; then
    rm -f "$out.partial"; background; say failed "pg_dump of $name failed or needs more than ${room} MB; nothing changed$BACKGROUND"; return 1
  fi
  mv "$out.partial" "$out"; DUMPED=$dir; DUMPFILES+=("$name:$out")
  # the first dump ever is the pinned one until an update succeeds
  mkdir -p -m 700 "$dir/pinned"
  [ -n "$(find "$dir/pinned" -name '*.dump' | head -n 1)" ] || pin_file "$out" "$dir/pinned"
  rotate "$dir"
}

rotate() {  # newest $KEEP stay (a pinned dump is a hard link, so it survives rotation)
  ls -1t "$1"/*.dump 2>/dev/null | tail -n +"$((KEEP + 1))" | while read -r old; do rm -f "$old"; done
}

hold_dumps() {  # the first dump of an update that has not succeeded yet: later attempts must not rotate it away
  local e name dir
  for e in "${DUMPFILES[@]}"; do
    name=${e%%:*}; dir=$DUMPS/$name/unfinished
    mkdir -p -m 700 "$dir" || return 1
    [ -n "$(find "$dir" -name '*.dump' | head -n 1)" ] || pin_file "${e#*:}" "$dir" || return 1
  done
}

pin_success() {  # after a successful update the dumps taken before it become the pinned ones
  local e name out dir
  for e in "${DUMPFILES[@]}"; do
    name=${e%%:*}; out=${e#*:}; dir=$DUMPS/$name/pinned
    pin_file "$out" "$dir" && rm -rf "$DUMPS/$name/unfinished"
  done
}

pin_file() {  # pin_file <dump> <pinned dir>: the new pin is complete before the old one is removed
  local out=$1 dir=$2
  rm -f "$dir/.new"
  { ln "$out" "$dir/.new" 2>/dev/null || cp -p "$out" "$dir/.new"; } || { rm -f "$dir/.new"; return 1; }
  find "$dir" -name '*.dump' -delete 2>/dev/null
  mv "$dir/.new" "$dir/$(basename "$out")"
}

build_all() {
  local msg=$1 gw=$2 cal=$3 native project
  [ -z "$msg" ] || docker compose build --quiet >>"$ERR" 2>&1 || return 1
  # The WhatsApp native image has no build section in compose: rebuild it when this install uses it.
  native=$(docker compose config --images 2>/dev/null | grep '^anymsg-whatsapp-native:' | sort -u | head -n 1)
  if [ -n "$native" ] && docker image inspect "$native" >/dev/null 2>&1; then
    project=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$msg")
    docker build --quiet --target whatsapp-native --label "com.docker.compose.project=$project" -t "$native" .. >>"$ERR" 2>&1 || return 1
  fi
  [ -z "$gw" ] || docker compose -f compose.gateway.yaml build --quiet >>"$ERR" 2>&1 || return 1
  [ -z "$cal" ] || docker compose -f compose.calendar.yaml build --quiet calendar-api >>"$ERR" 2>&1 || return 1
}

migrate_messaging() {
  local out
  out=$(docker compose -f compose.yaml -f compose.operator.yaml run --rm -T --no-deps operator migrate 2>>"$ERR") \
    || { say failed "messaging migrate failed; old containers still running, details in $ERR"; return 1; }
  SCHEMA=$(printf '%s' "$out" | sed -n 's/.*"schema_version": *\([0-9]*\).*/\1/p' | tail -n 1); SCHEMA=${SCHEMA:--}
  # A migration's new grants reach an existing role only through its role SQL.
  python3 personal_background.py --roles >>"$ERR" 2>&1 </dev/null \
    || { say failed "re-applying the role SQL failed; old containers still running, details in $ERR"; return 1; }
}

migrate_calendar() {
  local image net state
  image=$(docker compose -f compose.calendar.yaml config --images 2>/dev/null | grep '^deedkit-calendar:' | head -n 1)
  net=$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$(docker compose -f compose.calendar.yaml ps -aq calendar-db)" | tr ' ' '\n' | grep 'calendar-backend$' | head -n 1)
  state=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data/service/gateway.json"}}{{.Source}}{{end}}{{end}}' "$(docker compose -f compose.calendar.yaml ps -aq calendar-api)")
  state=$(dirname "$state")
  if [ -z "$image" ] || [ -z "$net" ] || [ "$state" = . ]; then say failed "calendar image, network or state directory not found"; return 1; fi
  docker run --rm -v "$state:/data/service" --network "$net" "$image" migrate >>"$ERR" 2>&1 \
    && docker run --rm -v "$state:/data/service" --network "$net" "$image" db-roles >>"$ERR" 2>&1 \
    && docker run --rm -v "$state:/data/service" --network "$net" "$image" db-roles --check >>"$ERR" 2>&1 \
    || { say failed "calendar migrate or db-roles failed; old containers still running (the messaging migration, if any, is already applied)"; return 1; }
  # The gateway's calendar key lives 90 days; an install without one (no account connected yet) stays as it is.
  docker run --rm -v "$state:/data/service" --network "$net" "$image" extend-agent --id gateway --days 90 >/dev/null 2>&1 || true
}

up_existing() {  # up_existing <label> [compose args]
  local label=$1 services; shift
  services=$(docker compose "$@" ps --services 2>/dev/null | sort -u | tr '\n' ' ')
  [ -n "$services" ] || return 0   # a stack with nothing running stays as it is (an empty list would start everything)
  # shellcheck disable=SC2086
  docker compose "$@" up -d $services >>"$ERR" 2>&1 || { say failed "docker compose up failed ($label); new images are built, details in $ERR, see header for rollback"; return 1; }
}

wait_healthy() {  # wait_healthy <label> [compose args]
  local label=$1 deadline ids id st hs ok good=0; shift
  deadline=$(( $(date +%s) + WAIT ))
  while :; do
    ok=1; ids=$(docker compose "$@" ps -aq 2>/dev/null)
    [ -n "$ids" ] || ok=0
    for id in $ids; do
      read -r st hs < <(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$id")
      [ "$st" = running ] || ok=0
      case $hs in none|healthy) ;; *) ok=0;; esac
    done
    if [ "$ok" = 1 ]; then good=$((good + 1)); [ "$good" -lt 2 ] || return 0; else good=0; fi   # healthy twice in a row
    [ "$(date +%s)" -lt "$deadline" ] || { say failed "$label not healthy after ${WAIT}s; new containers left running for inspection, see header for rollback"; return 1; }
    sleep 5
  done
}

main "$@"; exit $?
