"""Write qBittorrent's first settings before it starts, for one-click installs.

The homelab templates (homelab/) have no host shell where you could run
qbittorrent/setup_qbittorrent.py, and a fresh qBittorrent only prints a
temporary password to its log. So the templates run this first, as a
one-shot service with qBittorrent's config volume mounted, and start
qBittorrent once it has finished:

    python qbit_preseed.py            # config folder: QBIT_CONFIG_DIR, else /qbit-config

On a fresh volume it writes qBittorrent/qBittorrent.conf with:
  - the WebUI login from QBIT_USER / QBIT_PASS (stored the way qBittorrent
    stores it: PBKDF2-HMAC-SHA512, 100,000 rounds, random 16-byte salt)
  - finished downloads in /downloads/complete, unfinished in
    /downloads/incomplete, space allocated up front
  - BitTorrent only on the VPN tunnel (QBIT_BIND_INTERFACE, default tun0), so
    nothing leaks if the tunnel drops; UPnP and NAT-PMP off
  - TORRENT_PORT as the listening port

If the file already has a WebUI password it changes nothing: a password you
changed in the WebUI stays yours. A file without one (qBittorrent started
before this ran) gets the login added and the rest left as it is.
Standard library only.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import sys

ITERATIONS = 100_000
CONF = os.path.join("qBittorrent", "qBittorrent.conf")


def pbkdf2_value(password: str, salt: bytes | None = None) -> str:
    """The value qBittorrent keeps in WebUI\\Password_PBKDF2."""
    salt = salt if salt is not None else os.urandom(16)
    key = hashlib.pbkdf2_hmac("sha512", password.encode("utf-8"), salt, ITERATIONS, 64)
    return f'"@ByteArray({base64.b64encode(salt).decode()}:{base64.b64encode(key).decode()})"'


def check_password(value: str, password: str) -> bool:
    m = re.fullmatch(r'"?@ByteArray\(([^:]+):([^)]+)\)"?', value.strip())
    if not m:
        return False
    salt, key = base64.b64decode(m.group(1)), base64.b64decode(m.group(2))
    return hashlib.pbkdf2_hmac("sha512", password.encode("utf-8"), salt, ITERATIONS, len(key)) == key


def parse(text: str) -> list[tuple[str, list[str]]]:
    """Sections in order, each with its lines (the [header] line not included)."""
    sections: list[tuple[str, list[str]]] = [("", [])]
    for line in text.splitlines():
        m = re.fullmatch(r"\[(.+)\]\s*", line)
        if m:
            sections.append((m.group(1), []))
        else:
            sections[-1][1].append(line)
    return sections


def render(sections) -> str:
    out = []
    for name, lines in sections:
        if name:
            out.append(f"[{name}]")
        while lines and not lines[-1].strip():
            lines = lines[:-1]
        out.extend(lines)
        if name or lines:
            out.append("")
    return "\n".join(out).lstrip("\n")


def get(sections, section: str, key: str) -> str | None:
    for name, lines in sections:
        if name == section:
            for line in lines:
                k, sep, v = line.partition("=")
                if sep and k.strip() == key:
                    return v
    return None


def put(sections, section: str, key: str, value: str) -> None:
    for name, lines in sections:
        if name == section:
            for i, line in enumerate(lines):
                k, sep, _ = line.partition("=")
                if sep and k.strip() == key:
                    lines[i] = f"{key}={value}"
                    return
            lines.append(f"{key}={value}")
            return
    sections.append((section, [f"{key}={value}"]))


def fresh_settings(env: dict) -> list[tuple[str, str, str]]:
    port = env.get("TORRENT_PORT") or "6881"
    iface = env.get("QBIT_BIND_INTERFACE", "tun0")
    out = [
        ("BitTorrent", "Session\\DefaultSavePath", "/downloads/complete"),
        ("BitTorrent", "Session\\TempPath", "/downloads/incomplete"),
        ("BitTorrent", "Session\\TempPathEnabled", "true"),
        ("BitTorrent", "Session\\Preallocation", "true"),
        ("BitTorrent", "Session\\Port", port),
        ("BitTorrent", "Session\\GlobalMaxRatio", "-1"),
        ("BitTorrent", "Session\\GlobalMaxSeedingMinutes", "-1"),
        ("LegalNotice", "Accepted", "true"),
        ("Preferences", "Connection\\PortRangeMin", port),
        ("Preferences", "Connection\\UPnP", "false"),
        ("Preferences", "Downloads\\SavePath", "/downloads/complete"),
        ("Preferences", "Downloads\\TempPath", "/downloads/incomplete"),
        ("Preferences", "WebUI\\Address", "*"),
        ("Preferences", "WebUI\\ServerDomains", "*"),
    ]
    if iface:
        out += [("BitTorrent", "Session\\Interface", iface),
                ("BitTorrent", "Session\\InterfaceName", iface)]
    return out


def preseed(config_dir: str, env: dict, uid: int | None = None, gid: int | None = None) -> str:
    """Returns what it did: 'written', 'login added' or 'unchanged'."""
    user = env.get("QBIT_USER") or "admin"
    password = env.get("QBIT_PASS") or ""
    if len(password) < 6:
        raise ValueError("QBIT_PASS must be at least 6 characters (qBittorrent's minimum)")
    if any(c in user for c in "\r\n="):
        raise ValueError("QBIT_USER can't hold a line break or '='")
    path = os.path.join(config_dir, CONF)
    try:
        with open(path, encoding="utf-8") as fh:
            sections, existed = parse(fh.read()), True
    except FileNotFoundError:
        sections, existed = [("", [])], False
    # qBittorrent 5 moves the WebUI settings out of [Preferences] once it has
    # started, so a password anywhere in the file counts.
    if existed and any(line.split("=", 1)[0].strip().endswith("Password_PBKDF2")
                       for _, lines in sections for line in lines):
        return "unchanged"
    if not existed:
        for section, key, value in fresh_settings(env):
            put(sections, section, key, value)
    put(sections, "Preferences", "WebUI\\Username", user)
    put(sections, "Preferences", "WebUI\\Password_PBKDF2", pbkdf2_value(password))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render(sections))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    if uid is not None:
        for p in (config_dir, os.path.dirname(path), path):
            try:
                os.chown(p, uid, gid if gid is not None else uid)
            except OSError:
                pass
    return "written" if not existed else "login added"


def main(argv: list[str]) -> int:
    config_dir = argv[0] if argv else os.environ.get("QBIT_CONFIG_DIR", "/qbit-config")
    env = dict(os.environ)
    try:
        uid = int(env.get("PUID", "1000"))
        gid = int(env.get("PGID", str(uid)))
        what = preseed(config_dir, env, uid, gid)
    except (ValueError, OSError) as exc:
        print(f"qbit_preseed: {exc}", file=sys.stderr)
        return 1
    print({"written": "qBittorrent settings written; its WebUI login is QBIT_USER / QBIT_PASS",
           "login added": "qBittorrent's WebUI login set to QBIT_USER / QBIT_PASS",
           "unchanged": "qBittorrent already has a WebUI password; left as it is"}[what])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
