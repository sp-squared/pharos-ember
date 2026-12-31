#!/usr/bin/env python3
"""Configure qBittorrent for long-term archival seeding (New Alexandria node).

Safe to run as often as you like: it reads the current settings first and only
changes what differs, so a second run reports "nothing to change".

What it does, through qBittorrent's Web API (v2):
  1. Logs in with QBIT_USER / QBIT_PASS. On a fresh install that fails, so it
     logs in once with the temporary password qBittorrent prints on first start
     (read from `docker logs`, or QBIT_TEMP_PASS) and replaces it with yours.
  2. Turns off every global share limit (ratio, seeding time, inactive time),
     so nothing is ever stopped or removed for seeding "enough".
  3. Keeps unfinished downloads in INCOMPLETE_DIR, finished ones in
     COMPLETE_DIR, and pre-allocates disk space up front.
  4. Creates the ARCHIVE_CATEGORY category (default "archive-seed"). *arr apps
     only manage their own categories, so they leave these torrents alone.
  5. Pins "no limit" on every torrent already in that category, so turning the
     global limits back on later can't stop them either.
  6. Sets the download and upload speed limits from .env (QBIT_DOWNLOAD_LIMIT,
     QBIT_UPLOAD_LIMIT, and slower limits for set hours with QBIT_ALT_*; see
     controller/bandwidth.py). The controller applies the same limits each time
     it starts, so this script is only needed to see or apply them right away.

Only the Python standard library is used (3.8+), so it runs on the host
(Linux, macOS or Windows) with no installs.

    python3 qbittorrent/setup_qbittorrent.py --env-file .env
    python3 qbittorrent/setup_qbittorrent.py --env-file .env --check   # show, change nothing
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import subprocess
import time
import sys
import urllib.error
import urllib.parse
import urllib.request

# The speed-limit settings are shared with the controller, which applies them
# at every start; they live in controller/bandwidth.py (standard library only).
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "controller"))
import bandwidth  # noqa: E402

TEMP_PASS_RE = re.compile(r"temporary password is provided for this session:\s*(\S+)")
NO_LIMIT = -1          # per-torrent and global value for "no limit"


# --------------------------------------------------------------------- config
def read_env_file(path: str) -> dict:
    """KEY=VALUE lines; '#' starts a comment; quotes around values are removed."""
    out = {}
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            val = val.strip()
            if val[:1] in ("'", '"') and val[-1:] == val[:1] and len(val) >= 2:
                val = val[1:-1]
            else:
                val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
            out[key] = val
    return out


def build_config(args) -> dict:
    env = {}
    if args.env_file:
        env.update(read_env_file(args.env_file))
    env.update({k: v for k, v in os.environ.items() if v != ""})   # real env wins

    def get(key, default=""):
        val = env.get(key, "")
        return val if val != "" else default

    downloads = get("DOWNLOADS_DIR", "/downloads").rstrip("/") or "/downloads"
    cfg = {
        "url": (args.url or get("QBIT_URL", "http://localhost:8080")).rstrip("/"),
        "user": get("QBIT_USER", "admin"),
        "password": get("QBIT_PASS"),
        "temp_pass": args.temp_pass or get("QBIT_TEMP_PASS"),
        "container": args.container or get("QBIT_CONTAINER", "alexandria-p2p"),
        "category": get("ARCHIVE_CATEGORY", "archive-seed"),
        # paths as qBittorrent sees them (inside its container)
        "complete_dir": get("COMPLETE_DIR", downloads + "/complete"),
        "incomplete_dir": get("INCOMPLETE_DIR", downloads + "/incomplete"),
        "port": int(get("TORRENT_PORT", "6881")),
        "interface": get("QBIT_BIND_INTERFACE"),    # e.g. tun0 behind Gluetun
        "max_downloads": int(get("QBIT_MAX_ACTIVE_DOWNLOADS", "5")),
        "limits": bandwidth.preferences(get),        # speed limits; 0 = none
    }
    return cfg


def wanted_preferences(cfg: dict) -> dict:
    """The settings this node needs. Keys a qBittorrent version doesn't know are skipped."""
    prefs = {
        # never stop or remove a torrent for having seeded enough, dead swarm or not
        "max_ratio_enabled": False,
        "max_ratio": NO_LIMIT,
        "max_seeding_time_enabled": False,
        "max_seeding_time": NO_LIMIT,
        "max_inactive_seeding_time_enabled": False,
        "max_inactive_seeding_time": NO_LIMIT,
        # partial files live apart from finished ones; space is claimed up front
        "save_path": cfg["complete_dir"],
        "temp_path_enabled": True,
        "temp_path": cfg["incomplete_dir"],
        "preallocate_all": True,
        # a few downloads at a time, but every finished torrent keeps seeding
        "queueing_enabled": True,
        "max_active_downloads": cfg["max_downloads"],
        "max_active_uploads": NO_LIMIT,
        "max_active_torrents": NO_LIMIT,
        "dont_count_slow_torrents": True,
        # find peers of quiet swarms without trackers
        "dht": True,
        "pex": True,
        "lsd": True,
        # fixed port that docker publishes; no UPnP inside a container
        "listen_port": cfg["port"],
        "random_port": False,
        "upnp": False,
        # new torrents start right away (key name changed in qBittorrent 5.0)
        "start_paused_enabled": False,
        "add_stopped_enabled": False,
        # the WebUI always asks for the password, also from this machine
        "bypass_local_auth": False,
    }
    # download/upload speed limits from .env (bytes/s, 0 = no limit), with the
    # optional schedule for the slower "alternative" limits
    prefs.update(cfg["limits"])
    if cfg["interface"]:
        # second kill switch behind a VPN: only ever use this interface
        prefs["current_network_interface"] = cfg["interface"]
    return prefs


# --------------------------------------------------------------------- client
class QbitError(RuntimeError):
    pass


class Client:
    def __init__(self, url: str, timeout: float = 20):
        self.url, self.timeout = url, timeout
        jar = http.cookiejar.CookieJar()
        # talk to the WebUI directly, never through an HTTP(S) proxy
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))

    def request(self, method: str, path: str, data: dict | None = None,
                params: dict | None = None):
        url = f"{self.url}/api/v2/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        # qBittorrent's CSRF check wants Referer/Origin to match its own address
        req = urllib.request.Request(url, data=body, method=method,
                                     headers={"Referer": self.url, "Origin": self.url})
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError) as exc:
            raise QbitError(f"can't reach qBittorrent at {self.url} ({exc})") from exc

    def call(self, method: str, path: str, **kw) -> str:
        status, text = self.request(method, path, **kw)
        if status >= 400:
            raise QbitError(f"{path}: HTTP {status} {text.strip()[:160]}")
        return text

    def login(self, user: str, password: str) -> bool:
        status, text = self.request("POST", "auth/login",
                                    data={"username": user, "password": password})
        if status == 403 and "banned" in text.lower():
            raise QbitError("qBittorrent has banned this address after too many failed "
                            "logins. Wait for the ban to end (1 hour by default) or "
                            "restart the container, then run this again.")
        # 4.x/5.0-5.1 answer 200 "Ok." or "Fails."; 5.2+ answer 204 or 401
        return status in (200, 204) and text.strip() != "Fails."

    def preferences(self) -> dict:
        return json.loads(self.call("GET", "app/preferences"))

    def set_preferences(self, prefs: dict) -> None:
        self.call("POST", "app/setPreferences", data={"json": json.dumps(prefs)})


# --------------------------------------------------------------------- steps
def temp_password_from_docker(container: str, wait_seconds: int = 60) -> str:
    """Read the first-start password from `docker logs`. A container that has
    only just started may not have printed it yet, so keep looking a while."""
    deadline = time.time() + wait_seconds
    while True:
        try:
            # The logs hold emoji and box drawing; on Windows the default
            # code page (cp1252) can't decode them, so read them as UTF-8.
            out = subprocess.run(["docker", "logs", container], capture_output=True,
                                 text=True, encoding="utf-8", errors="replace", timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        found = TEMP_PASS_RE.findall((out.stdout or "") + (out.stderr or ""))
        if found:
            return found[-1]                 # newest start wins
        if time.time() >= deadline:
            return ""
        time.sleep(3)


def log_in(qb: Client, cfg: dict, check: bool, say) -> bool:
    """Returns True when the WebUI login had to be changed (or would be, in --check)."""
    if not cfg["password"]:
        raise QbitError("QBIT_PASS is empty. Set it in .env first.")
    if len(cfg["password"]) < 6:
        raise QbitError("QBIT_PASS must be at least 6 characters (qBittorrent's minimum).")

    if qb.login(cfg["user"], cfg["password"]):
        say(f"login: {cfg['user']} with the password from .env works")
        return False

    temp = cfg["temp_pass"] or temp_password_from_docker(cfg["container"])
    if not temp:
        raise QbitError(
            "the login from .env was refused and no first-start password was found. "
            f"Check `docker logs {cfg['container']}` for the line with the temporary "
            "password and pass it with --temp-pass, or fix QBIT_USER/QBIT_PASS.")
    if not qb.login("admin", temp):
        raise QbitError(
            "both the .env login and the first-start password were refused. The "
            "temporary password changes on every restart; if you changed the password "
            "in the WebUI by hand, put that one in QBIT_PASS.")
    if check:
        say(f"login: first-start password works; would replace it with {cfg['user']} "
            "and the password from .env")
        return True
    qb.set_preferences({"web_ui_username": cfg["user"], "web_ui_password": cfg["password"]})
    fresh = Client(cfg["url"])
    if not fresh.login(cfg["user"], cfg["password"]):
        raise QbitError("set the new WebUI login, but logging in with it failed")
    qb.opener = fresh.opener
    say(f"login: replaced the first-start password with {cfg['user']} and the password from .env")
    return True


def apply_preferences(qb: Client, cfg: dict, check: bool, say) -> int:
    current = qb.preferences()
    changes, unsupported = {}, []
    for key, want in wanted_preferences(cfg).items():
        if key not in current:
            unsupported.append(key)
            continue
        have = current[key]
        same = (abs(float(have) - float(want)) < 1e-9
                if isinstance(want, (int, float)) and not isinstance(want, bool)
                and isinstance(have, (int, float)) and not isinstance(have, bool)
                else have == want)
        if not same:
            changes[key] = want
            say(f"setting {key}: {have!r} -> {want!r}")
    for key in unsupported:
        say(f"(this qBittorrent version has no {key}; skipped)")
    if any(k in changes for k in bandwidth.SCHEDULE_KEYS):
        # qBittorrent ignores an hour sent without its minute, so send them all
        wanted = wanted_preferences(cfg)
        changes.update({k: wanted[k] for k in bandwidth.SCHEDULE_KEYS
                        if k in wanted and k in current})
    if changes and not check:
        qb.set_preferences(changes)
        after = qb.preferences()
        wrong = {k: after.get(k) for k, v in changes.items() if after.get(k) != v
                 and not (isinstance(v, (int, float)) and not isinstance(v, bool)
                          and isinstance(after.get(k), (int, float))
                          and abs(float(after.get(k)) - float(v)) < 1e-9)}
        if wrong:
            raise QbitError(f"qBittorrent did not keep these settings: {wrong}")
    return len(changes)


def ensure_category(qb: Client, cfg: dict, check: bool, say) -> int:
    name, path = cfg["category"], cfg["complete_dir"]
    cats = json.loads(qb.call("GET", "torrents/categories") or "{}")
    if name not in cats:
        say(f"category {name}: creating, saved under {path}")
        if not check:
            qb.call("POST", "torrents/createCategory", data={"category": name, "savePath": path})
        return 1
    if (cats[name].get("savePath") or "").rstrip("/") != path.rstrip("/"):
        say(f"category {name}: folder {cats[name].get('savePath')!r} -> {path!r}")
        if not check:
            qb.call("POST", "torrents/editCategory", data={"category": name, "savePath": path})
        return 1
    return 0


def pin_no_limits(qb: Client, cfg: dict, check: bool, say) -> int:
    torrents = json.loads(qb.call("GET", "torrents/info", params={"category": cfg["category"]}))
    keys = ("ratio_limit", "seeding_time_limit", "inactive_seeding_time_limit")
    todo = [t["hash"] for t in torrents
            if any(k in t and t[k] != NO_LIMIT for k in keys)]
    if todo:
        say(f"share limits: setting 'no limit' on {len(todo)} torrent(s) in {cfg['category']}")
        if not check:
            qb.call("POST", "torrents/setShareLimits", data={
                "hashes": "|".join(todo), "ratioLimit": NO_LIMIT,
                "seedingTimeLimit": NO_LIMIT, "inactiveSeedingTimeLimit": NO_LIMIT})
    return len(todo)


def restart_stopped(qb: Client, cfg: dict, check: bool, say) -> int:
    """Finished torrents in the category that sit stopped (for example by an old ratio limit)."""
    torrents = json.loads(qb.call("GET", "torrents/info", params={"category": cfg["category"]}))
    todo = [t["hash"] for t in torrents if t.get("state") in ("pausedUP", "stoppedUP")]
    if todo:
        say(f"restarting {len(todo)} finished, stopped torrent(s) in {cfg['category']}")
        if not check:
            status, _ = qb.request("POST", "torrents/start", data={"hashes": "|".join(todo)})
            if status == 404:                                 # qBittorrent 4.x
                qb.call("POST", "torrents/resume", data={"hashes": "|".join(todo)})
            elif status >= 400:
                raise QbitError(f"torrents/start: HTTP {status}")
    return len(todo)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    default_env = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, ".env")
    ap.add_argument("--env-file", default=default_env if os.path.exists(default_env) else None,
                    help="read settings from this .env (default: the node's .env, if any)")
    ap.add_argument("--url", help="WebUI address (default QBIT_URL or http://localhost:8080)")
    ap.add_argument("--container", help="container to read the first-start password from "
                                        "(default QBIT_CONTAINER or alexandria-p2p)")
    ap.add_argument("--temp-pass", help="the first-start password, if docker logs can't be read")
    ap.add_argument("--check", action="store_true", help="show what would change, change nothing")
    ap.add_argument("--restart-stopped", action="store_true",
                    help="also restart finished torrents in the category that are stopped")
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args(argv)

    say = (lambda *_: None) if args.quiet else (lambda msg: print(msg, flush=True))
    try:
        cfg = build_config(args)
        if args.env_file:
            say(f"settings from {os.path.normpath(args.env_file)}")
        qb = Client(cfg["url"])
        say(f"qBittorrent at {cfg['url']}")
        changed = int(log_in(qb, cfg, args.check, say))
        say(f"version {qb.call('GET', 'app/version').strip()}, "
            f"Web API {qb.call('GET', 'app/webapiVersion').strip()}")
        changed += apply_preferences(qb, cfg, args.check, say)
        say(f"speed limits: {bandwidth.describe(cfg['limits'])}")
        changed += ensure_category(qb, cfg, args.check, say)
        changed += pin_no_limits(qb, cfg, args.check, say)
        if args.restart_stopped:
            changed += restart_stopped(qb, cfg, args.check, say)
    except (QbitError, bandwidth.BandwidthError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if changed == 0:
        say("nothing to change: qBittorrent is already set up for archival seeding")
    elif args.check:
        say(f"{changed} change(s) would be made (run without --check to apply)")
    else:
        say(f"done: {changed} change(s) applied")
    return 0


if __name__ == "__main__":
    sys.exit(main())
