"""Tests for setup_qbittorrent.py against a small fake of qBittorrent 5.2's Web API.

Run:  python3 -m unittest discover -s qbittorrent/tests -v
(standard library only; no qBittorrent or Docker needed)
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))
import setup_qbittorrent as s  # noqa: E402

TEMP = "Tmp5pass"


class FakeQbit:
    """State of a fresh qBittorrent 5.2 (linuxserver image defaults)."""

    def __init__(self):
        self.user, self.password = "admin", None          # None: temp password in use
        self.failed_logins = 0
        self.prefs = {
            "max_ratio_enabled": True, "max_ratio": 1.0,
            "max_seeding_time_enabled": False, "max_seeding_time": -1,
            "max_inactive_seeding_time_enabled": False, "max_inactive_seeding_time": -1,
            "save_path": "/downloads", "temp_path_enabled": False,
            "temp_path": "/downloads/incomplete", "preallocate_all": False,
            "queueing_enabled": True, "max_active_downloads": 3,
            "max_active_uploads": 3, "max_active_torrents": 5,
            "dont_count_slow_torrents": False, "dht": True, "pex": True, "lsd": True,
            "listen_port": 6881, "random_port": False, "upnp": True,
            "add_stopped_enabled": False, "bypass_local_auth": False,
            "current_network_interface": "", "web_ui_username": "admin",
            "dl_limit": 0, "up_limit": 0, "alt_dl_limit": 10240, "alt_up_limit": 10240,
            "scheduler_enabled": False, "schedule_from_hour": 8, "schedule_from_min": 0,
            "schedule_to_hour": 20, "schedule_to_min": 0, "scheduler_days": 0,
        }
        self.categories = {}
        self.torrents = [
            {"hash": "a" * 40, "category": "archive-seed", "state": "stoppedUP",
             "ratio_limit": 2.0, "seeding_time_limit": -2, "inactive_seeding_time_limit": -2},
            {"hash": "b" * 40, "category": "radarr", "state": "stoppedUP",
             "ratio_limit": 2.0, "seeding_time_limit": -2, "inactive_seeding_time_limit": -2},
        ]
        self.started = []


def make_handler(q: FakeQbit):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body=""):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            if code == 204 or (code == 200 and self.path.endswith("/auth/login")):
                self.send_header("Set-Cookie", "SID=ok; HttpOnly; path=/")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authed(self):
            return "SID=ok" in (self.headers.get("Cookie") or "")

        def _form(self):
            n = int(self.headers.get("Content-Length") or 0)
            return {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}

        def do_GET(self):
            path, _, query = self.path.partition("?")
            params = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
            if not self._authed():
                return self._send(403, "Forbidden")
            if path == "/api/v2/app/version":
                return self._send(200, "v5.2.0")
            if path == "/api/v2/app/webapiVersion":
                return self._send(200, "2.12.0")
            if path == "/api/v2/app/preferences":
                return self._send(200, json.dumps(q.prefs))
            if path == "/api/v2/torrents/categories":
                return self._send(200, json.dumps(q.categories))
            if path == "/api/v2/torrents/info":
                cat = params.get("category")
                return self._send(200, json.dumps(
                    [t for t in q.torrents if cat is None or t["category"] == cat]))
            self._send(404, "Not Found")

        def do_POST(self):
            form = self._form()
            if self.path == "/api/v2/auth/login":
                ok = (form.get("username") == q.user and
                      form.get("password") == (q.password or TEMP))
                if not ok:
                    q.failed_logins += 1
                return self._send(204 if ok else 401)
            if not self._authed():
                return self._send(403, "Forbidden")
            if self.path == "/api/v2/app/setPreferences":
                new = json.loads(form["json"])
                if "web_ui_username" in new:
                    q.user = new.pop("web_ui_username")
                if "web_ui_password" in new:
                    q.password = new.pop("web_ui_password")
                # like qBittorrent 5.3: an hour without its minute is ignored,
                # and speed limits are kept in whole KiB/s
                for end in ("from", "to"):
                    if (f"schedule_{end}_hour" in new) != (f"schedule_{end}_min" in new):
                        new.pop(f"schedule_{end}_hour", None)
                        new.pop(f"schedule_{end}_min", None)
                for k in ("dl_limit", "up_limit", "alt_dl_limit", "alt_up_limit"):
                    if k in new:
                        new[k] = new[k] // 1024 * 1024
                q.prefs.update({k: v for k, v in new.items() if k in q.prefs})
                return self._send(200)
            if self.path == "/api/v2/torrents/createCategory":
                if form["category"] in q.categories:
                    return self._send(409, "Conflict")
                q.categories[form["category"]] = {"name": form["category"],
                                                  "savePath": form.get("savePath", "")}
                return self._send(200)
            if self.path == "/api/v2/torrents/editCategory":
                q.categories[form["category"]]["savePath"] = form["savePath"]
                return self._send(200)
            if self.path == "/api/v2/torrents/setShareLimits":
                for t in q.torrents:
                    if t["hash"] in form["hashes"].split("|"):
                        t["ratio_limit"] = float(form["ratioLimit"])
                        t["seeding_time_limit"] = int(form["seedingTimeLimit"])
                        t["inactive_seeding_time_limit"] = int(form["inactiveSeedingTimeLimit"])
                return self._send(200)
            if self.path == "/api/v2/torrents/start":
                for t in q.torrents:
                    if t["hash"] in form["hashes"].split("|"):
                        t["state"] = "stalledUP"
                        q.started.append(t["hash"])
                return self._send(200)
            self._send(404, "Not Found")
    return H


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.q = FakeQbit()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.q))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.tmp = tempfile.TemporaryDirectory()
        self.env = os.path.join(self.tmp.name, ".env")
        with open(self.env, "w") as fh:
            fh.write(f"QBIT_URL={self.url}\nQBIT_USER=colin\nQBIT_PASS='node-pass-1'  \n"
                     "MAX_STORAGE_GB=400   # quota\nTORRENT_PORT=51413\n")
        self.saved_env = {k: os.environ.pop(k) for k in list(os.environ)
                          if k.startswith("QBIT_") or k in ("TORRENT_PORT", "DOWNLOADS_DIR")}

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()
        os.environ.update(self.saved_env)

    def run_setup(self, *extra):
        return s.main(["--env-file", self.env, "-q", *extra])

    def test_env_file_parsing(self):
        env = s.read_env_file(self.env)
        self.assertEqual(env["QBIT_PASS"], "node-pass-1")
        self.assertEqual(env["MAX_STORAGE_GB"], "400")

    def test_check_changes_nothing(self):
        self.assertEqual(self.run_setup("--temp-pass", TEMP, "--check"), 0)
        self.assertIsNone(self.q.password)
        self.assertTrue(self.q.prefs["max_ratio_enabled"])
        self.assertEqual(self.q.categories, {})

    def test_first_run_then_idempotent(self):
        self.assertEqual(self.run_setup("--temp-pass", TEMP), 0)
        self.assertEqual((self.q.user, self.q.password), ("colin", "node-pass-1"))
        p = self.q.prefs
        self.assertFalse(p["max_ratio_enabled"])
        self.assertEqual(p["max_ratio"], -1)
        self.assertTrue(p["temp_path_enabled"])
        self.assertEqual(p["temp_path"], "/downloads/incomplete")
        self.assertEqual(p["save_path"], "/downloads/complete")
        self.assertTrue(p["preallocate_all"])
        self.assertEqual(p["listen_port"], 51413)
        self.assertEqual(self.q.categories["archive-seed"]["savePath"], "/downloads/complete")
        arch, arr = self.q.torrents
        self.assertEqual((arch["ratio_limit"], arch["seeding_time_limit"],
                          arch["inactive_seeding_time_limit"]), (-1, -1, -1))
        self.assertEqual(arr["ratio_limit"], 2.0)      # other categories untouched
        self.assertEqual(self.q.started, [])           # restart only on request
        before = json.dumps([self.q.prefs, self.q.categories, self.q.torrents], sort_keys=True)
        fails = self.q.failed_logins
        self.assertEqual(self.run_setup(), 0)          # second run: no temp password needed
        after = json.dumps([self.q.prefs, self.q.categories, self.q.torrents], sort_keys=True)
        self.assertEqual(before, after)
        self.assertEqual(self.q.failed_logins, fails)  # no wasted logins (they lead to bans)

    def test_speed_limits_from_env(self):
        with open(self.env, "a") as fh:
            fh.write("QBIT_DOWNLOAD_LIMIT=40Mbit\nQBIT_UPLOAD_LIMIT=1024   # KiB/s\n"
                     "QBIT_ALT_DOWNLOAD_LIMIT=2MiB\nQBIT_ALT_UPLOAD_LIMIT=256\n"
                     "QBIT_ALT_SCHEDULE=17:30-23:00\nQBIT_ALT_DAYS=weekdays\n")
        self.assertEqual(self.run_setup("--temp-pass", TEMP), 0)
        p = self.q.prefs
        self.assertEqual((p["dl_limit"], p["up_limit"]), (4883 * 1024, 1024 * 1024))
        self.assertEqual((p["alt_dl_limit"], p["alt_up_limit"]), (2 * 1024 * 1024, 256 * 1024))
        self.assertTrue(p["scheduler_enabled"])
        self.assertEqual((p["schedule_from_hour"], p["schedule_from_min"],
                          p["schedule_to_hour"], p["schedule_to_min"], p["scheduler_days"]),
                         (17, 30, 23, 0, 1))
        self.assertEqual(self.run_setup(), 0)          # second run: nothing to change
        # removing the lines from .env removes the limits again
        with open(self.env) as fh:
            kept = [line for line in fh if not line.startswith("QBIT_") or "LIMIT" not in line
                    and "ALT_" not in line]
        with open(self.env, "w") as fh:
            fh.writelines(kept)
        self.assertEqual(self.run_setup(), 0)
        p = self.q.prefs
        self.assertEqual((p["dl_limit"], p["up_limit"], p["alt_dl_limit"], p["alt_up_limit"]),
                         (0, 0, 0, 0))
        self.assertFalse(p["scheduler_enabled"])

    def test_bad_speed_limit_fails_cleanly(self):
        with open(self.env, "a") as fh:
            fh.write("QBIT_UPLOAD_LIMIT=fast\n")
        self.assertEqual(self.run_setup("--temp-pass", TEMP), 1)
        self.assertIsNone(self.q.password)             # nothing was touched

    def test_restart_stopped_only_in_category(self):
        self.assertEqual(self.run_setup("--temp-pass", TEMP, "--restart-stopped"), 0)
        self.assertEqual(self.q.started, ["a" * 40])

    def test_vpn_interface(self):
        os.environ["QBIT_BIND_INTERFACE"] = "tun0"
        try:
            self.assertEqual(self.run_setup("--temp-pass", TEMP), 0)
        finally:
            del os.environ["QBIT_BIND_INTERFACE"]
        self.assertEqual(self.q.prefs["current_network_interface"], "tun0")

    def test_category_folder_fixed(self):
        self.q.categories["archive-seed"] = {"name": "archive-seed", "savePath": "/elsewhere"}
        self.assertEqual(self.run_setup("--temp-pass", TEMP), 0)
        self.assertEqual(self.q.categories["archive-seed"]["savePath"], "/downloads/complete")

    def test_temp_password_from_docker_logs(self):
        fake_bin = os.path.join(self.tmp.name, "bin")
        os.mkdir(fake_bin)
        exe = os.path.join(fake_bin, "docker")
        with open(exe, "w") as fh:
            fh.write("#!/bin/sh\necho 'A temporary password is provided for this session: old1'\n"
                     f"echo 'A temporary password is provided for this session: {TEMP}'\n")
        os.chmod(exe, 0o755)
        path = os.environ["PATH"]
        os.environ["PATH"] = fake_bin + os.pathsep + path
        try:
            self.assertEqual(self.run_setup(), 0)
        finally:
            os.environ["PATH"] = path
        self.assertEqual(self.q.password, "node-pass-1")

    def test_no_password_found_fails_cleanly(self):
        self.assertEqual(self.run_setup("--container", "no-such-container-x"), 1)
        self.assertIsNone(self.q.password)
        self.assertEqual(self.q.failed_logins, 1)


if __name__ == "__main__":
    unittest.main()
