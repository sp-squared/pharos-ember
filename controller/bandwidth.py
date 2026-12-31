"""Bandwidth limits for qBittorrent, read from .env.

Shared by the controller (applies them each time it starts) and
qbittorrent/setup_qbittorrent.py (applies them on demand, and shows them with
--check). Standard library only, so the setup script can import it on the host.

Settings (all optional; empty or 0 = no limit):

    QBIT_DOWNLOAD_LIMIT=0        normal limits
    QBIT_UPLOAD_LIMIT=0
    QBIT_ALT_DOWNLOAD_LIMIT=0    slower limits ("alternative" limits in qBittorrent,
    QBIT_ALT_UPLOAD_LIMIT=0      the turtle icon in the WebUI)
    QBIT_ALT_SCHEDULE=           e.g. 17:00-23:00: use the slower limits then, in the
                                 node's TZ. It may wrap past midnight (23:00-07:00).
                                 Blank = no schedule (switch them by hand in the WebUI).
    QBIT_ALT_DAYS=every_day      every_day, weekdays, weekends, or one day: mon ... sun

A speed is a number in KiB/s (qBittorrent's own unit), or a number with a
unit: 500KiB, 2MiB, 1.5MB (per second), or 20Mbit / 20mbps (megabits per
second, the unit internet plans use).
"""
from __future__ import annotations

import re

KEYS = ("QBIT_DOWNLOAD_LIMIT", "QBIT_UPLOAD_LIMIT", "QBIT_ALT_DOWNLOAD_LIMIT",
        "QBIT_ALT_UPLOAD_LIMIT", "QBIT_ALT_SCHEDULE", "QBIT_ALT_DAYS")

# qBittorrent's scheduler_days values
DAYS = {"every_day": 0, "everyday": 0, "daily": 0, "all": 0,
        "weekdays": 1, "weekday": 1, "weekends": 2, "weekend": 2,
        "mon": 3, "tue": 4, "wed": 5, "thu": 6, "fri": 7, "sat": 8, "sun": 9}
DAY_NAMES = {0: "every day", 1: "on weekdays", 2: "on weekends", 3: "on Mondays",
             4: "on Tuesdays", 5: "on Wednesdays", 6: "on Thursdays", 7: "on Fridays",
             8: "on Saturdays", 9: "on Sundays"}

# bytes per second for each unit (lower case, without a trailing "/s")
UNITS = {"": 1024, "k": 1024, "kib": 1024, "kb": 1000,
         "m": 1024 ** 2, "mib": 1024 ** 2, "mb": 1000 ** 2,
         "kbit": 1000 / 8, "kbps": 1000 / 8, "mbit": 1000 ** 2 / 8, "mbps": 1000 ** 2 / 8,
         "gbit": 1000 ** 3 / 8, "gbps": 1000 ** 3 / 8}

_SPEED = re.compile(r"^(\d+(?:\.\d+)?)([a-z]*)$")
_SCHEDULE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


class BandwidthError(ValueError):
    pass


def parse_speed(name: str, raw: str | None) -> int:
    """Bytes per second, a whole number of KiB; 0 = no limit."""
    raw = (raw or "").strip()
    if raw in ("", "-1", "off", "none", "unlimited"):
        return 0
    text = raw.lower().replace(" ", "")
    if text.endswith("/s"):
        text = text[:-2]
    m = _SPEED.match(text)
    unit = m.group(2) if m else ""
    if not m or unit not in UNITS:
        raise BandwidthError(
            f"{name}={raw!r}: use a number in KiB/s (like 2048), or a number with a unit "
            "like 2MiB or 20Mbit")
    bps = float(m.group(1)) * UNITS[unit]
    if bps <= 0:
        return 0
    # qBittorrent keeps limits in whole KiB/s (it drops the rest), so round
    # to the nearest KiB here and the value it stores is the value we sent
    return max(1, round(bps / 1024)) * 1024


def parse_schedule(raw: str | None) -> tuple[int, int, int, int] | None:
    raw = (raw or "").strip()
    if not raw or raw.lower() in ("off", "none"):
        return None
    m = _SCHEDULE.match(raw)
    if not m:
        raise BandwidthError(f"QBIT_ALT_SCHEDULE={raw!r}: use HH:MM-HH:MM, like 17:00-23:00")
    fh, fm, th, tm = (int(x) for x in m.groups())
    if fh > 23 or th > 23 or fm > 59 or tm > 59:
        raise BandwidthError(f"QBIT_ALT_SCHEDULE={raw!r}: hours go from 00 to 23")
    if (fh, fm) == (th, tm):
        raise BandwidthError(f"QBIT_ALT_SCHEDULE={raw!r}: start and end are the same time")
    return fh, fm, th, tm


def parse_days(raw: str | None) -> int:
    key = (raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not key:
        return 0
    if key[:3] in DAYS and key not in DAYS and key[3:] in ("", "day", "days", "nesday",
                                                           "sday", "rsday", "urday", "s"):
        key = key[:3]                     # monday, tuesday, ... -> mon, tue, ...
    if key not in DAYS:
        raise BandwidthError(f"QBIT_ALT_DAYS={raw!r}: use every_day, weekdays, weekends, "
                             "or one day (mon, tue, wed, thu, fri, sat, sun)")
    return DAYS[key]


# qBittorrent only takes a new schedule time when hour and minute come together
SCHEDULE_KEYS = ("schedule_from_hour", "schedule_from_min", "schedule_to_hour",
                 "schedule_to_min", "scheduler_days")


def preferences(get) -> dict:
    """qBittorrent preferences for the limits. `get(key)` returns the .env value or ''.

    Always returns every key, so removing a limit from .env also removes it in
    qBittorrent (0 = no limit)."""
    prefs = {
        "dl_limit": parse_speed("QBIT_DOWNLOAD_LIMIT", get("QBIT_DOWNLOAD_LIMIT")),
        "up_limit": parse_speed("QBIT_UPLOAD_LIMIT", get("QBIT_UPLOAD_LIMIT")),
        "alt_dl_limit": parse_speed("QBIT_ALT_DOWNLOAD_LIMIT", get("QBIT_ALT_DOWNLOAD_LIMIT")),
        "alt_up_limit": parse_speed("QBIT_ALT_UPLOAD_LIMIT", get("QBIT_ALT_UPLOAD_LIMIT")),
    }
    schedule = parse_schedule(get("QBIT_ALT_SCHEDULE"))
    days = parse_days(get("QBIT_ALT_DAYS"))
    prefs["scheduler_enabled"] = schedule is not None
    if schedule is not None:
        fh, fm, th, tm = schedule
        prefs.update({"schedule_from_hour": fh, "schedule_from_min": fm,
                      "schedule_to_hour": th, "schedule_to_min": tm, "scheduler_days": days})
    return prefs


def fmt_speed(bps: int) -> str:
    if not bps:
        return "no limit"
    if bps >= 1024 ** 2:
        return f"{bps / 1024 ** 2:.1f} MiB/s ({bps * 8 / 1000 ** 2:.0f} Mbit/s)"
    return f"{bps / 1024:.0f} KiB/s"


def describe(prefs: dict) -> str:
    """One line for logs, e.g. 'download 5.0 MiB/s (42 Mbit/s), upload 1.0 MiB/s (8 Mbit/s)'."""
    line = (f"download {fmt_speed(prefs['dl_limit'])}, upload {fmt_speed(prefs['up_limit'])}")
    if prefs.get("scheduler_enabled"):
        line += (f"; from {prefs['schedule_from_hour']:02d}:{prefs['schedule_from_min']:02d} "
                 f"to {prefs['schedule_to_hour']:02d}:{prefs['schedule_to_min']:02d} "
                 f"{DAY_NAMES[prefs['scheduler_days']]}: download "
                 f"{fmt_speed(prefs['alt_dl_limit'])}, upload {fmt_speed(prefs['alt_up_limit'])}")
    elif prefs["alt_dl_limit"] or prefs["alt_up_limit"]:
        line += (f"; slower limits for the WebUI's turtle button: download "
                 f"{fmt_speed(prefs['alt_dl_limit'])}, upload {fmt_speed(prefs['alt_up_limit'])}")
    return line
