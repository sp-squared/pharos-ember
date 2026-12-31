"""Tests for webui_login.py, which writes the WebUI login into qBittorrent.conf
before qBittorrent starts.

Run:  python3 -m unittest discover -s qbittorrent/tests -v
The format was checked against the linuxserver qBittorrent 5.3.2 image: a
password written by this script logs in (HTTP 204), on a fresh volume and
after qBittorrent moved the login to its [WebUI] section.
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))
import webui_login as w  # noqa: E402

# /defaults/qBittorrent.conf from linuxserver/qbittorrent:5.3.2_v2.1.3-ls497
IMAGE_DEFAULTS = """[AutoRun]
enabled=false
program=

[LegalNotice]
Accepted=true

[Preferences]
Connection\\UPnP=false
Connection\\PortRangeMin=6881
Downloads\\SavePath=/downloads/
Downloads\\ScanDirsV2=@Variant(\\0\\0\\0\\x1c\\0\\0\\0\\0)
Downloads\\TempPath=/downloads/incomplete/
WebUI\\Address=*
WebUI\\ServerDomains=*
"""

# What qBittorrent 5.3 leaves after its first start (settings migration 12)
MIGRATED = """[BitTorrent]
Session\\Port=6881

[Meta]
MigrationVersion=12

[Preferences]
Connection\\ResolvePeerCountries=true

[WebUI]
Address=*
Password_PBKDF2="@ByteArray(ARQ77eY1NUZaQsuDHbIMCA==:0WMRkYTUWVT9wVvdDtHAjU9b3b7uB8NR1Gur2hWQmFuLOkLiR5OAA3nVxaoyp4mLCr9jC8SD7I2+1n1dwKNE+A==)"
ServerDomains=*
Username=admin
"""


class WebuiLoginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conf = os.path.join(self.tmp.name, "config", "qBittorrent", "qBittorrent.conf")
        self.defaults = os.path.join(self.tmp.name, "defaults.conf")
        with open(self.defaults, "w", encoding="utf-8") as fh:
            fh.write(IMAGE_DEFAULTS)
        w.CONF, w.DEFAULTS = self.conf, self.defaults

    def tearDown(self):
        self.tmp.cleanup()

    def run_login(self, password, user="admin"):
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = w.run({"QBIT_USER": user, "QBIT_PASS": password})
        return result, buf.getvalue()

    def read(self):
        with open(self.conf, encoding="utf-8") as fh:
            return fh.read()

    def write(self, text):
        os.makedirs(os.path.dirname(self.conf), exist_ok=True)
        with open(self.conf, "w", encoding="utf-8") as fh:
            fh.write(text)

    def login_in_file(self):
        lines = self.read().splitlines(keepends=True)
        section, user_key, pass_key = w.login_place(lines)
        values = w.read_values(lines, section)
        return section, values.get(user_key), values.get(pass_key)

    def test_hash_format_is_qbittorrents(self):
        value = w.hash_value("secret pass", salt=b"\x01" * 16)
        m = w.HASH_RE.match(value)
        self.assertIsNotNone(m)
        salt, key = base64.b64decode(m.group(1)), base64.b64decode(m.group(2))
        self.assertEqual(salt, b"\x01" * 16)
        self.assertEqual(key, hashlib.pbkdf2_hmac("sha512", b"secret pass", salt, 100000, 64))
        self.assertTrue(w.matches(value, "secret pass"))
        self.assertFalse(w.matches(value, "other pass"))
        self.assertFalse(w.matches("garbage", "secret pass"))
        self.assertFalse(w.matches(None, "secret pass"))

    def test_first_start_uses_image_defaults(self):
        result, out = self.run_login("correct horse 42")
        self.assertEqual(result, "written")
        text = self.read()
        # the image's own settings are kept, so it won't copy its defaults over ours
        self.assertIn("[LegalNotice]\nAccepted=true", text)
        self.assertIn("WebUI\\Address=*", text)
        section, user, stored = self.login_in_file()
        self.assertEqual(section, "[Preferences]")
        self.assertEqual(user, "admin")
        self.assertTrue(w.matches(stored, "correct horse 42"))
        self.assertNotIn("correct horse 42", text + out)        # never in the file or the log
        # the new keys sit inside [Preferences], before the end of the file
        prefs = text.split("[Preferences]", 1)[1]
        self.assertIn("WebUI\\Password_PBKDF2=", prefs)

    def test_second_start_changes_nothing(self):
        self.run_login("correct horse 42")
        before = self.read()
        result, out = self.run_login("correct horse 42")
        self.assertEqual(result, "unchanged")
        self.assertIn("already set", out)
        self.assertEqual(self.read(), before)

    def test_migrated_file_is_edited_in_webui_section(self):
        self.write(MIGRATED)
        result, _ = self.run_login("new password 7")
        self.assertEqual(result, "written")
        text = self.read()
        section, user, stored = self.login_in_file()
        self.assertEqual(section, "[WebUI]")
        self.assertTrue(w.matches(stored, "new password 7"))
        self.assertNotIn("WebUI\\Password_PBKDF2", text)          # no stale copy in [Preferences]
        self.assertEqual(text.count("Password_PBKDF2"), 1)
        self.assertIn("MigrationVersion=12", text)
        self.assertIn("Connection\\ResolvePeerCountries=true", text)
        self.assertEqual(self.run_login("new password 7")[0], "unchanged")

    def test_user_change_rewrites(self):
        self.run_login("correct horse 42", user="admin")
        result, _ = self.run_login("correct horse 42", user="colin")
        self.assertEqual(result, "written")
        self.assertEqual(self.login_in_file()[1], "colin")

    def test_empty_or_short_password_leaves_file_alone(self):
        self.write(MIGRATED)
        for pw in ("", "abc"):
            result, out = self.run_login(pw)
            self.assertEqual(result, "skipped")
            self.assertEqual(self.read(), MIGRATED)
        self.assertFalse(os.path.exists(self.conf + ".tmp"))

    def test_missing_sections_are_added(self):
        self.write("[BitTorrent]\nSession\\Port=6881")     # no newline at the end either
        self.run_login("correct horse 42")
        text = self.read()
        self.assertTrue(text.startswith("[BitTorrent]\nSession\\Port=6881\n"))
        self.assertIn("\n[Preferences]\nWebUI\\Username=admin\n", text)

    def test_section_in_the_middle(self):
        self.write("[Preferences]\nA=1\n\n[Zeta]\nB=2\n")
        self.run_login("correct horse 42")
        text = self.read()
        self.assertTrue(text.startswith("[Preferences]\nA=1\nWebUI\\Username=admin\nWebUI\\Password_PBKDF2="))
        self.assertTrue(text.endswith("\n\n[Zeta]\nB=2\n"))

    def test_problems_never_block_the_start(self):
        w.CONF = os.path.join(self.defaults, "not-a-dir", "qBittorrent.conf")    # parent is a file
        buf = io.StringIO()
        with redirect_stdout(buf):
            os.environ["QBIT_PASS"] = "correct horse 42"
            try:
                self.assertEqual(w.main(), 0)
            finally:
                del os.environ["QBIT_PASS"]
        self.assertIn("could not set the login", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
