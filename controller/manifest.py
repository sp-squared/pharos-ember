"""The node manifest: what this node seeds, for other Pharos Ember nodes.

Every cycle the controller writes `node-manifest.json` in its state folder
(the controller-data volume, /data). It lists the torrents in the archive
category that are finished and shared, and the seed kits this node holds, so
other nodes can see which works have few copies and fill the gaps. Later
stages publish it over IPFS under the node's own key (see the design notes in
the pull request); this stage only writes the file.

What it holds, on purpose, is only what another node needs:

    items  one per finished torrent: v1 infohash (`ih`), v2 infohash (`ih2`,
           when the torrent has one), size in bytes, the kind of source it
           came from, `keep` when this node pins it, and `cid` for seed kits
           and for rare torrents the controller pinned in IPFS (rarepin.py)
    kits   one per seed kit: name, magnet link, the folder's IPFS CID and the
           SHA-256 of its MANIFEST.sha256
    peers  only with FEDERATION_GOSSIP_SHARE=true: the IPNS addresses of the
           nodes in this node's peers.txt that it read lately, minus those
           marked `private` (no names), so other nodes can find them

What it leaves out: names of works and folders, local paths, the quota, free
space, feeds.txt, IP addresses, VPN settings, and anything still downloading
or stopped with errors.

    docker exec alexandria-controller python app.py manifest   prints it
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.parse

SCHEMA = "pharos-ember/node-manifest/1"
FILE_NAME = "node-manifest.json"
KIT_SIDECAR = ".ipfs.json"

_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
# CIDv1 base32 (bafy...) or CIDv0 (Qm...): letters and digits only
_CID = re.compile(r"^(b[a-z2-7]{20,}|Qm[1-9A-HJ-NP-Za-km-z]{44})$")


def _size(t: dict) -> int:
    for key in ("total_size", "size"):
        v = t.get(key)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    return 0


def _hashes(t: dict) -> tuple[str | None, str | None]:
    """(v1, v2) infohashes in lower-case hex. qBittorrent's `hash` is the v1
    hash for v1 and hybrid torrents; v2-only torrents have no v1."""
    v1 = (t.get("infohash_v1") or "").lower()
    v2 = (t.get("infohash_v2") or "").lower()
    if not v1 and not v2:
        h = (t.get("hash") or "").lower()
        v1 = h if _HEX40.match(h) else ""
    return (v1 if _HEX40.match(v1) else None), (v2 if _HEX64.match(v2) else None)


def kind_of(source: str | None, name: str | None, is_kit: bool) -> str:
    """Which kind of source a torrent came from, without saying which line."""
    if is_kit:
        return "kit"
    s, n = (source or "").lower(), (name or "").lower()
    if s.startswith(("ia:", "ia-search:")) or "archive.org/" in s:
        return "ia"
    if "kiwix.org" in s or n.endswith(".zim"):
        return "kiwix"
    return "torrent"


def read_kits(complete_dir: str) -> dict[str, dict]:
    """Seed kits beside the books: {kit name: {"cid", "manifest_sha256"}},
    from each `<kit>.ipfs.json` that seed-kits/seedkit.py writes."""
    kits = {}
    try:
        entries = sorted(os.listdir(complete_dir))
    except OSError:
        return kits
    for entry in entries:
        if not entry.endswith(KIT_SIDECAR):
            continue
        name = entry[: -len(KIT_SIDECAR)]
        try:
            with open(os.path.join(complete_dir, entry), encoding="utf-8") as fh:
                side = json.load(fh)
        except (OSError, ValueError):
            continue
        cid = side.get("cid") if isinstance(side, dict) else None
        kit = {"cid": cid if isinstance(cid, str) and _CID.match(cid) else None,
               "manifest_sha256": None}
        try:
            with open(os.path.join(complete_dir, name, "MANIFEST.sha256"), "rb") as fh:
                kit["manifest_sha256"] = hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            pass
        kits[name] = kit
    return kits


def magnet(v1: str | None, v2: str | None, name: str) -> str:
    parts = []
    if v1:
        parts.append(f"xt=urn:btih:{v1}")
    if v2:
        parts.append(f"xt=urn:btmh:1220{v2}")      # multihash: sha2-256, 32 bytes
    parts.append("dn=" + urllib.parse.quote(name, safe=""))
    return "magnet:?" + "&".join(parts)


def build(torrents: list[dict], rows: dict[str, dict], kits: dict[str, dict],
          keep_tag: str, now: float, node: str | None = None,
          pins: dict[str, str] | None = None, peers: list[str] | None = None) -> dict:
    """The manifest for the torrents in the archive category.

    torrents  qBittorrent's torrent list for the category
    rows      the controller's database rows by infohash (for `source`, `keep`)
    kits      read_kits(complete_dir)
    pins      {infohash: CID} of rare torrents pinned in IPFS (rarepin.py)
    peers     addresses to share (FEDERATION_GOSSIP_SHARE), or None to share none
    """
    items, kit_entries = {}, []
    for t in torrents:
        if t.get("progress", 0) < 1:
            continue
        state = t.get("state", "")
        if state in ("error", "missingFiles", "checkingUP", "checkingDL", "checkingResumeData"):
            continue
        v1, v2 = _hashes(t)
        if not v1 and not v2:
            continue
        row = rows.get((t.get("hash") or "").lower()) or {}
        tags = {x.strip() for x in t.get("tags", "").split(",") if x.strip()}
        name = t.get("name") or row.get("name") or ""
        kit = kits.get(name)
        item = {}
        if v1:
            item["ih"] = v1
        if v2:
            item["ih2"] = v2
        item["size"] = _size(t)
        item["kind"] = kind_of(row.get("source"), name, kit is not None)
        if keep_tag in tags or row.get("keep"):
            item["keep"] = True
        if kit and kit["cid"]:
            item["cid"] = kit["cid"]
        elif pins and _CID.match(pins.get((t.get("hash") or "").lower()) or ""):
            item["cid"] = pins[(t.get("hash") or "").lower()]
        items[v1 or v2] = item
        if kit is not None:
            kit_entries.append({"kit": name, "magnet": magnet(v1, v2, name),
                                "cid": kit["cid"], "manifest_sha256": kit["manifest_sha256"]})
    out = {
        "schema": SCHEMA,
        "node": node,
        "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "items": [items[k] for k in sorted(items)],
        "kits": sorted(kit_entries, key=lambda k: k["kit"]),
    }
    if peers:
        # optional field: nodes running an earlier version ignore it
        out["peers"] = [{"address": a} for a in sorted(set(peers)) if a != node][:100]
    return out


def dumps(manifest: dict) -> str:
    """Compact JSON, one item per line, so the file stays small and readable."""
    head = {k: v for k, v in manifest.items() if k not in ("items", "kits")}
    lines = [json.dumps(head, separators=(",", ":"))[:-1] + ',"kits":'
             + json.dumps(manifest["kits"], separators=(",", ":")) + ',"items":[']
    lines += [json.dumps(i, separators=(",", ":")) + ("," if n < len(manifest["items"]) - 1 else "")
              for n, i in enumerate(manifest["items"])]
    lines.append("]}")
    return "\n".join(lines) + "\n"


def write(path: str, manifest: dict) -> bool:
    """Write the manifest if its contents changed (the `updated` time alone
    doesn't count). Returns True when the file was written."""
    def body(m):
        return {k: v for k, v in m.items() if k != "updated"}
    try:
        with open(path, encoding="utf-8") as fh:
            if body(json.load(fh)) == body(manifest):
                return False
    except (OSError, ValueError):
        pass
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(dumps(manifest))
    os.replace(tmp, path)
    return True
