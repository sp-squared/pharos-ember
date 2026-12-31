"""CI check: with the settings in .env.example, every web page and API the
node publishes listens on 127.0.0.1 only. Only the peer-to-peer ports
(BitTorrent, and Kubo's swarm without the VPN) may be open on every interface.

Renders each Compose file combination with `docker compose config` and reads
the published ports. Tailscale reaches the services over the Compose network,
not through these ports, so phone access doesn't depend on them.

    python .github/scripts/check_binds.py --env-file .env.example --env-file ci.env
    python .github/scripts/check_binds.py --self-test ...   # also proves a 0.0.0.0 is caught

Exit code 1 lists every port that isn't local.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import subprocess
import sys

COMBOS = [
    ["docker-compose.yml"],
    ["docker-compose.yml", "docker-compose.novpn.yml"],
    ["docker-compose.yml", "gluetun/docker-compose.gluetun.yml"],
    ["docker-compose.yml", "gluetun/docker-compose.gluetun.yml",
     "gluetun/tailscale/docker-compose.tailscale.yml"],
]
# Container ports that peers must reach: BitTorrent (TORRENT_PORT) and Kubo's swarm.
PEER_TARGETS = {6881, 4001}
TAILSCALE = ipaddress.ip_network("100.64.0.0/10")


def local_only(host_ip: str) -> bool:
    if not host_ip:
        return False                     # empty means every interface
    try:
        ip = ipaddress.ip_address(host_ip)
    except ValueError:
        return False
    return ip.is_loopback or ip in TAILSCALE


def render(files: list[str], env_files: list[str], extra_env: dict) -> dict:
    cmd = ["docker", "compose"]
    for e in env_files:
        cmd += ["--env-file", e]
    for f in files:
        cmd += ["-f", f]
    cmd += ["config", "--format", "json"]
    env = {**os.environ, **extra_env}
    out = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if out.returncode != 0:
        sys.exit(f"{' '.join(cmd)} failed:\n{out.stderr}")
    return json.loads(out.stdout)


def exposed(config: dict) -> list[str]:
    problems = []
    for name, svc in sorted(config.get("services", {}).items()):
        if name == "tailscale" and svc.get("ports"):
            problems.append("tailscale publishes ports; it should only serve over the tailnet")
        for p in svc.get("ports") or []:
            target = int(p.get("target", 0))
            if target in PEER_TARGETS:
                continue
            if not local_only(p.get("host_ip", "")):
                problems.append(f"{name}: container port {target} published on "
                                f"{p.get('host_ip') or 'every interface'}:{p.get('published')}")
    return problems


def check(env_files: list[str], extra_env: dict) -> list[str]:
    problems = []
    for files in COMBOS:
        for msg in exposed(render(files, env_files, extra_env)):
            problems.append(f"[{' + '.join(files)}] {msg}")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", action="append", default=[])
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    problems = check(args.env_file, {})
    for msg in problems:
        print(f"FAIL  {msg}")
    if not problems:
        print(f"ok    {len(COMBOS)} Compose combinations publish web ports on 127.0.0.1 only")

    if args.self_test:
        caught = check(args.env_file, {"WEBUI_BIND": "0.0.0.0", "TORZNAB_BIND": "0.0.0.0"})
        if len(caught) < len(COMBOS):
            print("FAIL  self-test: a 0.0.0.0 bind was not caught")
            return 1
        print("ok    self-test: a 0.0.0.0 bind is caught")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
