#!/bin/sh
# Runs kiwix-serve on every finished .zim under ZIM_DIR and restarts it when
# that set of files changes. Passing the files directly works on kiwix-serve
# 3.x and 4.x alike (4.0 dropped the old library.xml format).
# Partial downloads never appear here: qBittorrent keeps them in incomplete/.
set -u
ZIM_DIR=${ZIM_DIR:-/data/complete}
PORT=${PORT:-8080}
CHECK=${CHECK_SECONDS:-60}
pid=""

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') reader: $*"; }
zims() { find "$ZIM_DIR" -type f -name '*.zim' 2>/dev/null | sort; }
stop() { [ -n "$pid" ] && kill "$pid" 2>/dev/null && wait "$pid" 2>/dev/null; pid=""; }
trap 'stop; exit 0' TERM INT

while :; do
  current=$(zims)
  if [ -z "$current" ]; then
    log "no finished .zim files in $ZIM_DIR yet; checking again in ${CHECK}s (EPUBs and other books open from the search page on port 9090)"
  else
    set --
    while IFS= read -r f; do set -- "$@" "$f"; done <<LIST
$current
LIST
    log "serving $# ZIM file(s) on port $PORT"
    kiwix-serve --port="$PORT" "$@" &
    pid=$!
  fi
  # wait until the set of books changes, or kiwix-serve stops
  while :; do
    sleep "$CHECK" &
    wait $!
    if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
      log "kiwix-serve stopped; starting it again"; pid=""; break
    fi
    [ "$(zims)" = "$current" ] || { log "books changed; reloading"; stop; break; }
  done
done
