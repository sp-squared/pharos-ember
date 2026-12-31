"""Minimal Kubo (IPFS) RPC API client: only the calls node publishing uses.

The controller shares gluetun's network with Kubo, so the API is at
http://localhost:5001, the same place the seed kit script uses. Every call is
a POST, as Kubo's RPC API requires.
"""
from __future__ import annotations

import json

import requests


class KuboError(RuntimeError):
    pass


class Kubo:
    def __init__(self, url: str = "http://localhost:5001", timeout: float = 30,
                 session: requests.Session | None = None):
        self.base = url.rstrip("/") + "/api/v0"
        self.timeout = timeout
        self.s = session or requests.Session()

    def _call(self, path: str, params=None, files=None, timeout: float | None = None) -> dict:
        try:
            r = self.s.post(f"{self.base}/{path}", params=params, files=files,
                            timeout=timeout or self.timeout)
        except requests.RequestException as exc:
            raise KuboError(f"{path}: Kubo not reachable ({exc.__class__.__name__})") from exc
        text = r.text.strip()
        if r.status_code >= 400:
            try:
                msg = json.loads(text).get("Message") or text
            except ValueError:
                msg = text
            raise KuboError(f"{path}: HTTP {r.status_code} {msg[:200]}")
        # some calls stream one JSON object per line; the last one is the result
        last = text.splitlines()[-1] if text else "{}"
        try:
            return json.loads(last)
        except ValueError as exc:
            raise KuboError(f"{path}: unexpected answer {last[:120]!r}") from exc

    def key_id(self, name: str) -> str | None:
        """The IPNS name (k51..., base36) of the key called `name`, or None."""
        keys = self._call("key/list", {"ipns-base": "base36"}).get("Keys") or []
        for k in keys:
            if k.get("Name") == name:
                return k.get("Id")
        return None

    def key_gen(self, name: str) -> str:
        return self._call("key/gen", {"arg": name, "type": "ed25519", "ipns-base": "base36"})["Id"]

    def add(self, data: bytes, filename: str) -> str:
        """Add bytes, pinned; returns the CID (v1, like the seed kits)."""
        out = self._call("add", {"pin": "true", "cid-version": "1", "quieter": "true"},
                         files={"file": (filename, data, "application/json")})
        return out["Hash"]

    def publish(self, cid: str, key: str, lifetime: str = "48h", ttl: str = "1h",
                timeout: float = 300) -> str:
        """Point the key's IPNS name at /ipfs/<cid>. Putting the record into the
        DHT can take a minute or more, hence the longer timeout."""
        out = self._call("name/publish", {"arg": f"/ipfs/{cid}", "key": key, "lifetime": lifetime,
                                          "ttl": ttl, "ipns-base": "base36",
                                          "allow-offline": "false"}, timeout=timeout)
        return out["Name"]

    def unpin(self, cid: str) -> None:
        try:
            self._call("pin/rm", {"arg": cid})
        except KuboError as exc:
            if "not pinned" not in str(exc):
                raise
