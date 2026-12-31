#!/usr/bin/env bash
# End-to-end smoke test: starts the node without the VPN
# (docker-compose.yml + docker-compose.novpn.yml), feeds the controller one tiny
# .torrent of a real .zim, and checks that
#   1. qBittorrent downloads it (from a web seed inside the Compose network)
#      and the controller's SQLite state lists it as seeding,
#   2. kiwix/reader.sh notices the finished book and reloads kiwix-serve, and
#      reloads again when a second book appears,
#   3. the controller's node manifest is valid JSON that lists the torrent,
#   4. the torznab search page answers its health check, finds an article
#      inside a ZIM through the reader, and shows the status page and feed.
#
# Run from anywhere in the repo:  .github/smoke/run.sh
# Needs Docker with Compose, and python3 with libzim (pip install -r
# controller/requirements.txt). Uses the container names and ports of a real node
# (alexandria-*, 8080, 8081, 9090), so don't run it where your node is running.
# GitHub Actions runs it in .github/workflows/smoke.yml.
set -euo pipefail

cd "$(dirname "$0")/../.."
PY=${PYTHON:-python3}
WORK=${SMOKE_WORK:-$(mktemp -d)}
export SMOKE_DIR="$WORK/fixtures"
DATA="$WORK/data"
mkdir -p "$DATA/library"

echo "== fixtures in $WORK"
"$PY" -I .github/smoke/make_fixtures.py "$SMOKE_DIR" http://fixtures:8000 > "$WORK/make_fixtures.log"
INFOHASH=$("$PY" -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["infohash"])' "$SMOKE_DIR/info.json")
field() { "$PY" -I -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$SMOKE_DIR/info.json" "$1"; }
BOOK=$(field file); TITLE=$(field title); BOOK2=$(field second_file); TITLE2=$(field second_title)
SHA=$(field sha256); FEED_LINE=$(field feed_line)
echo "   torrent $INFOHASH for $BOOK"

cat > "$WORK/smoke.env" <<VARS
DATA_DIR=$DATA
PUID=$(id -u)
PGID=$(id -g)
TZ=Etc/UTC
QBIT_USER=admin
QBIT_PASS=smoke-test-password
QBIT_BIND_INTERFACE=
TORZNAB_API_KEY=smoke-test-key
MAX_STORAGE_GB=1
MIN_FREE_GB=0
DISK_FLOOR_GB=0
CHECK_INTERVAL_SECONDS=10
LIBRARY_SCAN_SECONDS=10
VARS

dc() {
  docker compose -p pharos-smoke --env-file .env.example --env-file "$WORK/smoke.env" \
    -f docker-compose.yml -f docker-compose.novpn.yml -f .github/smoke/docker-compose.smoke.yml "$@"
}

failed=1
finish() {
  if [ "$failed" = 1 ]; then
    echo "== smoke test FAILED; container logs follow"
    dc ps -a || true
    dc logs --no-color --tail 150 || true
  fi
  dc down -v --remove-orphans > /dev/null 2>&1 || true
}
trap finish EXIT

# wait_for SECONDS DESCRIPTION COMMAND...: retry COMMAND until it succeeds
wait_for() {
  local secs=$1 what=$2
  shift 2
  local end=$((SECONDS + secs))
  until "$@" > /dev/null 2>&1; do
    if [ "$SECONDS" -ge "$end" ]; then
      echo "FAIL  $what (waited ${secs}s)"
      return 1
    fi
    sleep 2
  done
  echo "ok    $what"
}
reader_log_has() { dc logs --no-color kiwix-reader 2>&1 | grep -qF "$1"; }
url_has() { curl -sf --noproxy localhost,127.0.0.1 "$1" | grep -qF "$2"; }
# for whole pages: grep -q stops reading early, and with pipefail curl's
# broken pipe would count as a miss
page_has() { curl -sf --noproxy localhost,127.0.0.1 -o "$WORK/page" "$1" && grep -qF "$2" "$WORK/page"; }
seeding() { dc exec -T archive-controller python app.py list seeding | grep -q "^$INFOHASH "; }
manifest_lists() { dc exec -T archive-controller python app.py manifest | grep -qF "\"ih\":\"$INFOHASH\""; }

echo "== start qBittorrent and set its login (README step 2)"
dc up -d --build --wait --wait-timeout 180 fixtures qbittorrent
"$PY" -I qbittorrent/setup_qbittorrent.py --env-file "$WORK/smoke.env"

echo "== start the controller, the reader and torznab"
dc up -d --build --wait --wait-timeout 300 archive-controller kiwix-reader torznab
wait_for 30 "reader starts with no books" reader_log_has "no finished .zim files"

echo "== the controller adds the torrent; qBittorrent fetches it"
# Only now, so the reader is already running when the book arrives. Appending
# keeps the file the container has mounted.
echo "$FEED_LINE" >> "$SMOKE_DIR/feeds.txt"
wait_for 240 "controller state lists $INFOHASH as seeding" seeding
dc exec -T archive-controller python app.py list
got=$(sha256sum "$DATA/library/complete/$BOOK" | cut -d' ' -f1)
if [ "$got" != "$SHA" ]; then
  echo "FAIL  $BOOK in library/complete differs from the fixture"; exit 1
fi
echo "ok    $BOOK finished in library/complete and matches the fixture"
if [ -n "$(find "$DATA/library/incomplete" -type f 2>/dev/null)" ]; then
  echo "FAIL  files left in library/incomplete"; exit 1
fi

echo "== the reader picks up the finished book"
wait_for 60 "reader reloads for the new book" reader_log_has "books changed; reloading"
wait_for 60 "reader serves 1 ZIM" reader_log_has "serving 1 ZIM file(s)"
wait_for 60 "kiwix-serve lists '$TITLE'" url_has http://127.0.0.1:8081/catalog/v2/entries "$TITLE"

echo "== a second book appears; the reader reloads again"
cp "$SMOKE_DIR/extra/$BOOK2" "$DATA/library/complete/$BOOK2"
wait_for 60 "reader serves 2 ZIMs" reader_log_has "serving 2 ZIM file(s)"
wait_for 60 "kiwix-serve lists '$TITLE2'" url_has http://127.0.0.1:8081/catalog/v2/entries "$TITLE2"

echo "== node manifest"
wait_for 90 "manifest lists $INFOHASH" manifest_lists
dc exec -T archive-controller python app.py manifest > "$WORK/node-manifest.json"
"$PY" -I .github/smoke/check_manifest.py "$WORK/node-manifest.json" "$SMOKE_DIR/info.json"

echo "== torznab"
wait_for 60 "search page health check" url_has http://127.0.0.1:9090/health '"items"'
# a word inside both test ZIMs: the search page asks kiwix-serve and links to the article
wait_for 60 "search finds the article inside a ZIM" page_has "http://127.0.0.1:9090/search?q=tiny" ':8081/content/'

echo "== status page"
wait_for 60 "status page reads the controller's status file" \
  page_has http://127.0.0.1:9090/status.json 'pharos-ember/node-status/1'
page_has http://127.0.0.1:9090/status 'Rarest torrents rescued' || { echo "FAIL  status page"; exit 1; }
page_has http://127.0.0.1:9090/alerts.rss '<rss' || { echo "FAIL  alerts feed"; exit 1; }

failed=0
echo "== smoke test passed"
