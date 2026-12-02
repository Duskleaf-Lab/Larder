#!/bin/sh
# Start as root only long enough to hand the data folders to PUID:PGID, then
# run the app as that user. Set PUID/PGID to the owner of your bind mounts.
set -e

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

if [ "$(id -u)" = "0" ]; then
    for d in /data /state /opt/yt-dlp; do
        mkdir -p "$d"
        # re-own the tree only when something in it is not theirs (a changed
        # PUID, or files left by an older image that ran as root); find
        # stops at the first such file, so a big library costs one walk
        if [ -n "$(find "$d" \( ! -user "$PUID" -o ! -group "$PGID" \) -print -quit)" ]; then
            echo "[entrypoint] giving $d to $PUID:$PGID"
            chown -R "$PUID:$PGID" "$d"
        fi
    done
    if [ "${YTDL_AUTO_UPDATE:-true}" = "true" ]; then
        echo "[entrypoint] updating yt-dlp"
        setpriv --reuid="$PUID" --regid="$PGID" --clear-groups \
            /opt/yt-dlp/yt-dlp -U 2>&1 | tail -n 1 || true
    fi
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi

exec "$@"
