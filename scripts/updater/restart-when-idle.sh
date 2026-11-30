#!/bin/bash
#
# Restart the update webhook once no update is running.
#
#   restart-when-idle.sh <mc-webui directory> <service> [delay seconds]
#
# Started detached by scripts/update.sh. A restart of the service kills every
# process it started, so a restart on a fixed timer would kill an update that
# began in the meantime, possibly between removing the old container and
# creating the new one. update.sh holds a lock on the mc-webui directory while
# it runs; the restart happens only under the same lock.
#

DIR="$1"
SERVICE="$2"
DELAY="${3:-45}"   # long enough for the web UI to read the last result
BUSY=75

[ -d "$DIR" ] && [ -n "$SERVICE" ] || exit 2

while :; do
    sleep "$DELAY"
    flock -n -E "$BUSY" "$DIR" systemctl restart "$SERVICE"
    rc=$?
    [ "$rc" -eq "$BUSY" ] || exit "$rc"
    # An update is running. Wait for it, then give the web UI its delay again.
    flock "$DIR" true
done
