#!/bin/sh
# Runs kiwix-serve on every finished .zim under ZIM_DIR and restarts it when
# that set of files changes. Passing the files directly works on kiwix-serve
# 3.x and 4.x alike (4.0 dropped the old library.xml format).
# Partial downloads never appear here: qBittorrent keeps them in incomplete/.
# Every check it also writes STATUS_FILE (when set): what it serves and
# whether kiwix-serve answers, for the controller's `python app.py check`.
set -u
ZIM_DIR=${ZIM_DIR:-/data/complete}
PORT=${PORT:-8080}
CHECK=${CHECK_SECONDS:-60}
STATUS_FILE=${STATUS_FILE:-}
pid=""
current=""
state=starting
status_warned=""
since=$(date +%s)

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') reader: $*"; }
zims() { find "$ZIM_DIR" -type f -name '*.zim' 2>/dev/null | sort; }
stop() { [ -n "$pid" ] && kill "$pid" 2>/dev/null && wait "$pid" 2>/dev/null; pid=""; }
trap 'stop; state=stopped; write_status; exit 0' TERM INT

# kiwix-serve answers on its port? (busybox wget or curl, whichever the image has)
http_check() {
  if command -v wget >/dev/null 2>&1; then
    wget -q -T 5 -O /dev/null "http://127.0.0.1:$PORT/" 2>/dev/null && echo ok || echo fail
  elif command -v curl >/dev/null 2>&1; then
    curl -fsS -m 5 -o /dev/null "http://127.0.0.1:$PORT/" 2>/dev/null && echo ok || echo fail
  else
    echo unknown
  fi
}

write_status() {
  [ -n "$STATUS_FILE" ] || return 0
  alive=0; http=none
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then alive=1; http=$(http_check); fi
  tmp="$STATUS_FILE.tmp"
  if ( {
    echo "updated=$(date +%s)"
    echo "state=$state"
    echo "since=$since"
    echo "check_seconds=$CHECK"
    echo "zim_dir=$ZIM_DIR"
    echo "running=$alive"
    echo "http=$http"
    if [ -n "$current" ]; then printf '%s\n' "$current" | sed 's/^/book=/'; fi
  } > "$tmp" ) 2>/dev/null && mv -f "$tmp" "$STATUS_FILE" 2>/dev/null; then
    status_warned=""
  elif [ -z "$status_warned" ]; then
    # say it once, not every minute; the controller opens the folder when it starts
    log "can't write $STATUS_FILE ($(id -un 2>/dev/null || id -u) can't write there); restart the controller: docker compose restart archive-controller"
    status_warned=1
  fi
  return 0
}

while :; do
  current=$(zims)
  since=$(date +%s)
  if [ -z "$current" ]; then
    state=empty
    log "no finished .zim files in $ZIM_DIR yet; checking again in ${CHECK}s (EPUBs and other books open from the search page on port 9090)"
  else
    state=serving
    set --
    while IFS= read -r f; do set -- "$@" "$f"; done <<LIST
$current
LIST
    log "serving $# ZIM file(s) on port $PORT"
    kiwix-serve --port="$PORT" "$@" &
    pid=$!
  fi
  write_status
  # wait until the set of books changes, or kiwix-serve stops
  while :; do
    sleep "$CHECK" &
    wait $!
    if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
      log "kiwix-serve stopped; starting it again"; pid=""; break
    fi
    [ "$(zims)" = "$current" ] || { log "books changed; reloading"; stop; break; }
    write_status
  done
done
