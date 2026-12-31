"""Other Pharos Ember nodes: read the manifests they publish.

peers.txt (next to feeds.txt) lists the nodes this one reads, one per line:

    # name          IPNS address (from `python app.py node` on that node)   trust
    friend-pc       k51qzi5uqu5d...                                         coverage
    library-box     k51qzi5uqu5d...                                         mirror

Each cycle the controller resolves every address through Kubo (IPNS records
are signed by the node's key, so a manifest can't be forged), reads the
manifest it points to, checks it and keeps it in its database. A peer that
can't be reached keeps its last good manifest; after PEER_STALE_DAYS without
one it counts as stale.

This stage only reads and records. Nothing a peer lists is ever downloaded
here. The trust column is stored for the next stages: `coverage` (the
default) will only change the order in which this node adds works from its
own feeds.txt; `mirror` will also allow capped imports from that node.

    docker exec alexandria-controller python app.py peers    shows them
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
from dataclasses import dataclass

import manifest
from kubo import Kubo, KuboError

log = logging.getLogger("alexandria.peers")

TRUSTS = ("coverage", "mirror")
KINDS = ("kiwix", "ia", "kit", "torrent")
MAX_PEERS = 100
MAX_ITEMS = 50_000
MAX_KITS = 1_000
MAX_SIZE = 2 ** 50                     # 1 PiB: no single torrent is bigger

_ADDRESS = re.compile(r"^k[0-9a-z]{50,70}$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_KIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_CID = manifest._CID


class BadManifest(ValueError):
    pass


@dataclass(frozen=True)
class Peer:
    name: str
    address: str
    trust: str = "coverage"


def read_peers(path: str) -> list[Peer]:
    """The peers in peers.txt. Bad lines are logged and skipped."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return []
    out, seen = [], set()
    for n, raw in enumerate(lines, 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) not in (2, 3):
            log.warning("peers.txt line %d: expected `name address [trust]`, skipped", n)
            continue
        name, address = parts[0], parts[1]
        for prefix in ("ipns://", "/ipns/"):
            address = address.removeprefix(prefix)
        address = address.strip("/").lower()
        trust = parts[2].lower() if len(parts) == 3 else "coverage"
        if not _NAME.match(name):
            log.warning("peers.txt line %d: name %r: use letters, digits, . _ - only", n, name)
            continue
        if not _ADDRESS.match(address):
            log.warning("peers.txt line %d: %s is not an IPNS address (k51...)", n, name)
            continue
        if trust not in TRUSTS:
            log.warning("peers.txt line %d: trust must be coverage or mirror, not %r", n, trust)
            continue
        if address in seen:
            continue
        seen.add(address)
        out.append(Peer(name, address, trust))
        if len(out) >= MAX_PEERS:
            log.warning("peers.txt: only the first %d peers are read", MAX_PEERS)
            break
    return out


def _time(value) -> float:
    if not isinstance(value, str):
        raise BadManifest("no `updated` time")
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except ValueError as exc:
        raise BadManifest("`updated` is not a UTC time") from exc


def parse(data: bytes, address: str, now: float) -> dict:
    """Check a peer's manifest and keep only the fields this node uses.
    Raises BadManifest with the reason."""
    try:
        m = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BadManifest("not JSON") from exc
    if not isinstance(m, dict):
        raise BadManifest("not a JSON object")
    if m.get("schema") != manifest.SCHEMA:
        raise BadManifest(f"unknown schema {str(m.get('schema'))[:60]!r}")
    if m.get("node") not in (None, address):
        raise BadManifest("it names another node")
    updated = _time(m.get("updated"))
    if updated > now + 86400:
        raise BadManifest("its time is in the future")
    raw_items, raw_kits = m.get("items"), m.get("kits", [])
    if not isinstance(raw_items, list) or not isinstance(raw_kits, list):
        raise BadManifest("items or kits is not a list")
    if len(raw_items) > MAX_ITEMS or len(raw_kits) > MAX_KITS:
        raise BadManifest("too many items")
    items, skipped = {}, 0
    for it in raw_items:
        if not isinstance(it, dict):
            skipped += 1
            continue
        ih, ih2, size = it.get("ih"), it.get("ih2"), it.get("size")
        ih = ih if isinstance(ih, str) and _HEX40.match(ih) else None
        ih2 = ih2 if isinstance(ih2, str) and _HEX64.match(ih2) else None
        if not (ih or ih2) or not isinstance(size, int) or isinstance(size, bool) \
                or not 0 <= size <= MAX_SIZE:
            skipped += 1
            continue
        cid = it.get("cid")
        items[ih or ih2] = {
            "ih": ih, "ih2": ih2, "size": size,
            "kind": it.get("kind") if it.get("kind") in KINDS else "torrent",
            "keep": it.get("keep") is True,
            "cid": cid if isinstance(cid, str) and _CID.match(cid) else None,
        }
    kits = []
    for k in raw_kits:
        if not isinstance(k, dict) or not isinstance(k.get("kit"), str) or not _KIT.match(k["kit"]):
            continue
        mag, cid, sha = k.get("magnet"), k.get("cid"), k.get("manifest_sha256")
        kits.append({
            "kit": k["kit"],
            "magnet": mag if isinstance(mag, str) and len(mag) <= 2000
            and mag.startswith("magnet:?xt=urn:bt") else None,
            "cid": cid if isinstance(cid, str) and _CID.match(cid) else None,
            "manifest_sha256": sha if isinstance(sha, str) and _HEX64.match(sha) else None,
        })
    return {"updated": updated, "items": list(items.values()), "kits": kits, "skipped": skipped}


class PeerReader:
    def __init__(self, kubo: Kubo, db, now, max_bytes: int = 4 * 1024 * 1024,
                 timeout: float = 60, own_address=lambda: None):
        self.kubo, self.db, self.now = kubo, db, now
        self.max_bytes, self.timeout, self.own_address = max_bytes, timeout, own_address

    def read_all(self, peers: list[Peer]) -> dict:
        """Read every peer once; drop peers no longer in peers.txt.
        Returns {"ok": [...names], "failed": [...names]}."""
        own = self.own_address()
        listed = [p for p in peers if p.address != own]
        self.db.forget_peers_except({p.address for p in listed})
        result = {"ok": [], "failed": []}
        for p in listed:
            ok = self.read_one(p)
            result["ok" if ok else "failed"].append(p.name)
        return result

    def read_one(self, p: Peer) -> bool:
        now = self.now()
        self.db.upsert_peer(p.address, name=p.name, trust=p.trust, last_try_at=now)
        try:
            path = self.kubo.resolve(p.address, timeout=self.timeout)
            cid = path.removeprefix("/ipfs/")
            if not _CID.match(cid):
                raise BadManifest(f"points to {path[:80]!r}, not a CID")
            row = self.db.get_peer(p.address)
            if row and row["cid"] == cid and row["last_ok_at"]:
                self.db.upsert_peer(p.address, last_ok_at=now, error=None)   # unchanged
                return True
            parsed = parse(self.kubo.cat(path, self.max_bytes, timeout=self.timeout),
                           p.address, now)
        except (KuboError, BadManifest) as exc:
            self.db.upsert_peer(p.address, error=str(exc)[:300])
            log.warning("peer %s: %s", p.name, exc)
            return False
        if row and row["updated"] and parsed["updated"] < row["updated"]:
            self.db.upsert_peer(p.address, error="published an older manifest than before; kept the newer")
            log.warning("peer %s published an older manifest than before; kept the newer", p.name)
            return False
        self.db.replace_peer_items(p.address, parsed["items"])
        self.db.upsert_peer(p.address, cid=cid, updated=parsed["updated"], last_ok_at=now,
                            error=None, items=len(parsed["items"]),
                            bytes=sum(i["size"] for i in parsed["items"]),
                            kits=json.dumps(parsed["kits"]))
        log.info("peer %s: %d item(s), %d seed kit(s)%s", p.name, len(parsed["items"]),
                 len(parsed["kits"]),
                 f", {parsed['skipped']} bad item(s) skipped" if parsed["skipped"] else "")
        return True
