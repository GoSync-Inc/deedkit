#!/bin/sh
# Run in the foreground under the user's service manager. Directory and image are explicit.
set -eu
base=${1:?absolute path of the private speech deployment}
image=${2:?versioned local image}
uid=$(id -u)
gid=$(id -g)
test "$uid" -ne 0
test "$(stat -c '%u:%a' "$base/link")" = "$uid:700"
exec docker run --rm --pull never --name "${DEEDKIT_AUDIO_NAME:-deedkit-audio}" \
    --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --user "$uid:$gid" --cpus 4 --memory 6g --memory-swap 6g --pids-limit 256 \
    --ulimit core=0 --stop-timeout 150 --log-opt max-size=10m --log-opt max-file=3 \
    --tmpfs "/work:rw,nosuid,nodev,noexec,size=640m,mode=0700,uid=$uid,gid=$gid" \
    --tmpfs "/tmp:rw,nosuid,nodev,noexec,size=64m,mode=0700,uid=$uid,gid=$gid" \
    --mount "type=bind,src=$base/store,dst=/models,readonly" \
    --mount "type=bind,src=$base/config,dst=/config,readonly" \
    --mount "type=bind,src=$base/link,dst=/link" --mount "type=bind,src=$base/state,dst=/state" "$image"
