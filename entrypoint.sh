#!/bin/sh
# Start as root only to hand the mounted data directory to the unprivileged `app` user (releases
# before 2.40 ran as root, so ./data on the host belongs to root) and to make it owner-only, then
# drop every privilege and run the bot.
set -e
APP_UID=10001
APP_GID=10001
DATA=/app/data

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA/tmp"
    # Walk the tree only when something in it is not ours yet (first start after the upgrade, or
    # files made by `docker compose exec` as root); a normal start only runs find.
    if [ -n "$(find "$DATA" ! -user "$APP_UID" -print -quit)" ]; then
        chown -R "$APP_UID:$APP_GID" "$DATA"
    fi
    # Owner only: the Telegram session is a full login, the core's account directory holds the key
    chmod 700 "$DATA"
    # Scratch files of an earlier run are disposable
    find "$DATA/tmp" -mindepth 1 -delete 2>/dev/null || true
    # Switching to a non-root uid drops every capability; --no-new-privs stops regaining any
    exec setpriv --reuid="$APP_UID" --regid="$APP_GID" --clear-groups --no-new-privs "$@"
fi
exec "$@"
