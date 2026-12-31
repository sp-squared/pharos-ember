"""Alerts: tell you when the node rescues a rare archive, when the disk is
filling up, or when the VPN goes down.

Every alert is kept on this machine (the search service's volume) and shown
on the status page and in the RSS feed at /alerts.rss, which any feed reader
on your tailnet can follow. Nothing is sent anywhere unless you set a URL in
.env for one of these, and each one you set gets every alert:

    ALERT_NTFY_URL       https://ntfy.sh/<topic> or your own ntfy server
                         (ALERT_NTFY_TOKEN for a protected topic)
    ALERT_GOTIFY_URL     your Gotify server, with ALERT_GOTIFY_TOKEN (an app token)
    ALERT_MATRIX_HOMESERVER, ALERT_MATRIX_ROOM, ALERT_MATRIX_TOKEN
                         posts to that room as the account the token belongs to
    ALERT_WEBHOOK_URL    a POST with JSON {event, title, message, at, text,
                         content}; text and content make it work with Slack,
                         Mattermost and Discord webhooks as they are

This service is off the VPN, so alerts go out over your own connection; the
torrent side never sends anything. Alert text names the torrent that was
rescued, so a public ntfy.sh topic shows that to anyone who guesses the
topic name: use a long random topic, a token, or your own server.

The events (ALERT_EVENTS, default all three):

    rescue  a torrent finished here that had at most ALERT_RESCUE_SEEDERS
            seeders (default 1) in its swarm when the node picked it up
    disk    the drive has less free space than ALERT_DISK_FREE_GB (default
            twice MIN_FREE_GB), the controller stopped downloads at its
            DISK_FLOOR_GB, or the node has allocated ALERT_QUOTA_PERCENT
            (default 95) of MAX_STORAGE_GB
    vpn     Gluetun says the tunnel is down, or doesn't answer, on
            ALERT_VPN_CHECKS checks in a row (one a minute, default 3); a
            second alert says when it is back
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.parse
from dataclasses import dataclass, field

import requests

log = logging.getLogger("torznab.alerts")

GB = 1024 ** 3
EVENTS = ("rescue", "disk", "vpn")
HISTORY_KEPT = 100
PER_ROUND = 5                 # rescue alerts sent one by one; past this, one summary


def _env(get, name: str, default: str = "") -> str:
    return (get(name) or "").strip() or default


def _num(get, name: str, default: float) -> float:
    try:
        return float(_env(get, name, str(default)))
    except ValueError:
        log.warning("%s isn't a number; using %s", name, default)
        return default


def _web_url(value: str, name: str) -> str:
    """http(s) URLs only; anything else turns that channel off."""
    if not value:
        return ""
    parts = urllib.parse.urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        log.warning("%s must start with https:// (or http:// on your own network); "
                    "that channel stays off", name)
        return ""
    return value.rstrip("/")


@dataclass
class AlertSettings:
    ntfy_url: str = ""
    ntfy_token: str = ""
    gotify_url: str = ""
    gotify_token: str = ""
    matrix_homeserver: str = ""
    matrix_room: str = ""
    matrix_token: str = ""
    webhook_url: str = ""
    events: tuple = EVENTS
    rescue_seeders: int = 1
    disk_free_gb: float | None = None          # None: twice the controller's MIN_FREE_GB
    quota_percent: float = 95
    vpn_checks: int = 3
    repeat_hours: float = 24
    check_seconds: int = 60
    node_name: str = "Pharos Ember"

    @classmethod
    def from_env(cls, get=os.environ.get) -> "AlertSettings":
        events = tuple(e for e in (x.strip().lower() for x in
                                   _env(get, "ALERT_EVENTS", ",".join(EVENTS)).split(","))
                       if e in EVENTS)
        disk = _env(get, "ALERT_DISK_FREE_GB")
        return cls(
            ntfy_url=_web_url(_env(get, "ALERT_NTFY_URL"), "ALERT_NTFY_URL"),
            ntfy_token=_env(get, "ALERT_NTFY_TOKEN"),
            gotify_url=_web_url(_env(get, "ALERT_GOTIFY_URL"), "ALERT_GOTIFY_URL"),
            gotify_token=_env(get, "ALERT_GOTIFY_TOKEN"),
            matrix_homeserver=_web_url(_env(get, "ALERT_MATRIX_HOMESERVER"),
                                       "ALERT_MATRIX_HOMESERVER"),
            matrix_room=_env(get, "ALERT_MATRIX_ROOM"),
            matrix_token=_env(get, "ALERT_MATRIX_TOKEN"),
            webhook_url=_web_url(_env(get, "ALERT_WEBHOOK_URL"), "ALERT_WEBHOOK_URL"),
            events=events,
            rescue_seeders=int(_num(get, "ALERT_RESCUE_SEEDERS", 1)),
            disk_free_gb=_num(get, "ALERT_DISK_FREE_GB", 0) if disk else None,
            quota_percent=_num(get, "ALERT_QUOTA_PERCENT", 95),
            vpn_checks=max(1, int(_num(get, "ALERT_VPN_CHECKS", 3))),
            repeat_hours=_num(get, "ALERT_REPEAT_HOURS", 24),
            check_seconds=max(15, int(_num(get, "ALERT_CHECK_SECONDS", 60))),
            node_name=_env(get, "ALERT_NODE_NAME", "Pharos Ember")[:60],
        )

    def channels(self) -> list[str]:
        """Names of the channels that are set up (never their URLs)."""
        out = []
        if self.ntfy_url:
            out.append("ntfy")
        if self.gotify_url and self.gotify_token:
            out.append("Gotify")
        if self.matrix_homeserver and self.matrix_room and self.matrix_token:
            out.append("Matrix")
        if self.webhook_url:
            out.append("webhook")
        return out


@dataclass
class Alert:
    event: str
    title: str
    message: str
    at: float
    urgent: bool = False
    sent: list = field(default_factory=list)
    failed: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"event": self.event, "title": self.title, "message": self.message,
                "at": self.at, "urgent": self.urgent, "sent": self.sent, "failed": self.failed}


# ------------------------------------------------------------------ channels
def _ntfy(s: AlertSettings, a: Alert, http) -> None:
    # JSON publishing, so titles and names in any script arrive intact
    base, _, topic = s.ntfy_url.rpartition("/")
    headers = {"Authorization": f"Bearer {s.ntfy_token}"} if s.ntfy_token else {}
    http.post(base or s.ntfy_url, timeout=10, headers=headers, json={
        "topic": topic, "title": a.title, "message": a.message,
        "priority": 4 if a.urgent else 3,
        "tags": [{"rescue": "books", "disk": "floppy_disk", "vpn": "warning"}.get(a.event, "bell")],
    }).raise_for_status()


def _gotify(s: AlertSettings, a: Alert, http) -> None:
    http.post(f"{s.gotify_url}/message", timeout=10, headers={"X-Gotify-Key": s.gotify_token},
              json={"title": a.title, "message": a.message,
                    "priority": 8 if a.urgent else 5}).raise_for_status()


def _matrix(s: AlertSettings, a: Alert, http) -> None:
    room = urllib.parse.quote(s.matrix_room, safe="")
    txn = f"pharos-ember-{time.time_ns()}"
    http.put(f"{s.matrix_homeserver}/_matrix/client/v3/rooms/{room}/send/m.room.message/{txn}",
             timeout=10, headers={"Authorization": f"Bearer {s.matrix_token}"},
             json={"msgtype": "m.text", "body": f"{a.title}\n{a.message}"}).raise_for_status()


def _webhook(s: AlertSettings, a: Alert, http) -> None:
    text = f"{a.title}\n{a.message}"
    http.post(s.webhook_url, timeout=10, json={
        "source": "pharos-ember", "node": s.node_name, "event": a.event, "title": a.title,
        "message": a.message, "urgent": a.urgent,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(a.at)),
        "text": text, "content": text}).raise_for_status()


SENDERS = {"ntfy": _ntfy, "Gotify": _gotify, "Matrix": _matrix, "webhook": _webhook}


def fmt_gb(n) -> str:
    return "?" if n is None else f"{n / GB:,.1f} GB"


# ------------------------------------------------------------------ the monitor
class Monitor:
    """One round a minute: checks the VPN and reads the controller's latest
    status file, and raises an alert when something crosses a line. Each
    condition alerts once, and again only after ALERT_REPEAT_HOURS if it
    still holds."""

    def __init__(self, settings: AlertSettings, state_path: str, vpn, snapshot, disk,
                 http: requests.Session | None = None, now=time.time):
        self.s, self.state_path = settings, state_path
        self.vpn, self.snapshot, self.disk = vpn, snapshot, disk   # callables
        if http is None:
            http = requests.Session()
            http.headers["User-Agent"] = "pharos-ember-alerts/1.0"
        self.http, self.now = http, now
        self._lock = threading.Lock()
        self.state = self._load()

    # ---- state on disk: what was alerted, and the history for the page and RSS
    def _load(self) -> dict:
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {}

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh)
        os.replace(tmp, self.state_path)

    def history(self, n: int = HISTORY_KEPT) -> list[dict]:
        with self._lock:
            return list(reversed(self.state.get("history", [])))[:n]

    # ---- raising
    def raise_alert(self, event: str, title: str, message: str, urgent: bool = False) -> Alert:
        a = Alert(event, f"{self.s.node_name}: {title}", message, self.now(), urgent)
        for name in self.s.channels():
            try:
                SENDERS[name](self.s, a, self.http)
                a.sent.append(name)
            except requests.RequestException as exc:
                # the reason only: never the URL, which can hold a topic or token
                code = getattr(getattr(exc, "response", None), "status_code", None)
                why = f"HTTP {code}" if code else type(exc).__name__
                a.failed.append(f"{name}: {why}")
                log.warning("alert via %s failed: %s", name, why)
        log.info("alert (%s): %s%s", event, title,
                 f"; sent via {', '.join(a.sent)}" if a.sent else "")
        with self._lock:
            hist = self.state.setdefault("history", [])
            hist.append(a.as_dict())
            del hist[:-HISTORY_KEPT]
        return a

    def _due(self, key: str) -> bool:
        """True when condition `key` hasn't been alerted, or was long enough ago."""
        last = self.state.get("open", {}).get(key)
        return last is None or (self.s.repeat_hours > 0
                                and self.now() - last >= self.s.repeat_hours * 3600)

    def _open(self, key: str) -> None:
        self.state.setdefault("open", {})[key] = self.now()

    def _close(self, key: str) -> bool:
        return self.state.setdefault("open", {}).pop(key, None) is not None

    # ---- one round
    def round(self) -> list[Alert]:
        raised = []
        if "vpn" in self.s.events:
            raised += self.check_vpn(self.vpn())
        snap = self.snapshot()
        if snap and "rescue" in self.s.events:
            raised += self.check_rescues(snap)
        if "disk" in self.s.events:
            raised += self.check_disk(snap, self.disk())
        with self._lock:
            self._save()
        return raised

    def check_vpn(self, v: dict) -> list[Alert]:
        state = v.get("state")
        if state in ("off", "refused", None):
            return []                          # not checked: nothing to say either way
        if state == "up":
            self.state["vpn_fails"] = 0
            if self._close("vpn"):
                where = ", ".join(x for x in (v.get("city"), v.get("country")) if x)
                return [self.raise_alert("vpn", "VPN is back",
                                         "The tunnel is running again"
                                         + (f" (exit in {where})" if where else "")
                                         + ". qBittorrent and the controller are online.")]
            return []
        fails = int(self.state.get("vpn_fails", 0)) + 1
        self.state["vpn_fails"] = fails
        if fails < self.s.vpn_checks or not self._due("vpn"):
            return []
        self._open("vpn")
        why = ("Gluetun reports the tunnel as " + (v.get("gluetun") or "stopped")
               if state == "down" else "Gluetun isn't answering (stopped or restarting)")
        return [self.raise_alert(
            "vpn", "VPN is down",
            f"{why} for {fails} checks in a row. The kill switch keeps qBittorrent, the "
            "controller and IPFS off your own connection, so they are offline until the "
            "tunnel is back. Check with: docker logs alexandria-vpn", urgent=True)]

    def check_rescues(self, snap: dict) -> list[Alert]:
        found = [r for r in snap.get("rescues") or []
                 if isinstance(r, dict) and isinstance(r.get("ih"), str)
                 and isinstance(r.get("seeders_at_pickup"), int)
                 and r["seeders_at_pickup"] <= self.s.rescue_seeders]
        seen = set(self.state.get("rescues_seen", []))
        first = "rescues_seen" not in self.state
        new = [r for r in found if r["ih"] not in seen]
        # remember what is listed now, so the set stays as small as the list
        self.state["rescues_seen"] = sorted({r["ih"] for r in snap.get("rescues") or []
                                             if isinstance(r, dict) and isinstance(r.get("ih"), str)}
                                            | {r["ih"] for r in found})
        if first or not new:
            return []          # the first look only learns what was already here
        out = []
        for r in new[:PER_ROUND]:
            n = r["seeders_at_pickup"]
            swarm = "no other seeder" if n == 0 else ("1 other seeder" if n == 1 else f"{n} seeders")
            title = ("rescued an archive no one else was seeding" if n == 0
                     else f"rescued a {n}-seed archive")
            out.append(self.raise_alert(
                "rescue", title,
                f"{str(r.get('name') or r['ih'])[:200]} ({fmt_gb(r.get('size'))}) finished "
                f"downloading here. Its swarm had {swarm} when the node picked it up; "
                "now this node seeds it too."))
        if len(new) > PER_ROUND:
            out.append(self.raise_alert(
                "rescue", f"rescued {len(new) - PER_ROUND} more rare archives",
                "See the status page for the full list."))
        return out

    def check_disk(self, snap: dict | None, live) -> list[Alert]:
        storage = (snap or {}).get("storage") or {}
        free = live[0] if live else storage.get("disk_free")
        out = []
        min_free = storage.get("min_free") if isinstance(storage.get("min_free"), int) else 20 * GB
        limit = (self.s.disk_free_gb * GB) if self.s.disk_free_gb is not None else 2 * min_free
        if isinstance(free, (int, float)) and limit > 0:
            if free < limit:
                if self._due("disk"):
                    self._open("disk")
                    out.append(self.raise_alert(
                        "disk", "disk space is low",
                        f"The drive with the library has {fmt_gb(free)} free; the warning is "
                        f"set at {fmt_gb(limit)}. The node stops adding torrents when it gets "
                        f"close to MIN_FREE_GB ({fmt_gb(min_free)}).", urgent=True))
            elif free >= limit * 1.1:
                self._close("disk")
        low = ((snap or {}).get("last_run") or {}).get("disk_low")
        if isinstance(low, str) and low:
            if self._due("floor"):
                self._open("floor")
                out.append(self.raise_alert(
                    "disk", "downloads stopped: disk nearly full",
                    f"Free space is under DISK_FLOOR_GB ({low[:200]}). The controller stopped "
                    "the unfinished downloads and adds nothing new; finished torrents keep "
                    "seeding and nothing was deleted. They start again once there is room.",
                    urgent=True))
        elif snap is not None:
            self._close("floor")
        quota, used = storage.get("quota"), storage.get("allocated")
        if isinstance(quota, int) and quota > 0 and isinstance(used, int):
            pct = 100 * used / quota
            if pct >= self.s.quota_percent:
                if self._due("quota"):
                    self._open("quota")
                    out.append(self.raise_alert(
                        "disk", "storage quota nearly full",
                        f"The node has allocated {fmt_gb(used)} of its {fmt_gb(quota)} "
                        f"MAX_STORAGE_GB ({pct:.0f}%). It adds nothing new past the quota; "
                        "raise MAX_STORAGE_GB in .env if the drive has room."))
            elif pct < self.s.quota_percent - 5:
                self._close("quota")
        return out

    def run_forever(self) -> None:
        while True:
            try:
                self.round()
            except Exception:
                log.exception("alert round failed")
            time.sleep(self.s.check_seconds)
