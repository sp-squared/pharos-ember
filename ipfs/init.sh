#!/bin/sh
# Pharos Ember settings for Kubo. The kubo image runs this from
# /container-init.d on every start, before the daemon, so edits here take
# effect with `docker compose restart ipfs`.
set -e

# The gateway moves to 8082: Kubo shares gluetun's network with qBittorrent,
# whose WebUI already has 8080. Compose publishes both ports on 127.0.0.1 only.
ipfs config Addresses.Gateway /ip4/0.0.0.0/tcp/8082
ipfs config Addresses.API /ip4/0.0.0.0/tcp/5001

# Seed kits are added by reference (filestore): Kubo reads their blocks from
# the library files instead of keeping a second copy.
ipfs config --json Experimental.FilestoreEnabled true

# Behind the VPN there is no LAN to find peers on.
ipfs config --json Discovery.MDNS.Enabled false

# The same CIDs as seed-kits/seedkit.py for anything added through the WebUI
# or `ipfs add` too (IPIP-499's unixfs-v1-2025: CIDv1, raw leaves, 1 MiB chunks).
# Applied once: each apply also leaves a backup copy of the config.
if [ "$(ipfs config Import.UnixFSChunker 2>/dev/null)" != "size-1048576" ]; then
  ipfs config profile apply unixfs-v1-2025 >/dev/null
fi

# PubSub (experimental in Kubo, off by default) only for the controller's
# rescue alerts: on with FEDERATION_ALERTS=true, off again when it is false.
case "$(echo "${FEDERATION_ALERTS:-false}" | tr '[:upper:]' '[:lower:]')" in
  1|true|yes|on) ipfs config --json Pubsub.Enabled true ;;
  *)             ipfs config --json Pubsub.Enabled false ;;
esac

# Keep a home PC's share small: memory for Kubo's peer connections.
ipfs config Swarm.ResourceMgr.MaxMemory "${IPFS_MAX_MEMORY:-512MB}"

# Kubo shares Gluetun's network namespace. If Gluetun restarts outside Compose
# (docker restart, a crash, Docker Desktop restarting), Kubo is left in the old
# namespace with only loopback: Kubo's own healthcheck still passes, but the
# host's published ports 5001 and 8082 point into Gluetun's new namespace where
# nothing listens (the WebUI can still load from cache and then blame CORS).
# When our namespace loses its default route, shut down the daemon so Docker's
# `restart: unless-stopped` policy restarts the container on Gluetun's current
# namespace. Use `ipfs shutdown` rather than signalling PID 1, because this
# script runs as the unprivileged `ipfs` user while PID 1 (tini) is root.
(
  missed=0
  while sleep "${IPFS_NET_CHECK_SECONDS:-15}"; do
    if ip route show default 2>/dev/null | grep -q .; then
      missed=0
    else
      missed=$((missed + 1))
      if [ "$missed" -ge 4 ]; then
        echo "ipfs: lost the shared network route for ~1 min (VPN gateway restarted?); restarting Kubo" >&2
        if ipfs --api=/ip4/127.0.0.1/tcp/5001 shutdown; then
          exit 0
        fi
        missed=0
      fi
    fi
  done
) &
