"""qBittorrent settings for long-term archival seeding, in one place.

The controller applies these through the Web API each time it starts, so a
fresh `docker compose up -d` ends with qBittorrent set up and nothing to run
by hand. qbittorrent/setup_qbittorrent.py (for a qBittorrent outside this
stack, or to see the settings with --check) imports the same function.

Standard library only, so the setup script can import it on the host too.

Not here on purpose: the listening port and network interface. qBittorrent
starts on TORRENT_PORT (the image passes it on the command line), and behind
Gluetun port-sync binds it to tun0 and sets the forwarded port; the controller
setting a fixed port as well would undo port-sync's forwarded one.
"""
from __future__ import annotations

NO_LIMIT = -1          # qBittorrent's value for "no limit"
SHARE_LIMIT_KEYS = ("ratio_limit", "seeding_time_limit", "inactive_seeding_time_limit")


def preferences(complete_dir: str, incomplete_dir: str, max_downloads: int = 5,
                limits: dict | None = None) -> dict:
    """The settings an archive node needs (limits: bandwidth.preferences())."""
    prefs = {
        # never stop or remove a torrent for having seeded enough, dead swarm or not
        "max_ratio_enabled": False,
        "max_ratio": NO_LIMIT,
        "max_seeding_time_enabled": False,
        "max_seeding_time": NO_LIMIT,
        "max_inactive_seeding_time_enabled": False,
        "max_inactive_seeding_time": NO_LIMIT,
        # partial files live apart from finished ones; space is claimed up front
        "save_path": complete_dir,
        "temp_path_enabled": True,
        "temp_path": incomplete_dir,
        "preallocate_all": True,
        # a few downloads at a time, but every finished torrent keeps seeding
        "queueing_enabled": True,
        "max_active_downloads": max_downloads,
        "max_active_uploads": NO_LIMIT,
        "max_active_torrents": NO_LIMIT,
        "dont_count_slow_torrents": True,
        # find peers of quiet swarms without trackers
        "dht": True,
        "pex": True,
        "lsd": True,
        # no UPnP inside a container
        "upnp": False,
        # new torrents start right away (key name changed in qBittorrent 5.0)
        "start_paused_enabled": False,
        "add_stopped_enabled": False,
        # the WebUI always asks for the password, also from this machine
        "bypass_local_auth": False,
    }
    prefs.update(limits or {})
    return prefs


def needs_no_limit(torrents: list[dict]) -> list[str]:
    """Hashes of torrents that still carry a share limit of their own."""
    return [t["hash"] for t in torrents
            if any(k in t and t[k] != NO_LIMIT for k in SHARE_LIMIT_KEYS)]
