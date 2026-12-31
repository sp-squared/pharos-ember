"""Minimal Kubo (IPFS) RPC API client: only the calls the controller uses
(node publishing, and pinning rare torrents in rarepin.py).

The controller shares gluetun's network with Kubo, so the API is at
http://localhost:5001, the same place the seed kit script uses. Every call is
a POST, as Kubo's RPC API requires.
"""
from __future__ import annotations

import json
import os
import urllib.parse
import uuid

import requests

# The same import settings as seed-kits/seedkit.py (IPIP-499 unixfs-v1-2025),
# so another node adding the same files gets the same CIDs.
ADD_SETTINGS = {"cid-version": 1, "raw-leaves": "true", "hash": "sha2-256",
                "chunker": "size-1048576", "max-file-links": 1024, "trickle": "false"}


class KuboError(RuntimeError):
    pass


class Kubo:
    def __init__(self, url: str = "http://localhost:5001", timeout: float = 30,
                 session: requests.Session | None = None):
        self.base = url.rstrip("/") + "/api/v0"
        self.timeout = timeout
        self.s = session or requests.Session()

    def _post(self, path: str, params=None, files=None, timeout: float | None = None,
              stream: bool = False) -> requests.Response:
        try:
            r = self.s.post(f"{self.base}/{path}", params=params, files=files,
                            timeout=timeout or self.timeout, stream=stream)
        except requests.RequestException as exc:
            raise KuboError(f"{path}: Kubo not reachable ({exc.__class__.__name__})") from exc
        if r.status_code >= 400:
            text = r.text.strip()
            try:
                msg = json.loads(text).get("Message") or text
            except ValueError:
                msg = text
            raise KuboError(f"{path}: HTTP {r.status_code} {msg[:200]}")
        return r

    def _call(self, path: str, params=None, files=None, timeout: float | None = None) -> dict:
        text = self._post(path, params, files, timeout).text.strip()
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

    def resolve(self, name: str, timeout: float = 60, recursive: bool = True) -> str:
        """The path an IPNS name points to now (asks the network, not Kubo's
        cache). With recursive=False only the record signed by this name's
        own key is followed, so the answer may be another /ipns/ name."""
        out = self._call("name/resolve", {"arg": f"/ipns/{name}",
                                          "recursive": "true" if recursive else "false",
                                          "nocache": "true"}, timeout=timeout)
        return out["Path"]

    def cat(self, path: str, max_bytes: int, timeout: float = 60) -> bytes:
        """The bytes at an /ipfs/ path, refusing anything over max_bytes."""
        r = self._post("cat", {"arg": path, "length": str(max_bytes + 1)}, timeout=timeout,
                       stream=True)
        data = bytearray()
        try:
            for chunk in r.iter_content(64 * 1024):
                data += chunk
                if len(data) > max_bytes:
                    raise KuboError(f"cat: {path} is over {max_bytes} bytes")
        except requests.RequestException as exc:
            raise KuboError(f"cat: {path}: {exc.__class__.__name__}") from exc
        finally:
            r.close()
        return bytes(data)

    def unpin(self, cid: str) -> None:
        try:
            self._call("pin/rm", {"arg": cid})
        except KuboError as exc:
            if "not pinned" not in str(exc):
                raise

    def add_by_reference(self, local_path: str, kubo_path: str, pin_name: str,
                         timeout: float = 600) -> str:
        """Add a file or folder to Kubo, pinned, by reference (filestore,
        `--nocopy`): Kubo keeps only an index of where each block sits in
        `kubo_path`, the same files as Kubo sees them (read-only mount).
        Returns the root CID."""
        root = os.path.basename(local_path.rstrip("/\\")) or "item"
        parts = list(_parts(local_path, kubo_path, root))
        boundary = "pharosember" + uuid.uuid4().hex

        def head(name: str, ctype: str, extra: str = "") -> bytes:
            return (f"--{boundary}\r\n{extra}Content-Disposition: form-data; name=\"file\"; "
                    f"filename=\"{urllib.parse.quote(name, safe='')}\"\r\n"
                    f"Content-Type: {ctype}\r\n\r\n").encode("utf-8")

        def body():
            for name, local, abspath in parts:
                if local is None:
                    yield head(name, "application/x-directory") + b"\r\n"
                    continue
                yield head(name, "application/octet-stream", f"Abspath: {abspath}\r\n")
                with open(local, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        yield chunk
                yield b"\r\n"
            yield f"--{boundary}--\r\n".encode()

        params = {**ADD_SETTINGS, "pin": "true", "pin-name": pin_name, "nocopy": "true",
                  "wrap-with-directory": "false", "progress": "false"}
        try:
            r = self.s.post(f"{self.base}/add", params=params, data=body(), timeout=timeout,
                            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        except (requests.RequestException, OSError) as exc:
            raise KuboError(f"add: {exc.__class__.__name__}: {str(exc)[:160]}") from exc
        if r.status_code >= 400:
            raise KuboError(f"add: HTTP {r.status_code} {r.text.strip()[:200]}")
        for line in r.text.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("Name") == root and obj.get("Hash"):
                return obj["Hash"]
        raise KuboError(f"add: Kubo gave no CID for {root}")


def _parts(local_path: str, kubo_path: str, root: str):
    """(name in the upload, local file or None for a folder, Kubo's path),
    folders before what is in them, in a stable order. Links are skipped."""
    if os.path.isfile(local_path):
        yield root, local_path, kubo_path
        return
    yield root, None, None
    for dirpath, dirnames, filenames in os.walk(local_path):
        dirnames[:] = sorted(d for d in dirnames if not os.path.islink(os.path.join(dirpath, d)))
        rel = os.path.relpath(dirpath, local_path).replace(os.sep, "/")
        prefix = root if rel == "." else f"{root}/{rel}"
        kprefix = kubo_path if rel == "." else f"{kubo_path}/{rel}"
        if rel != ".":
            yield prefix, None, None
        for f in sorted(filenames):
            p = os.path.join(dirpath, f)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            yield f"{prefix}/{f}", p, f"{kprefix}/{f}"
