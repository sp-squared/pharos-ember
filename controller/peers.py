"""Other Pharos Ember nodes: read the manifests they publish.

peers.txt (next to feeds.txt) lists the nodes this one reads, one per line:

    # name          IPNS address (from `python app.py node` on that node)   trust
    friend-pc       k51qzi5uqu5d...                                         coverage
    library-box     k51qzi5uqu5d...                                         mirror

Each cycle the controller resolves addresses through Kubo, reads the
manifest each one points to, checks it and keeps it in its database. A peer
that can't be reached keeps its last good manifest; after PEER_STALE_DAYS
without one it counts as stale.

Who wrote a manifest: the address in peers.txt is the node's public key.
Kubo accepts an IPNS record only with a valid signature from that key, and
the CID it points to is the hash of the manifest's bytes, so nobody else can
publish under the address or change what it points to. The address is
resolved one step only (not through another IPNS name), so the record must
be signed by exactly the key you listed and point straight at a manifest,
and the manifest must name that same address as its `node`.

Limits, so a broken or hostile node can't flood this one:
- a manifest over PEER_MAX_MB (4) is refused while it downloads;
- the manifest must have exactly the fields this version writes; up to 10
  malformed entries (or 1%) are skipped, more and the whole manifest is
  refused, since a real node never writes them;
- at most PEER_READS_PER_CYCLE (20) nodes are read per cycle, the ones read
  longest ago first, and none more often than PEER_READ_INTERVAL_MINUTES (55);
- a node that keeps failing is tried less often: after the second failure
  in a row the wait doubles each time, up to a day;
- all peers' lists together hold at most PEER_MAX_TOTAL_ITEMS (200,000)
  entries; a list that would go over is refused and the last good one kept.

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
MAX_BAD = 10                           # malformed entries skipped before refusing...
MAX_BAD_SHARE = 0.01                   # ...or this share of them, whichever is more
MAX_BACKOFF = 86400                    # a failing peer is tried at least once a day
TOP_FIELDS = {"schema", "node", "updated", "items", "kits"}
ITEM_FIELDS = {"ih", "ih2", "size", "kind", "keep", "cid"}
KIT_FIELDS = {"kit", "magnet", "cid", "manifest_sha256"}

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


def _item(it) -> dict | None:
    """One checked item, or None when anything in it is malformed."""
    if not isinstance(it, dict) or not set(it) <= ITEM_FIELDS:
        return None
    ih, ih2, size = it.get("ih"), it.get("ih2"), it.get("size")
    kind, keep, cid = it.get("kind", "torrent"), it.get("keep", False), it.get("cid")
    if ih is not None and not (isinstance(ih, str) and _HEX40.match(ih)):
        return None
    if ih2 is not None and not (isinstance(ih2, str) and _HEX64.match(ih2)):
        return None
    if not (ih or ih2):
        return None
    if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= MAX_SIZE:
        return None
    if kind not in KINDS or not isinstance(keep, bool):
        return None
    if cid is not None and not (isinstance(cid, str) and _CID.match(cid)):
        return None
    return {"ih": ih, "ih2": ih2, "size": size, "kind": kind, "keep": keep, "cid": cid}


def _kit(k) -> dict | None:
    """One checked seed kit entry, or None when anything in it is malformed.
    cid and manifest_sha256 may be null (a kit not pinned in IPFS)."""
    if not isinstance(k, dict) or not set(k) <= KIT_FIELDS:
        return None
    name, mag, cid, sha = k.get("kit"), k.get("magnet"), k.get("cid"), k.get("manifest_sha256")
    if not isinstance(name, str) or not _KIT.match(name):
        return None
    if mag is not None and not (isinstance(mag, str) and len(mag) <= 2000
                                and mag.startswith("magnet:?xt=urn:bt")):
        return None
    if cid is not None and not (isinstance(cid, str) and _CID.match(cid)):
        return None
    if sha is not None and not (isinstance(sha, str) and _HEX64.match(sha)):
        return None
    return {"kit": name, "magnet": mag, "cid": cid, "manifest_sha256": sha}


def parse(data: bytes, address: str, now: float) -> dict:
    """Check a peer's manifest strictly and keep only the fields this node
    uses. Raises BadManifest with the reason."""
    try:
        m = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BadManifest("not JSON") from exc
    except RecursionError as exc:          # "[[[[..." nested deeper than Python allows
        raise BadManifest("JSON nested too deep") from exc
    if not isinstance(m, dict):
        raise BadManifest("not a JSON object")
    if m.get("schema") != manifest.SCHEMA:
        raise BadManifest(f"unknown schema {str(m.get('schema'))[:60]!r}")
    extra = set(m) - TOP_FIELDS
    if extra:
        raise BadManifest(f"unknown field {sorted(extra)[0][:40]!r}")
    if m.get("node") != address:
        raise BadManifest("it names another node" if m.get("node") else "it names no node")
    updated = _time(m.get("updated"))
    if updated > now + 86400:
        raise BadManifest("its time is in the future")
    raw_items, raw_kits = m.get("items"), m.get("kits", [])
    if not isinstance(raw_items, list) or not isinstance(raw_kits, list):
        raise BadManifest("items or kits is not a list")
    if len(raw_items) > MAX_ITEMS or len(raw_kits) > MAX_KITS:
        raise BadManifest("too many items")
    items, kits, skipped = {}, {}, 0
    for raw in raw_items:
        it = _item(raw)
        key = it and (it["ih"] or it["ih2"])
        if it is None or key in items:     # malformed, or listed twice
            skipped += 1
            continue
        items[key] = it
    for raw in raw_kits:
        k = _kit(raw)
        if k is None or k["kit"] in kits:
            skipped += 1
            continue
        kits[k["kit"]] = k
    if skipped > max(MAX_BAD, MAX_BAD_SHARE * (len(raw_items) + len(raw_kits))):
        raise BadManifest(f"{skipped} malformed or repeated entries")
    return {"updated": updated, "items": list(items.values()), "kits": list(kits.values()),
            "skipped": skipped}


class PeerReader:
    def __init__(self, kubo: Kubo, db, now, max_bytes: int = 4 * 1024 * 1024,
                 timeout: float = 60, own_address=lambda: None, max_reads: int = 20,
                 interval: float = 55 * 60, max_total_items: int = 200_000):
        self.kubo, self.db, self.now = kubo, db, now
        self.max_bytes, self.timeout, self.own_address = max_bytes, timeout, own_address
        self.max_reads, self.interval, self.max_total_items = max_reads, interval, max_total_items

    def wait(self, row: dict | None) -> float:
        """Seconds to leave between two tries of this peer: the interval, then
        doubled for each failure in a row after the first, up to a day."""
        fails = (row or {}).get("fails") or 0
        if fails <= 1:
            return self.interval
        return min(self.interval * 2 ** min(fails - 1, 16), max(MAX_BACKOFF, self.interval))

    def read_all(self, peers: list[Peer]) -> dict:
        """Read the peers that are due, at most max_reads of them, longest
        waiting first; drop peers no longer in peers.txt. Returns
        {"ok": [...names], "failed": [...], "waiting": [...]}."""
        own = self.own_address()
        listed = [p for p in peers if p.address != own]
        self.db.forget_peers_except({p.address for p in listed})
        now = self.now()
        due, result = [], {"ok": [], "failed": [], "waiting": []}
        for p in listed:
            row = self.db.get_peer(p.address)
            last = (row or {}).get("last_try_at")
            if last is not None and now - last < self.wait(row):
                result["waiting"].append(p.name)
            else:
                due.append((last or 0, p))
        due.sort(key=lambda d: d[0])
        for n, (_, p) in enumerate(due):
            if n >= self.max_reads:
                result["waiting"].append(p.name)
                continue
            ok = self.read_one(p)
            result["ok" if ok else "failed"].append(p.name)
        return result

    def _fail(self, p: Peer, why: str) -> bool:
        row = self.db.get_peer(p.address) or {}
        self.db.upsert_peer(p.address, error=why[:300], fails=(row.get("fails") or 0) + 1)
        log.warning("peer %s: %s", p.name, why)
        return False

    def read_one(self, p: Peer) -> bool:
        now = self.now()
        self.db.upsert_peer(p.address, name=p.name, trust=p.trust, last_try_at=now)
        try:
            # one step only: the record signed by this exact key must point at a CID
            path = self.kubo.resolve(p.address, timeout=self.timeout, recursive=False)
            cid = path.removeprefix("/ipfs/")
            if not path.startswith("/ipfs/") or not _CID.match(cid):
                raise BadManifest(f"points to {path[:80]!r}, not a CID")
            row = self.db.get_peer(p.address)
            if row and row["cid"] == cid and row["last_ok_at"]:
                self.db.upsert_peer(p.address, last_ok_at=now, error=None, fails=0)   # unchanged
                return True
            parsed = parse(self.kubo.cat(path, self.max_bytes, timeout=self.timeout),
                           p.address, now)
        except (KuboError, BadManifest) as exc:
            return self._fail(p, str(exc))
        if row and row["updated"] and parsed["updated"] < row["updated"]:
            return self._fail(p, "published an older manifest than before; kept the newer")
        others = self.db.peer_item_count(exclude=p.address)
        if others + len(parsed["items"]) > self.max_total_items:
            return self._fail(p, f"its {len(parsed['items'])} items would put all peers' lists over "
                                 f"PEER_MAX_TOTAL_ITEMS ({self.max_total_items}); kept its last good list")
        self.db.replace_peer_items(p.address, parsed["items"])
        self.db.upsert_peer(p.address, cid=cid, updated=parsed["updated"], last_ok_at=now,
                            error=None, fails=0, items=len(parsed["items"]),
                            bytes=sum(i["size"] for i in parsed["items"]),
                            kits=json.dumps(parsed["kits"]))
        log.info("peer %s: %d item(s), %d seed kit(s)%s", p.name, len(parsed["items"]),
                 len(parsed["kits"]),
                 f", {parsed['skipped']} bad item(s) skipped" if parsed["skipped"] else "")
        return True
