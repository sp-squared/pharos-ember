#!/bin/sh
# Starts as root only to make sure the data folder is writable (Docker Desktop
# and fresh Linux mounts create it owned by root), then runs as an
# unprivileged user.
set -eu
APP_UID=${PUID:-1000}
APP_GID=${PGID:-1000}
DATA=${DATA_DIR:-/data}
if [ "$(id -u)" = "0" ]; then
  mkdir -p "$DATA"
  chown "$APP_UID:$APP_GID" "$DATA" 2>/dev/null || true
  for sub in "$DATA"/*; do
    [ -d "$sub" ] && chown "$APP_UID:$APP_GID" "$sub" 2>/dev/null || true
  done
  exec setpriv --reuid="$APP_UID" --regid="$APP_GID" --clear-groups "$@"
fi
exec "$@"
