#!/bin/sh
# Checks the Gluetun tunnel and kill switch. Run from the node's top folder
# after "docker compose ... up -d". It briefly cuts the tunnel (test 3),
# restarts the containers that share Gluetun's network (test 4), and asks the
# controller's VPN guard what it sees (test 5).
set -u
VPN=${VPN:-alexandria-vpn}
QB=${QB:-alexandria-p2p}
SHARED=${SHARED:-"alexandria-p2p alexandria-controller alexandria-port-sync"}
IPURL=${IPURL:-https://api.ipify.org}
pass=0; fail=0
ok()  { echo "PASS  $*"; pass=$((pass+1)); }
bad() { echo "FAIL  $*"; fail=$((fail+1)); }
qb_ip() { docker exec "$QB" curl -s --max-time 10 "$IPURL" 2>/dev/null; }
wait_online() {   # up to ~3 minutes for qBittorrent to get out again
  i=0
  while [ -z "$(qb_ip)" ]; do i=$((i+1)); [ $i -gt 18 ] && return 1; sleep 10; done
}

wait_healthy() {
  i=0
  while [ "$(docker inspect -f '{{.State.Health.Status}}' "$VPN" 2>/dev/null)" != healthy ]; do
    i=$((i+1)); [ $i -gt 60 ] && return 1; sleep 2
  done
}

echo "== 1. Is the tunnel up and is qBittorrent using it?"
wait_healthy || bad "Gluetun never became healthy (docker logs $VPN)"
HOST_IP=$(curl -s --max-time 10 "$IPURL")
VPN_IP=$(qb_ip)
echo "      this machine: ${HOST_IP:-?}   qBittorrent: ${VPN_IP:-no answer}"
if [ -n "$VPN_IP" ] && [ "$VPN_IP" != "$HOST_IP" ]; then ok "qBittorrent leaves through the VPN"
else bad "qBittorrent's public IP is missing or matches your own"; fi

echo "== 2. Does qBittorrent only have the tunnel?"
docker exec "$QB" ip -o link 2>/dev/null | awk -F': ' '{print "      " $2}'
if docker exec "$QB" ip -o link 2>/dev/null | grep -q 'tun0'; then ok "tun0 is present"; else bad "no tun0 inside qBittorrent's network"; fi
if [ -s "${DATA_DIR:-.}/gluetun/forwarded_port" ]; then
  echo "      forwarded port: $(cat "${DATA_DIR}/gluetun/forwarded_port")"
fi

echo "== 3. Kill switch: cut the tunnel inside Gluetun"
docker exec "$VPN" ip link set tun0 down
sleep 2
LEAK=$(qb_ip)
if [ -z "$LEAK" ]; then ok "no traffic while the tunnel is down"
else bad "qBittorrent still reached the internet as $LEAK with the tunnel down"; fi
echo "      waiting for Gluetun to bring the tunnel back..."
docker exec "$VPN" ip link set tun0 up 2>/dev/null
if wait_online; then ok "tunnel back up"; else bad "tunnel did not come back (try: docker restart $VPN)"; fi

echo "== 4. Kill switch: stop the Gluetun container"
docker stop "$VPN" >/dev/null
LEAK=$(qb_ip)
if [ -z "$LEAK" ]; then ok "no traffic while Gluetun is stopped"
else bad "qBittorrent reached the internet as $LEAK with Gluetun stopped"; fi
docker start "$VPN" >/dev/null
wait_healthy
# The others were attached to the old container's network, so restart them.
docker restart $SHARED >/dev/null
NEW_IP=""
wait_online && NEW_IP=$(qb_ip)
if [ -n "$NEW_IP" ] && [ "$NEW_IP" != "$HOST_IP" ]; then ok "back online through the VPN ($NEW_IP)"
else bad "qBittorrent has no VPN network after the restart"; fi

echo "== 5. Does the controller's VPN guard see the tunnel?"
CTRL=${CTRL:-alexandria-controller}
i=0
until docker exec "$CTRL" python app.py vpn >/tmp/pharos-vpn-guard.txt 2>&1; do
  i=$((i+1)); [ $i -gt 12 ] && break; sleep 10      # the guard needs a check or two after test 4
done
sed 's/^/      /' /tmp/pharos-vpn-guard.txt
if grep -q '^tunnel: *up' /tmp/pharos-vpn-guard.txt && grep -q 'bound to tun0' /tmp/pharos-vpn-guard.txt; then
  ok "the guard sees the tunnel up and qBittorrent bound to tun0"
else bad "the guard reports a problem (docker logs $CTRL)"; fi
rm -f /tmp/pharos-vpn-guard.txt

echo
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
