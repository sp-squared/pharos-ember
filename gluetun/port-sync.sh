#!/bin/sh
# port-sync: runs on Gluetun's network beside qBittorrent.
#  1. Binds qBittorrent to the VPN interface (tun0) and turns UPnP off, so
#     even a mistake elsewhere can't send torrent traffic around the tunnel.
#  2. When the VPN provider forwards a port, Gluetun writes it to PORT_FILE.
#     This sets qBittorrent's listening port to match, so peers can connect in.
# It logs in with QBIT_USER / QBIT_PASS, so qBittorrent's
# "bypass authentication for localhost" can stay off.
set -u

QBIT_URL=${QBIT_URL:-http://localhost:8080}
QBIT_USER=${QBIT_USER:-admin}
QBIT_PASS=${QBIT_PASS:-}
PORT_FILE=${PORT_FILE:-/gluetun/forwarded_port}
VPN_IF=${VPN_IF:-tun0}
INTERVAL=${SYNC_INTERVAL_SECONDS:-60}
ONCE=${ONCE:-0}

JAR=$(mktemp)
PREFS=$(mktemp)
trap 'rm -f "$JAR" "$PREFS"' EXIT

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') port-sync: $*"; }

login() {
  # qBittorrent 5.2+ answers 204 (ok) or 401; older versions 200 "Ok." / "Fails."
  out=$(curl -sS --max-time 10 -c "$JAR" -H "Referer: $QBIT_URL" \
        -w ' HTTP%{http_code}' \
        --data-urlencode "username=$QBIT_USER" \
        --data-urlencode "password=$QBIT_PASS" \
        "$QBIT_URL/api/v2/auth/login" 2>&1) || return 1
  case "$out" in
    *Fails*) log "login refused: $out"; return 1 ;;
    *HTTP200|*HTTP204) return 0 ;;
    *) log "login refused: $out"; return 1 ;;
  esac
}

get_prefs() {
  curl -fsS --max-time 10 -b "$JAR" -H "Referer: $QBIT_URL" \
       "$QBIT_URL/api/v2/app/preferences" >"$PREFS" 2>/dev/null
}

set_prefs() {
  curl -fsS --max-time 10 -b "$JAR" -H "Referer: $QBIT_URL" \
       --data-urlencode "json=$1" \
       "$QBIT_URL/api/v2/app/setPreferences" >/dev/null
}

sync_once() {
  if ! get_prefs; then
    login && get_prefs || { log "can't reach qBittorrent at $QBIT_URL yet"; return 1; }
  fi

  # No jq in this image, so pull the two values out with sed.
  cur_port=$(sed -n 's/.*"listen_port"[[:space:]]*:[[:space:]]*\([0-9]*\).*/\1/p' "$PREFS")
  cur_if=$(sed -n 's/.*"current_network_interface"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$PREFS")

  want_port=""
  if [ -s "$PORT_FILE" ]; then
    # Gluetun writes one port, or several separated by commas; use the first.
    want_port=$(head -n 1 "$PORT_FILE" | cut -d, -f1 | tr -dc '0-9')
  fi

  changes=""
  if [ "$cur_if" != "$VPN_IF" ]; then
    changes="\"current_network_interface\":\"$VPN_IF\",\"upnp\":false"
  fi
  if [ -n "$want_port" ] && [ "$want_port" != "$cur_port" ]; then
    [ -n "$changes" ] && changes="$changes,"
    changes="$changes\"listen_port\":$want_port,\"random_port\":false"
  fi

  if [ -z "$changes" ]; then
    return 0
  fi
  if set_prefs "{$changes}"; then
    log "updated qBittorrent: {$changes} (was port=${cur_port:-?} interface=${cur_if:-any})"
  else
    log "qBittorrent refused the update {$changes}"
    return 1
  fi
}

log "watching $PORT_FILE, binding qBittorrent to $VPN_IF"
[ -s "$PORT_FILE" ] || log "no forwarded port yet (fine if VPN_PORT_FORWARDING=off)"
while :; do
  sync_once
  [ "$ONCE" = "1" ] && exit 0
  sleep "$INTERVAL"
done
