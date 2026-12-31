"""The control panel at /status: one page, no scripts, reloads every minute.

Built from node_status.py (the controller's snapshot, Gluetun, the drive)
and the alert history (alerts.py). Plain server-rendered HTML like the
search page, with every value escaped.
"""
from __future__ import annotations

import time
from email.utils import formatdate
from xml.etree import ElementTree as ET

from search_page import CSS, esc, fmt_size

STATUS_CSS = """
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px;margin-top:16px}
.card{border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.card h2{margin:0 0 8px}.big{font-size:22px;font-weight:600}
.ok{color:var(--ok)}.bad{color:#c0392b}.warn{color:var(--accent)}
@media (prefers-color-scheme:dark){.bad{color:#ff8a7a}}
.bar{height:10px;border-radius:999px;background:var(--chip);overflow:hidden;margin:8px 0;
border:1px solid var(--line)}.bar span{display:block;height:100%;background:var(--accent)}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:6px 8px 6px 0;border-top:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:normal}td.n,th.n{text-align:right}
.wide{grid-column:1/-1}.small{font-size:13px;color:var(--muted)}
nav a{color:var(--accent);margin-right:12px}
"""

KIND_LABELS = {"kiwix": "Kiwix libraries", "ia": "Internet Archive", "kit": "Seed kits",
               "torrent": "Other feeds", "peer": "From other nodes", "manual": "Added by hand"}
STATUS_ORDER = ("seeding", "downloading", "added", "stopped", "error", "candidate", "removed")
STATUS_LABELS = {"seeding": "Finished and seeding", "downloading": "Downloading",
                 "added": "Fetching metadata", "stopped": "Stopped", "error": "Error",
                 "candidate": "Listed, not added", "removed": "Removed"}


def when(ts) -> str:
    if not isinstance(ts, (int, float)) or ts <= 0:
        return "never"
    return time.strftime("%b %d, %H:%M", time.localtime(ts))


def ago(seconds) -> str:
    if seconds is None:
        return "unknown"
    seconds = max(0, int(seconds))
    if seconds < 90:
        return "just now"
    if seconds < 5400:
        return f"{seconds // 60} minutes ago"
    if seconds < 2 * 86400:
        return f"{seconds // 3600} hours ago"
    return f"{seconds // 86400} days ago"


def speed(bps) -> str:
    return f"{fmt_size(bps)}/s" if bps else "0 B/s"


def _vpn_card(v: dict) -> str:
    state = v.get("state")
    if state == "up":
        where = ", ".join(x for x in (v.get("city"), v.get("region"), v.get("country")) if x)
        lines = [f'<div class="big ok">Connected</div>']
        if v.get("public_ip"):
            lines.append(f"<div>Exit address {esc(v['public_ip'])}"
                         f"{' · ' + esc(where) if where else ''}</div>")
        if v.get("organization"):
            lines.append(f'<div class="small">{esc(v["organization"])}</div>')
        lines.append("<div class=small>" + (f"Forwarded port {esc(v['forwarded_port'])}"
                                             if v.get("forwarded_port") else
                                             "No forwarded port (normal with Mullvad)") + "</div>")
    elif state == "down":
        lines = ['<div class="big bad">Down</div>',
                 f"<div>Gluetun reports the tunnel as {esc(v.get('gluetun') or 'stopped')}. "
                 "The kill switch keeps qBittorrent, the controller and IPFS offline until it's back.</div>"]
    elif state == "unreachable":
        lines = ['<div class="big bad">Not answering</div>',
                 "<div>Gluetun's control server didn't answer: the VPN container is stopped or "
                 "restarting, so the torrent side has no network.</div>"]
    elif state == "refused":
        lines = ['<div class="big warn">Not checked</div>',
                 "<div>Gluetun asked for a key. Mount <code>gluetun/control-server.toml</code> "
                 "as the README's control panel section shows, then recreate Gluetun.</div>"]
    else:
        lines = ['<div class="big warn">Not checked</div>',
                 "<div>VPN_STATUS_URL is empty (the no-VPN test setup).</div>"]
    checked = f'<div class="small">Checked {esc(when(v.get("checked_at")))}</div>' if v.get("checked_at") else ""
    return f'<section class="card"><h2>VPN tunnel</h2>{"".join(lines)}{checked}</section>'


def _storage_card(snap: dict | None, live) -> str:
    st = (snap or {}).get("storage") or {}
    quota, used = st.get("quota"), st.get("allocated")
    free, total = (live if live else (st.get("disk_free"), st.get("disk_total")))
    out = ['<section class="card"><h2>Storage</h2>']
    if isinstance(quota, int) and quota > 0 and isinstance(used, int):
        pct = min(100, 100 * used / quota)
        out.append(f'<div class="big">{esc(fmt_size(used) or "0 B")} '
                   f'<span class="small">of {esc(fmt_size(quota))} quota</span></div>'
                   f'<div class="bar" title="{pct:.0f}%"><span style="width:{pct:.1f}%"></span></div>')
    else:
        out.append('<div class="small">No status from the controller yet.</div>')
    if isinstance(free, (int, float)):
        low = isinstance(st.get("min_free"), int) and free < 2 * st["min_free"]
        out.append(f'<div class="{"bad" if low else ""}">Drive: {esc(fmt_size(free))} free'
                   f'{" of " + esc(fmt_size(total)) if total else ""}'
                   f'{" · keeps " + esc(fmt_size(st["min_free"])) + " free" if st.get("min_free") else ""}'
                   f'{" · stops downloads under " + esc(fmt_size(st["disk_floor"])) if st.get("disk_floor") else ""}</div>')
    else:
        out.append('<div class="small">Drive size unknown (this mount reports none).</div>')
    kinds = st.get("by_kind") or {}
    if kinds:
        rows = "".join(f"<tr><td>{esc(KIND_LABELS.get(k, k))}</td><td class=n>{v['count']:,}</td>"
                       f"<td class=n>{esc(fmt_size(v['bytes']) or '0 B')}</td></tr>"
                       for k, v in sorted(kinds.items(), key=lambda kv: -kv[1]["bytes"]))
        out.append(f"<table><tr><th>Source</th><th class=n>Torrents</th><th class=n>Size</th></tr>"
                   f"{rows}</table>")
    statuses = st.get("by_status") or {}
    if statuses:
        rows = "".join(f"<tr><td>{esc(STATUS_LABELS.get(k, k))}</td><td class=n>{statuses[k]['count']:,}</td>"
                       f"<td class=n>{esc(fmt_size(statuses[k]['bytes']) or '–')}</td></tr>"
                       for k in sorted(statuses, key=lambda k: (STATUS_ORDER.index(k)
                                                                if k in STATUS_ORDER else 99, k)))
        out.append(f"<table><tr><th>Status</th><th class=n>Torrents</th><th class=n>Size</th></tr>"
                   f"{rows}</table>")
    out.append("</section>")
    return "".join(out)


def _floor_line(snap: dict | None) -> str:
    low = ((snap or {}).get("last_run") or {}).get("disk_low")
    if not isinstance(low, str) or not low:
        return ""
    return (f'<p class="bad">Downloads stopped at the disk floor ({esc(low)}). Finished torrents '
            "keep seeding; the rest start again once there is room.</p>")


def _seeders(n) -> str:
    return "?" if n is None else str(n)


def _rarest_card(snap: dict | None) -> str:
    rows = (snap or {}).get("rarest") or []
    head = '<section class="card wide"><h2>Rarest torrents rescued</h2>'
    if not rows:
        return (head + '<p class="empty">Nothing finished yet. Torrents show up here once they '
                "finish downloading, rarest first.</p></section>")
    body = "".join(
        f"<tr><td>{esc(r.get('name'))}{' <span class=small>(kept)</span>' if r.get('keep') else ''}"
        f"<div class=small>{esc(KIND_LABELS.get(r.get('kind'), r.get('kind') or ''))}</div></td>"
        f"<td class=n>{esc(_seeders(r.get('seeders_at_pickup')))}</td>"
        f"<td class=n>{esc(_seeders(r.get('seeders_now')))}</td>"
        f"<td class=n>{esc(r.get('connected') or 0)}</td>"
        f"<td class=n>{esc(fmt_size(r.get('size')))}</td><td>{esc(when(r.get('completed_at')))}</td></tr>"
        for r in rows)
    total = (snap or {}).get("finished") or len(rows)
    return (head + f'<p class="small">{len(rows)} of {total:,} finished torrents, by how few '
            "seeders their swarm had when this node picked them up.</p>"
            "<table><tr><th>Torrent</th><th class=n>Seeders then</th><th class=n>Seeders now</th>"
            "<th class=n>Peers connected</th><th class=n>Size</th><th>Finished</th></tr>"
            f"{body}</table></section>")


def _peers_card(snap: dict | None) -> str:
    sw = (snap or {}).get("swarm") or {}
    out = ['<section class="card"><h2>Peers</h2>']
    if sw:
        out.append(f'<div class="big">{sw.get("seeds", 0) + sw.get("leechers", 0):,} '
                   '<span class="small">BitTorrent peers connected</span></div>'
                   f'<div>{sw.get("seeds", 0):,} seeders · {sw.get("leechers", 0):,} downloaders, on '
                   f'{sw.get("with_peers", 0):,} of {sw.get("torrents", 0):,} torrents</div>'
                   f'<div class="small">Up {esc(speed(sw.get("up")))} · down {esc(speed(sw.get("down")))} '
                   "at the last check</div>")
    nodes = (snap or {}).get("peers") or []
    fed = (snap or {}).get("federation") or {}
    out.append("<h2>Other Pharos Ember nodes</h2>")
    if nodes:
        rows = "".join(
            f"<tr><td>{esc(p.get('name'))}<div class=small>{esc(p.get('trust'))}</div></td>"
            f"<td>{'<span class=warn>stale</span>' if p.get('stale') else '<span class=ok>read</span>'} "
            f"{esc(when(p.get('last_ok_at')))}"
            f"{'<div class=small>' + esc(str(p.get('error'))[:120]) + '</div>' if p.get('error') else ''}</td>"
            f"<td class=n>{esc(p.get('items') or 0)}</td><td class=n>{esc(p.get('also_here') or 0)}</td></tr>"
            for p in nodes)
        out.append("<table><tr><th>Node</th><th>Last read</th><th class=n>Items</th>"
                   f"<th class=n>Also here</th></tr>{rows}</table>")
    else:
        out.append('<p class="small">None yet. Add other nodes to peers.txt.</p>')
    out.append('<p class="small">' + ("This node publishes its list over IPFS"
                                      + (f" as {esc(str(fed.get('address'))[:20])}…" if fed.get("address") else "")
                                      if fed.get("publish") else
                                      "This node doesn't publish its list (FEDERATION_PUBLISH=false).")
               + "</p></section>")
    return "".join(out)


def _alerts_card(history: list[dict], channels: list[str], events: tuple) -> str:
    chan = (f"Sent to {esc(', '.join(channels))}." if channels else
            "Not sent anywhere: no alert URL is set in .env, so they're only kept here and in the feed.")
    watching = ", ".join({"rescue": "rescues", "disk": "disk space", "vpn": "the VPN"}[e]
                         for e in events) or "nothing (ALERT_EVENTS is empty)"
    out = [f'<section class="card wide"><h2>Alerts <span class="n"><a href="/alerts.rss">RSS feed</a></span></h2>'
           f'<p class="small">Watching {esc(watching)}. {chan}</p>']
    if history:
        rows = "".join(
            f"<tr><td>{esc(when(a.get('at')))}</td><td><b>{esc(a.get('title'))}</b>"
            f"<div>{esc(a.get('message'))}</div>"
            + (f"<div class=small>Couldn't send: {esc('; '.join(a['failed']))}</div>" if a.get("failed") else "")
            + "</td></tr>"
            for a in history[:10])
        out.append(f"<table>{rows}</table>")
    else:
        out.append('<p class="empty">No alerts yet.</p>')
    out.append("</section>")
    return "".join(out)


def render(*, snap: dict | None, snap_age, vpn: dict, live_disk, history: list[dict],
           channels: list[str], events: tuple) -> bytes:
    interval = (snap or {}).get("interval") or 3600
    last = (snap or {}).get("last_run") or {}
    if snap is None:
        cycle = ('<p class="bad">No status from the archive controller yet. It writes one at the '
                 "end of each cycle; check <code>docker logs alexandria-controller</code>.</p>")
    else:
        stale = snap_age is not None and snap_age > 2 * interval + 300
        cycle = (f'<p class="{"bad" if stale else "small"}">Controller last checked {esc(ago(snap_age))}'
                 + (". It may be stopped: docker logs alexandria-controller" if stale else
                    f"; it checks every {max(1, round(interval / 60))} minutes.")
                 + (f" Last cycle added {last['added']['count']}." if isinstance(last.get("added"), dict) else "")
                 + "</p>")
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>Status · Pharos Ember</title><style>{CSS}{STATUS_CSS}</style>
<link rel="alternate" type="application/rss+xml" title="Pharos Ember alerts" href="/alerts.rss"></head>
<body><main><header><h1><a href="/">Pharos Ember</a> / Status</h1>
<nav><a href="/">Search</a><a href="/status.json">JSON</a></nav></header>
{cycle}{_floor_line(snap)}<div class="grid">{_vpn_card(vpn)}{_storage_card(snap, live_disk)}{_peers_card(snap)}
{_rarest_card(snap)}{_alerts_card(history, channels, events)}</div>
<footer>This page reloads every minute. It is served only by this node, on the same
address as the search page.</footer></main></body></html>"""
    return page.encode("utf-8")


def alerts_rss(history: list[dict], base: str) -> bytes:
    rss = ET.Element("rss", version="2.0")
    ch = ET.SubElement(rss, "channel")
    ET.SubElement(ch, "title").text = "Pharos Ember alerts"
    ET.SubElement(ch, "link").text = base + "/status"
    ET.SubElement(ch, "description").text = "Rescued archives, disk space and VPN alerts from this node"
    for a in history[:50]:
        it = ET.SubElement(ch, "item")
        ET.SubElement(it, "title").text = str(a.get("title") or "")
        ET.SubElement(it, "description").text = str(a.get("message") or "")
        ET.SubElement(it, "category").text = str(a.get("event") or "")
        at = a.get("at") if isinstance(a.get("at"), (int, float)) else 0
        ET.SubElement(it, "pubDate").text = formatdate(at, usegmt=True)
        ET.SubElement(it, "guid", isPermaLink="false").text = f"pharos-ember-alert-{at:.6f}-{a.get('event')}"
        ET.SubElement(it, "link").text = base + "/status"
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="utf-8")
