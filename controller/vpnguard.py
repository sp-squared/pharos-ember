"""VPN guard: stops every torrent in qBittorrent while the VPN is down.

This is a fourth layer on top of the network kill switch (gluetun/NOTES.md).
Gluetun's firewall and the shared network namespace already keep torrent
traffic from leaving outside the tunnel; the guard makes the state visible and
deliberate. qBittorrent doesn't sit there retrying peers on a dead tunnel, the
controller adds nothing while it lasts, and it shows in the logs and in
`python app.py events` / `python app.py vpn`.

Every VPN_GUARD_INTERVAL_SECONDS (15) it checks, from inside Gluetun's network
namespace (the controller shares it):

  1. the tunnel interface (VPN_INTERFACE, tun0) exists and is up, and
  2. Gluetun's own health server (127.0.0.1:9999, the one Docker's healthcheck
     asks) answers "healthy". No answer at all means Gluetun is gone.

If either fails for VPN_GUARD_GRACE_SECONDS (30) in a row, it stops every
running torrent, its own and yours, and tags them `alexandria-vpn-hold`. When
the tunnel is back it starts exactly those again and removes the tag. The tag
lives in qBittorrent, so a controller restart in between still releases them.

With the tunnel up it also checks qBittorrent itself (port-sync does the same
every 60 s; this is the second pair of eyes):

  3. qBittorrent is bound to the tunnel interface. If not, it binds it (and
     turns UPnP off); if qBittorrent refuses, it holds.
  4. With VPN_PORT_FORWARDING=on: qBittorrent listens on the port Gluetun
     forwarded (FORWARDED_PORT_FILE). A mismatch is fixed on the spot. If it
     can't be fixed, or Gluetun has written no port for
     PORT_FORWARD_GRACE_SECONDS (300), PORT_FORWARD_GUARD decides: stop (hold
     the torrents until a port is set, the default) or warn (keep seeding,
     log it).

Turn it off with VPN_GUARD=false; docker-compose.novpn.yml does, because
there is no tunnel to check there.
"""
from __future__ import annotations

import fcntl
import logging
import socket
import struct
import threading
import time
from dataclasses import dataclass, field

import requests

from qbit import QbitError

log = logging.getLogger("alexandria.vpnguard")

HOLD_TAG = "alexandria-vpn-hold"
# qBittorrent 5 says stopped*, 4.x paused*: already not moving any data
STOPPED_STATES = {"stoppedUP", "stoppedDL", "pausedUP", "pausedDL"}
PORT_ACTIONS = ("stop", "warn")

_SIOCGIFFLAGS = 0x8913
_IFF_UP = 0x1


def interface_up(name: str) -> bool:
    """True if the network interface exists and is up, in this process's
    network namespace (which, for the controller, is Gluetun's)."""
    ifreq = struct.pack("16sH22s", name.encode()[:15], 0, b"\0" * 22)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            out = fcntl.ioctl(s.fileno(), _SIOCGIFFLAGS, ifreq)
    except OSError:                      # ENODEV: no such interface
        return False
    flags = struct.unpack_from("H", out, 16)[0]
    return bool(flags & _IFF_UP)


def read_forwarded_port(path: str) -> int | None:
    """The port Gluetun wrote, or None. Gluetun writes one port, or several
    separated by commas; qBittorrent listens on the first (as port-sync)."""
    try:
        with open(path, encoding="utf-8") as fh:
            first = fh.readline()
    except OSError:
        return None
    digits = "".join(ch for ch in first.split(",")[0] if ch.isdigit())
    if not digits:
        return None
    port = int(digits)
    return port if 0 < port < 65536 else None


def _tags(t: dict) -> set[str]:
    return {x.strip() for x in (t.get("tags") or "").split(",") if x.strip()}


@dataclass
class GuardSettings:
    interface: str = "tun0"
    health_url: str = "http://127.0.0.1:9999"
    grace: float = 30
    port_forwarding: bool = False
    port_file: str = "/gluetun/forwarded_port"
    port_grace: float = 300
    port_action: str = "stop"
    health_timeout: float = 5

    def __post_init__(self):
        self.port_action = (self.port_action or "stop").lower()
        if self.port_action not in PORT_ACTIONS:
            raise ValueError(f"PORT_FORWARD_GUARD must be one of {', '.join(PORT_ACTIONS)}")


@dataclass
class Report:
    """What `python app.py vpn` prints: a read-only look, nothing changed."""
    tunnel_problem: str | None = None
    qbit_interface: str | None = None
    qbit_port: int | None = None
    forwarded_port: int | None = None
    held: list[str] = field(default_factory=list)
    qbit_error: str | None = None


class VpnGuard:
    def __init__(self, qb, settings: GuardSettings | None = None, *, now=time.time,
                 http: requests.Session | None = None, iface_up=interface_up,
                 read_port=read_forwarded_port, on_event=None):
        self.qb, self.s = qb, settings or GuardSettings()
        self.now, self.iface_up, self.read_port = now, iface_up, read_port
        if http is None:
            http = requests.Session()
            http.trust_env = False        # 127.0.0.1 only: never through a proxy setting
        self.http = http
        self.on_event = on_event or (lambda event, detail: None)
        self.held = False                 # read by the main loop to skip cycles
        self.reason = ""
        self.down_since: float | None = None
        self.port_missing_since: float | None = None
        self._warned: str | None = None
        self._startup = True              # look for tags left by an earlier run

    # ---------------------------------------------------------------- checks
    def tunnel_problem(self) -> str | None:
        """None when the tunnel is up, else a short reason."""
        if not self.iface_up(self.s.interface):
            return f"VPN interface {self.s.interface} is missing or down"
        try:
            r = self.http.get(self.s.health_url, timeout=self.s.health_timeout)
        except requests.RequestException:
            return "Gluetun's health check isn't answering (VPN gateway stopped or restarting)"
        if r.status_code != 200:
            detail = (r.text or "").strip().splitlines()[0][:120] if (r.text or "").strip() else ""
            return "Gluetun reports the tunnel unhealthy" + (f": {detail}" if detail else "")
        return None

    def qbit_problems(self, t: float) -> list[str]:
        """With the tunnel up: keep qBittorrent on the tunnel and on the
        forwarded port. Returns the problems that should hold the torrents."""
        s = self.s
        problems: list[str] = []
        prefs = self.qb.preferences()

        if prefs.get("current_network_interface") != s.interface:
            was = prefs.get("current_network_interface") or "any"
            self.qb.set_preferences({"current_network_interface": s.interface, "upnp": False})
            prefs = self.qb.preferences()
            if prefs.get("current_network_interface") != s.interface:
                problems.append(f"qBittorrent isn't bound to {s.interface} and refused the change")
            else:
                log.warning("bound qBittorrent to %s (was %s)", s.interface, was)
                self.on_event("vpn-fix", f"bound qBittorrent to {s.interface} (was {was})")

        if s.port_forwarding:
            port_problem = None
            want = self.read_port(s.port_file)
            if want is None:
                self.port_missing_since = self.port_missing_since or t
                waited = t - self.port_missing_since
                if waited >= s.port_grace:
                    port_problem = (f"Gluetun has written no forwarded port to {s.port_file} "
                                    f"for {int(waited // 60)} min")
            else:
                self.port_missing_since = None
                have = prefs.get("listen_port")
                if have != want:
                    self.qb.set_preferences({"listen_port": want, "random_port": False})
                    if self.qb.preferences().get("listen_port") != want:
                        port_problem = (f"qBittorrent listens on {have}, not the forwarded "
                                        f"port {want}, and refused the change")
                    else:
                        log.warning("set qBittorrent's port to the forwarded port %s (was %s)",
                                    want, have)
                        self.on_event("vpn-fix", f"listen port {have} -> forwarded {want}")
            if port_problem and s.port_action == "stop":
                problems.append(port_problem)
            elif port_problem:
                if self._warned != port_problem:
                    log.warning("%s (PORT_FORWARD_GUARD=warn: still seeding)", port_problem)
                    self._warned = port_problem
            else:
                self._warned = None
        return problems

    # ---------------------------------------------------------------- one step
    def step(self) -> str:
        """One check. Returns "hold", "release", "wait" or "ok"."""
        t = self.now()
        tunnel = self.tunnel_problem()
        if tunnel:
            self.down_since = self.down_since or t
            if t - self.down_since >= self.s.grace:
                self.hold(tunnel)
                return "hold"
            if self.held:                 # still down: keep everything stopped
                self.hold(self.reason)
            else:
                log.info("%s; stopping torrents if it lasts %ds", tunnel, self.s.grace)
            return "wait"

        if self.down_since is not None:
            log.info("VPN tunnel is up again after %ds", int(t - self.down_since))
        self.down_since = None
        problems = self.qbit_problems(t)
        if problems:
            self.hold("; ".join(problems))
            return "hold"
        if self.held or self._startup:
            released = self.release()
            self._startup = False
            if released:
                return "release"
        return "ok"

    # ---------------------------------------------------------------- actions
    def hold(self, reason: str) -> list[str]:
        """Stop every torrent that is moving data and tag it, so release()
        starts exactly those again. Safe to call again while held."""
        everything = self.qb.torrents()
        moving = [t for t in everything if t.get("state") not in STOPPED_STATES]
        hashes = [t["hash"] for t in moving]
        if hashes:
            self.qb.add_tags(hashes, [HOLD_TAG])
            self.qb.stop(hashes)
        if not self.held:
            log.warning("VPN guard: stopped %d torrent(s): %s", len(hashes), reason)
            self.on_event("vpn-hold", f"{len(hashes)} stopped: {reason}"[:300])
        elif hashes:
            log.warning("VPN guard: stopped %d more torrent(s) that started during the hold",
                        len(hashes))
        self.held, self.reason = True, reason
        return hashes

    def release(self) -> list[str]:
        tagged = [t["hash"] for t in self.qb.torrents() if HOLD_TAG in _tags(t)]
        if tagged:
            self.qb.start(tagged)
            self.qb.remove_tags(tagged, [HOLD_TAG])
            log.info("VPN guard: VPN is fine, started %d held torrent(s) again", len(tagged))
            self.on_event("vpn-release", f"{len(tagged)} started again")
        self.held, self.reason = False, ""
        return tagged

    # ---------------------------------------------------------------- loop
    def run(self, stop: threading.Event, interval: float = 15) -> None:
        log.info("VPN guard on: checking %s and Gluetun every %ds", self.s.interface, interval)
        while not stop.is_set():
            try:
                self.step()
            except (QbitError, requests.RequestException) as exc:
                log.warning("VPN guard: can't reach qBittorrent (%s)", exc)
            except Exception:
                log.exception("VPN guard check failed")
            stop.wait(interval)

    def report(self) -> Report:
        rep = Report(tunnel_problem=self.tunnel_problem())
        if self.s.port_forwarding:
            rep.forwarded_port = self.read_port(self.s.port_file)
        try:
            prefs = self.qb.preferences()
            rep.qbit_interface = prefs.get("current_network_interface") or ""
            rep.qbit_port = prefs.get("listen_port")
            rep.held = [t.get("name") or t["hash"] for t in self.qb.torrents()
                        if HOLD_TAG in _tags(t)]
        except (QbitError, requests.RequestException) as exc:
            rep.qbit_error = str(exc)
        return rep
