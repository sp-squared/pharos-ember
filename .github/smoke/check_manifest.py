#!/usr/bin/env python3
"""Check the node manifest the controller wrote during the smoke test.

    python3 check_manifest.py MANIFEST_JSON INFO_JSON

MANIFEST_JSON is the output of `python app.py manifest`; INFO_JSON is the
info.json from make_fixtures.py. Passes when the file is valid JSON in the
pharos-ember/node-manifest/1 shape, lists the smoke torrent as a finished
Kiwix item of the right size, and leaks none of what manifest.py promises to
leave out (names, paths, quota). Standard library only.
"""
from __future__ import annotations

import json
import re
import sys

HEX40 = re.compile(r"^[0-9a-f]{40}$")
UPDATED = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
ITEM_KEYS = {"ih", "ih2", "size", "kind", "keep", "cid"}


def check(text: str, info: dict) -> list[str]:
    problems = []
    try:
        m = json.loads(text)
    except ValueError as exc:
        return [f"not valid JSON: {exc}"]
    if not isinstance(m, dict):
        return ["the manifest is not a JSON object"]
    missing = {"schema", "node", "updated", "items", "kits"} - set(m)
    if missing:
        problems.append(f"missing top-level keys: {sorted(missing)}")
    if m.get("schema") != "pharos-ember/node-manifest/1":
        problems.append(f"schema is {m.get('schema')!r}")
    if m.get("node") is not None:
        problems.append("node is set although FEDERATION_PUBLISH is off")
    if not isinstance(m.get("updated"), str) or not UPDATED.match(m["updated"]):
        problems.append(f"updated is {m.get('updated')!r}, not a UTC time like 2026-01-01T00:00:00Z")
    items, kits = m.get("items"), m.get("kits")
    if not isinstance(items, list) or not isinstance(kits, list):
        return problems + ["items and kits must be lists"]
    for n, item in enumerate(items):
        if not isinstance(item, dict) or not set(item) <= ITEM_KEYS:
            problems.append(f"item {n} has unexpected keys: {item!r}")
        elif not HEX40.match(item.get("ih", "")) or not isinstance(item.get("size"), int):
            problems.append(f"item {n} lacks a valid ih or size: {item!r}")
    ours = [i for i in items if isinstance(i, dict) and i.get("ih") == info["infohash"]]
    if len(ours) != 1:
        problems.append(f"the smoke torrent {info['infohash']} is listed {len(ours)} time(s), not once")
    else:
        if ours[0].get("size") != info["size"]:
            problems.append(f"size {ours[0].get('size')} != {info['size']}")
        if ours[0].get("kind") != "kiwix":
            problems.append(f"kind {ours[0].get('kind')!r} != 'kiwix'")
    if kits:
        problems.append(f"no seed kits expected, found {kits!r}")
    for secret in (info["file"], info["title"], "/downloads", "/data"):
        if secret in text:
            problems.append(f"the manifest mentions {secret!r}, which it should leave out")
    return problems


def main(manifest_path: str, info_path: str) -> int:
    with open(info_path, encoding="utf-8") as fh:
        info = json.load(fh)
    with open(manifest_path, encoding="utf-8") as fh:
        text = fh.read()
    problems = check(text, info)
    for p in problems:
        print(f"FAIL  manifest: {p}")
    if not problems:
        print(f"ok    manifest: valid JSON, lists {info['infohash']} as a finished Kiwix item")
    return 1 if problems else 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1], sys.argv[2]))
