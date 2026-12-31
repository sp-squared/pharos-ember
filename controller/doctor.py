"""`python app.py check`: the whole node in one pass.

    docker compose exec archive-controller python app.py check
    docker compose exec archive-controller python app.py check --home-ip 203.0.113.7

It only reads: it changes no setting and adds or removes nothing.

  VPN          the tunnel interface is up in the network the controller shares
               with qBittorrent and Kubo, traffic leaves through it (public IP),
               qBittorrent is bound to it, and the address trackers see is the
               VPN's. With --home-ip (your own public IP, from outside the
               containers) it also checks that the two differ.
  qBittorrent  the login from .env works, the archive category and the
               archival settings are in place.
  IPFS         Kubo's RPC API answers (version, peer ID, peers).
  Kiwix        the reader's status file (written by kiwix/reader.sh every
               CHECK_SECONDS): it is alive, kiwix-serve answers, and it serves
               the same ZIMs that are finished on disk, or is about to reload.

Each line is PASS, WARN or FAIL; the exit code is 1 when anything failed.
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import time
import urllib.parse

import requests

import archival
import kiwix_library
from qbit import Qbit, QbitError

PASS, WARN, FAIL, INFO = "PASS", "WARN", "FAIL", "    "


class Report:
    def __init__(self, out=print):
        self.out, self.counts = out, {PASS: 0, WARN: 0, FAIL: 0}

    def section(self, title: str) -> None:
        self.out(f"\n{title}")

    def line(self, level: str, msg: str) -> None:
        if level in self.counts:
            self.counts[level] += 1
        self.out(f"  {level}  {msg}")

    def ok(self, msg):
        self.line(PASS, msg)

    def warn(self, msg):
        self.line(WARN, msg)

    def fail(self, msg):
        self.line(FAIL, msg)

    def info(self, msg):
        self.line(INFO, msg)

    def summary(self) -> int:
        c = self.counts
        self.out(f"\n{c[PASS]} passed, {c[WARN]} warning(s), {c[FAIL]} failed")
        return 1 if c[FAIL] else 0


class Doctor:
    def __init__(self, cfg, *, report: Report | None = None, http: requests.Session | None = None,
                 qbit: Qbit | None = None, now=time.time, net_dir: str = "/sys/class/net",
                 reader_status: str | None = None, env=os.environ):
        self.cfg, self.r = cfg, report or Report()
        self.http = http or requests.Session()
        self.http.headers.setdefault("User-Agent", "pharos-ember-check/1.0")
        self.qb = qbit or Qbit(cfg.qbit_url, cfg.qbit_user, cfg.qbit_pass, timeout=15)
        self.now, self.net_dir, self.env = now, net_dir, env
        self.reader_status = reader_status or env.get("READER_STATUS_FILE",
                                                      "/reader-status/reader.status")
        self.vpn_if = env.get("VPN_INTERFACE", "tun0")
        self.ip_url = env.get("CHECK_IP_URL", "https://api.ipify.org")
        self.kubo_url = cfg.ipfs_api.rstrip("/") + "/api/v0"
        self.qb_ok = False
        self.prefs: dict = {}

    # ------------------------------------------------------------- helpers
    @property
    def vpn_mode(self) -> bool:
        """The controller shares Gluetun's network: qBittorrent is on localhost.
        Without the VPN (docker-compose.novpn.yml) it is reached by name."""
        host = (urllib.parse.urlsplit(self.cfg.qbit_url).hostname or "").lower()
        return host in ("localhost", "127.0.0.1", "::1")

    def iface_up(self, name: str) -> bool | None:
        """True/False for an interface in this network namespace, None if absent."""
        path = os.path.join(self.net_dir, name)
        if not os.path.exists(path):
            return None
        try:
            with open(os.path.join(path, "flags")) as fh:
                return bool(int(fh.read().strip(), 16) & 0x1)       # IFF_UP
        except (OSError, ValueError):
            return True

    def public_ip(self) -> str | None:
        try:
            r = self.http.get(self.ip_url, timeout=15)
            r.raise_for_status()
            ip = r.text.strip()
            ipaddress.ip_address(ip)
            return ip
        except (requests.RequestException, ValueError):
            return None

    def kubo(self, path: str, **params) -> dict:
        r = self.http.post(f"{self.kubo_url}/{path}", params=params or None, timeout=10)
        r.raise_for_status()
        return r.json()

    # -------------------------------------------------------------- checks
    def run(self, home_ip: str | None = None) -> int:
        self.check_qbit()                 # first, so the VPN part can read qBittorrent's view
        self.check_vpn(home_ip)
        self.check_kubo()
        self.check_kiwix()
        return self.r.summary()

    def check_vpn(self, home_ip: str | None) -> None:
        r = self.r
        r.section("VPN")
        up = self.iface_up(self.vpn_if)
        if not self.vpn_mode:
            r.warn("running without the VPN (docker-compose.novpn.yml): torrents use your own "
                   "IP address and there is no kill switch")
        elif up is None:
            r.fail(f"no {self.vpn_if} in the network shared with qBittorrent: Gluetun's tunnel "
                   "is down, or Gluetun was restarted on its own (docker compose up -d)")
        elif not up:
            r.fail(f"{self.vpn_if} exists but is down: Gluetun is reconnecting (docker logs alexandria-vpn)")
        else:
            r.ok(f"{self.vpn_if} is up in the network shared with qBittorrent and Kubo")

        ip = self.public_ip()
        if ip:
            r.ok(f"traffic leaves as {ip}" + (" (the VPN's address)" if self.vpn_mode else ""))
        elif self.vpn_mode:
            r.fail(f"no answer from {self.ip_url} through the tunnel: no internet through the VPN")
        else:
            r.warn(f"no answer from {self.ip_url}")

        if home_ip:
            if not ip:
                r.warn("can't compare with your own IP: the public IP check had no answer")
            elif ip == home_ip.strip():
                r.fail(f"{ip} is your own public IP: traffic does not go through the VPN")
            else:
                r.ok(f"differs from your own public IP ({home_ip.strip()})")
        elif self.vpn_mode:
            r.info("to compare with your own IP, add --home-ip <your IP> (README: Checking the node)")

        if not self.qb_ok:
            return
        bound = self.prefs.get("current_network_interface", "")
        if not self.vpn_mode:
            pass
        elif bound == self.vpn_if:
            r.ok(f"qBittorrent only uses {self.vpn_if}")
        elif not bound:
            r.warn(f"qBittorrent isn't bound to {self.vpn_if} yet (port-sync binds it within a "
                   "minute; docker logs alexandria-port-sync)")
        else:
            r.fail(f"qBittorrent is bound to {bound}, not {self.vpn_if}")
        seen = self.tracker_ip()
        if seen and ip:
            if seen == ip:
                r.ok(f"trackers see qBittorrent as {seen}, the same address")
            elif home_ip and seen == home_ip.strip():
                r.fail(f"trackers see qBittorrent as {seen}, your own IP")
            else:
                r.warn(f"trackers see qBittorrent as {seen}, not {ip} (normal for a moment "
                       "after the VPN reconnects)")

    def tracker_ip(self) -> str | None:
        """The external address qBittorrent last learned from trackers (5.x)."""
        try:
            state = self.qb.server_state()
        except (QbitError, requests.RequestException, ValueError):
            return None
        return state.get("last_external_address_v4") or None

    def check_qbit(self) -> None:
        r, c = self.r, self.cfg
        r.section("qBittorrent")
        try:
            self.qb.login()
            version = self.qb.version().strip()
            api = self.qb.webapi_version().strip()
        except QbitError as exc:
            r.fail(f"login as {c.qbit_user} refused ({exc}). The login comes from QBIT_USER / "
                   "QBIT_PASS in .env and is set when qBittorrent starts: run "
                   "docker compose up -d --force-recreate qbittorrent")
            return
        except requests.RequestException as exc:
            r.fail(f"not reachable at {c.qbit_url} ({exc.__class__.__name__}): "
                   "docker compose ps qbittorrent")
            return
        self.qb_ok = True
        r.ok(f"logged in as {c.qbit_user}: qBittorrent {version}, Web API {api}")
        try:
            self.prefs = self.qb.preferences()
            cats = self.qb.categories()
        except (QbitError, requests.RequestException, ValueError) as exc:
            r.fail(f"could not read its settings: {exc}")
            return
        cat = cats.get(c.category)
        if not cat:
            r.warn(f"no {c.category} category yet: the controller makes it on its first cycle")
        elif (cat.get("savePath") or "").rstrip("/") != c.complete_dir.rstrip("/"):
            r.warn(f"category {c.category} saves to {cat.get('savePath')!r}, not {c.complete_dir}")
        else:
            r.ok(f"category {c.category} saves to {c.complete_dir}")
        wanted = archival.preferences(c.complete_dir, c.incomplete_dir,
                                      getattr(c, "max_active_downloads", 5), getattr(c, "limits", {}))
        off = sorted(k for k, v in wanted.items() if k in self.prefs and not _same(self.prefs[k], v))
        if not off:
            r.ok("archival settings in place (no share limits, partial files apart, speed limits from .env)")
        else:
            r.warn(f"{len(off)} setting(s) differ from the node's: {', '.join(off[:6])}"
                   f"{' ...' if len(off) > 6 else ''} (the controller applies them when it "
                   "starts: docker compose restart archive-controller)")

    def check_kubo(self) -> None:
        r = self.r
        r.section("IPFS (Kubo)")
        try:
            version = self.kubo("version").get("Version", "?")
            ident = self.kubo("id")
        except (requests.RequestException, ValueError) as exc:
            msg = (f"RPC API at {self.cfg.ipfs_api} not reachable ({exc.__class__.__name__}): "
                   "docker compose ps ipfs")
            if self.vpn_mode:
                r.fail(msg)
            else:
                r.warn(msg + "; without the VPN set IPFS_API_URL=http://ipfs:5001")
            return
        pid = ident.get("ID") or "?"
        short = pid if len(pid) <= 16 else f"{pid[:8]}...{pid[-6:]}"
        try:
            peers = len(self.kubo("swarm/peers").get("Peers") or [])
            peer_note = f", {peers} peer(s) connected"
        except (requests.RequestException, ValueError):
            peers, peer_note = None, ""
        r.ok(f"Kubo {version} answers, peer ID {short}{peer_note}")
        if peers == 0:
            r.warn("no IPFS peers yet: normal for a few minutes after a start")

    def check_kiwix(self) -> None:
        r, c = self.r, self.cfg
        r.section("Kiwix reader")
        on_disk = sorted(os.path.relpath(p, c.complete_dir)
                         for p in kiwix_library.find_zims(c.complete_dir))
        st = read_status(self.reader_status)
        if st is None:
            r.fail("no status from the reader: is it running (docker compose ps kiwix-reader)? "
                   "If its log says it can't write the status file, run "
                   "docker compose up -d --build archive-controller")
            return
        now = self.now()
        check = _int(st.get("check_seconds"), 60)
        updated = _int(st.get("updated"), 0)
        age = now - updated
        since = _int(st.get("since"), 0)
        if age > max(3 * check, 180):
            r.fail(f"the reader last reported {_ago(age)} ago: it has stopped "
                   "(docker compose logs kiwix-reader)")
            return
        state = st.get("state", "?")
        root = st.get("zim_dir", "/data/complete").rstrip("/") + "/"
        served = sorted(b[len(root):] if b.startswith(root) else os.path.basename(b)
                        for b in st.get("book", []))
        # A book that finished (or was removed) since the reader last looked is
        # picked up on its next check, at most CHECK_SECONDS later.
        newest = _newest_mtime(c.complete_dir, on_disk)
        settling = ((newest is not None and newest > updated - check - 5)
                    or (bool(set(served) - set(on_disk)) and age <= check + 5))

        if state == "stopped":
            r.fail("the reader is shutting down (docker compose up -d kiwix-reader)")
            return
        if not on_disk and not served:
            r.warn("no finished ZIM books yet: the reader starts serving when the first one "
                   "finishes (python app.py status shows downloads)")
            return
        if served != on_disk:
            gap = f"serves {len(served)} ZIM(s), {len(on_disk)} finished on disk"
            if settling:
                r.warn(f"{gap}: a book just finished, it reloads within {check} s")
            else:
                r.fail(f"{gap}, and it hasn't reloaded (docker compose restart kiwix-reader)")
            return
        if st.get("running") != "1":
            r.fail("kiwix-serve isn't running; the reader starts it again within a minute "
                   "(docker compose logs kiwix-reader)")
            return
        http = st.get("http", "unknown")
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(since)) if since else "?"
        if http == "fail" and now - since > check + 15:
            r.fail(f"kiwix-serve is running but doesn't answer on its port (loaded {when})")
            return
        note = "" if http == "ok" else " (its answer wasn't checked yet)"
        r.ok(f"serving {len(served)} ZIM book(s), all that are finished; last reload {when}{note}")


def read_status(path: str) -> dict | None:
    """key=value lines; repeated book= lines become a list."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return None
    out: dict = {"book": []}
    for ln in lines:
        k, sep, v = ln.partition("=")
        if not sep:
            continue
        if k == "book":
            out["book"].append(v)
        else:
            out[k] = v
    return out


def _same(have, want) -> bool:
    if isinstance(want, bool) or isinstance(have, bool):
        return have == want
    if isinstance(want, (int, float)) and isinstance(have, (int, float)):
        return abs(float(have) - float(want)) < 1e-9
    return have == want


def _int(v, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _ago(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds} s"
    if seconds < 7200:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h"


def _newest_mtime(root: str, rel_paths: list[str]) -> float | None:
    times = []
    for rel in rel_paths:
        try:
            times.append(os.path.getmtime(os.path.join(root, rel)))
        except OSError:
            pass
    return max(times) if times else None


def main(cfg, args: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python app.py check", description=__doc__.split("\n\n")[0])
    ap.add_argument("--home-ip", help="your own public IP (from outside the containers), "
                                      "to check that the node's traffic doesn't use it")
    opts = ap.parse_args(args)
    print("Pharos Ember node check (reads only, changes nothing)")
    return Doctor(cfg).run(home_ip=opts.home_ip)
