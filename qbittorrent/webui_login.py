#!/usr/bin/env python3
"""Set qBittorrent's WebUI login from .env before qBittorrent starts.

The node's docker-compose.yml runs this inside the qbittorrent container on
every start, just before the image's own /init:

    entrypoint: ["/bin/sh", "-c", "python3 /pharos/webui_login.py; exec /init"]

It writes QBIT_USER and QBIT_PASS into /config/qBittorrent/qBittorrent.conf
(the password as qBittorrent's own PBKDF2 hash), so qBittorrent never starts
with a temporary password and nobody has to copy one from `docker logs`.

Safe on every start: when the file already holds that user and a hash of that
password, it changes nothing. When QBIT_PASS changes in .env, Compose recreates
the container (QBIT_PASS is in its environment) and the new password is written
before qBittorrent reads the file. The rest of the archival settings go through
the Web API: the controller applies them each time it starts.

Standard library only (the linuxserver image ships Python 3). It never prints
the password and never stops qBittorrent from starting: on any problem it
explains and leaves the file as it was.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import shutil
import sys
import tempfile

CONF = os.environ.get("QBIT_CONF", "/config/qBittorrent/qBittorrent.conf")
DEFAULTS = os.environ.get("QBIT_DEFAULT_CONF", "/defaults/qBittorrent.conf")
# Before its first start qBittorrent keeps the login in [Preferences] as
# WebUI\Username and WebUI\Password_PBKDF2; on that start it moves them to a
# [WebUI] section as Username and Password_PBKDF2 (settings migration 12).
OLD_PLACE = ("[Preferences]", "WebUI\\Username", "WebUI\\Password_PBKDF2")
NEW_PLACE = ("[WebUI]", "Username", "Password_PBKDF2")
ITERATIONS = 100_000            # what qBittorrent uses (PBKDF2-HMAC-SHA512, 64-byte key)
MIN_LENGTH = 6                  # qBittorrent refuses shorter WebUI passwords
HASH_RE = re.compile(r'^"?@ByteArray\(([A-Za-z0-9+/=]+):([A-Za-z0-9+/=]+)\)"?$')


def say(msg: str) -> None:
    print(f"[pharos-ember] webui login: {msg}", flush=True)


def pbkdf2(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha512", password.encode("utf-8"), salt, ITERATIONS, 64)


def hash_value(password: str, salt: bytes | None = None) -> str:
    """The value qBittorrent stores for a password: "@ByteArray(salt:key)" in base64."""
    salt = os.urandom(16) if salt is None else salt
    key = pbkdf2(password, salt)
    return '"@ByteArray({}:{})"'.format(base64.b64encode(salt).decode(),
                                        base64.b64encode(key).decode())


def matches(stored: str | None, password: str) -> bool:
    m = HASH_RE.match((stored or "").strip())
    if not m:
        return False
    try:
        salt, key = base64.b64decode(m.group(1)), base64.b64decode(m.group(2))
    except ValueError:
        return False
    return hmac.compare_digest(pbkdf2(password, salt), key)


def read_values(lines: list[str], section: str) -> dict:
    """Keys of one section (as written, backslashes and all)."""
    out, inside = {}, False
    for ln in lines:
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            inside = s == section
        elif inside and "=" in s:
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def has_section(lines: list[str], section: str) -> bool:
    return any(ln.strip() == section for ln in lines)


def login_place(lines: list[str]) -> tuple[str, str, str]:
    """Where this file keeps the login: the [WebUI] section once qBittorrent has
    migrated its settings, else the older keys in [Preferences]."""
    migrated = has_section(lines, NEW_PLACE[0]) or bool(read_values(lines, "[Meta]").get("MigrationVersion"))
    return NEW_PLACE if migrated else OLD_PLACE


def set_values(lines: list[str], section: str, values: dict) -> list[str]:
    """Replace or add keys in a section; add the section if it's missing."""
    todo = dict(values)
    out, inside, section_at = [], False, None
    for ln in lines:
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            if inside and todo:                       # end of [Preferences]: add the rest
                at = section_end(out)
                out[at:at] = [f"{k}={v}\n" for k, v in todo.items()]
                todo = {}
            inside = s == section
            if inside:
                section_at = len(out)
            out.append(ln)
            continue
        if inside and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in todo:
                out.append(f"{k}={todo.pop(k)}\n")
                continue
        out.append(ln)
    if todo:
        if section_at is None:
            if out and not out[-1].endswith("\n"):
                out[-1] += "\n"
            if out and out[-1].strip():
                out.append("\n")
            out.append(section + "\n")
            out += [f"{k}={v}\n" for k, v in todo.items()]
        else:                                          # the section was the last one
            at = section_end(out)
            out[at:at] = [f"{k}={v}\n" for k, v in todo.items()]
    return out


def section_end(out: list[str]) -> int:
    """Insert point after the last non-blank line written so far."""
    i = len(out)
    while i > 0 and not out[i - 1].strip():
        i -= 1
    if i > 0 and not out[i - 1].endswith("\n"):
        out[i - 1] += "\n"
    return i


def write_atomic(path: str, lines: list[str]) -> None:
    folder = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".qBittorrent.conf.", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.writelines(lines)
        if os.path.exists(path):
            shutil.copymode(path, tmp)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    give_to_app_user(path)


def give_to_app_user(*paths: str) -> None:
    uid, gid = os.environ.get("PUID"), os.environ.get("PGID")
    if not (uid and gid and hasattr(os, "geteuid") and os.geteuid() == 0):
        return
    for p in paths:
        try:
            os.chown(p, int(uid), int(gid))
        except (OSError, ValueError):
            pass                     # the image's own init sets ownership of /config too


def run(env: dict | None = None) -> str:
    """Returns what happened: 'unchanged', 'written', or 'skipped'."""
    env = os.environ if env is None else env
    user = (env.get("QBIT_USER") or "").strip() or "admin"
    password = env.get("QBIT_PASS") or ""
    if not password:
        say("QBIT_PASS is empty in .env, so qBittorrent will print a temporary "
            "password in its log. Set QBIT_PASS (6+ characters) and run "
            "`docker compose up -d` again.")
        return "skipped"
    if len(password) < MIN_LENGTH:
        say(f"QBIT_PASS is shorter than {MIN_LENGTH} characters, which qBittorrent "
            "refuses; the login was not changed.")
        return "skipped"

    if os.path.exists(CONF):
        with open(CONF, encoding="utf-8", errors="surrogateescape") as fh:
            lines = fh.readlines()
    else:
        os.makedirs(os.path.dirname(CONF), exist_ok=True)
        give_to_app_user(os.path.dirname(CONF))
        lines = []
        if os.path.exists(DEFAULTS):          # the image's own first-start settings
            with open(DEFAULTS, encoding="utf-8", errors="surrogateescape") as fh:
                lines = fh.readlines()

    section, user_key, pass_key = login_place(lines)
    have = read_values(lines, section)
    if have.get(user_key) == user and matches(have.get(pass_key), password):
        say(f"{user} with the password from .env is already set")
        return "unchanged"
    write_atomic(CONF, set_values(lines, section, {user_key: user, pass_key: hash_value(password)}))
    say(f"set the WebUI login to {user} with the password from .env")
    return "written"


def main() -> int:
    try:
        run()
    except Exception as exc:          # never keep qBittorrent from starting
        say(f"could not set the login ({exc.__class__.__name__}: {exc}); "
            "qBittorrent starts with the settings it had")
    return 0


if __name__ == "__main__":
    sys.exit(main())
