"""What the control panel knows about the node.

Three sources, all on this machine:

  - node-status.json, written by the archive controller at the end of each
    cycle (controller/status.py) into its volume, mounted here read-only:
    storage, the rarest torrents it rescued, connected peers, other nodes;
  - Gluetun's control server (http://gluetun:8000 on the Compose network),
    asked live: is the tunnel running, its public address and forwarded port.
    Only the three read-only routes in gluetun/control-server.toml are open
    to it; everything else on that server still needs a key;
  - the library folder's drive, for free space right now.
"""
from __future__ import annotations

import json
import shutil
import threading
import time

import requests

STATUS_SCHEMA = "pharos-ember/node-status/1"


def read_snapshot(path: str) -> dict | None:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == STATUS_SCHEMA else None


def disk_usage(path: str) -> tuple[int, int] | None:
    """(free, total) bytes of the drive under path, or None when the mount
    reports no size (some Docker Desktop folder mounts)."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return (usage.free, usage.total) if usage.total else None


class VpnCheck:
    """Asks Gluetun whether the tunnel is up. Results are kept for a few
    seconds, so a page refresh and the alert loop share one request."""

    def __init__(self, base: str, http: requests.Session | None = None,
                 timeout: float = 4.0, cache_seconds: float = 15, now=time.time):
        self.base = (base or "").rstrip("/")
        if http is None:
            http = requests.Session()
            http.trust_env = False                  # Compose network only, never a proxy
        self.http, self.timeout, self.cache_seconds, self.now = http, timeout, cache_seconds, now
        self._last: dict | None = None
        self._lock = threading.Lock()

    def _get(self, path: str) -> dict:
        resp = self.http.get(self.base + path, timeout=self.timeout)
        if resp.status_code in (401, 403):
            raise PermissionError(path)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    def check(self, fresh: bool = False) -> dict:
        """state: up, down, unreachable (Gluetun not answering: no tunnel, so
        the kill switch keeps the torrent side offline), refused (the control
        server wants a key: gluetun/control-server.toml isn't mounted), or
        off (VPN_STATUS_URL is empty, as in the no-VPN test setup)."""
        with self._lock:
            if (not fresh and self._last
                    and self.now() - self._last["checked_at"] < self.cache_seconds):
                return self._last
        result = self._check()
        result["checked_at"] = self.now()
        with self._lock:
            self._last = result
        return result

    def _check(self) -> dict:
        if not self.base:
            return {"state": "off"}
        try:
            vpn = self._get("/v1/vpn/status")
        except PermissionError:
            return {"state": "refused"}
        except (requests.RequestException, ValueError) as exc:
            return {"state": "unreachable", "why": type(exc).__name__}
        state = "up" if vpn.get("status") == "running" else "down"
        out = {"state": state, "gluetun": str(vpn.get("status") or "")[:40]}
        if state != "up":
            return out
        try:
            ip = self._get("/v1/publicip/ip")
            out.update({k: str(ip[k])[:80] for k in ("public_ip", "country", "region", "city",
                                                       "organization") if ip.get(k)})
        except (PermissionError, requests.RequestException, ValueError):
            pass
        try:
            port = self._get("/v1/portforward").get("port")
            if isinstance(port, int) and port > 0:
                out["forwarded_port"] = port
        except (PermissionError, requests.RequestException, ValueError):
            pass
        return out
