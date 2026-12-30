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

# Keep a home PC's share small: memory for Kubo's peer connections.
ipfs config Swarm.ResourceMgr.MaxMemory "${IPFS_MAX_MEMORY:-512MB}"
