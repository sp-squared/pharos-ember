"""Minimal qBittorrent Web API (v2) client: only the calls the allocator uses.

Written against qBittorrent 5.x (stop/start replaced pause/resume in 5.0).
"""
from __future__ import annotations

import json

import requests


class QbitError(RuntimeError):
    pass


class Qbit:
    def __init__(self, url: str, user: str, password: str, timeout: float = 30):
        self.base = url.rstrip("/") + "/api/v2"
        self.user, self.password, self.timeout = user, password, timeout
        self.s = requests.Session()
        # qBittorrent's CSRF check accepts requests whose Referer matches its URL.
        self.s.headers["Referer"] = url.rstrip("/")

    def login(self) -> None:
        r = self.s.post(f"{self.base}/auth/login", timeout=self.timeout,
                        data={"username": self.user, "password": self.password})
        # qBittorrent 5.2+ answers 204 (ok) or 401; older versions 200 "Ok." / "Fails."
        if r.status_code not in (200, 204) or r.text.strip() == "Fails.":
            raise QbitError(f"login failed (HTTP {r.status_code}: {r.text.strip()[:80] or 'wrong user or password'})")

    def _call(self, method: str, path: str, **kw) -> requests.Response:
        r = self.s.request(method, f"{self.base}/{path}", timeout=self.timeout, **kw)
        if r.status_code in (401, 403):     # session expired: log in once more
            self.login()
            r = self.s.request(method, f"{self.base}/{path}", timeout=self.timeout, **kw)
        if r.status_code >= 400:
            raise QbitError(f"{path}: HTTP {r.status_code} {r.text.strip()[:120]}")
        return r

    def version(self) -> str:
        return self._call("GET", "app/version").text

    def webapi_version(self) -> str:
        return self._call("GET", "app/webapiVersion").text

    def categories(self) -> dict:
        return self._call("GET", "torrents/categories").json()

    def server_state(self) -> dict:
        """Transfer info, including the external address trackers reported (5.x)."""
        return self._call("GET", "sync/maindata").json().get("server_state", {})

    def preferences(self) -> dict:
        return self._call("GET", "app/preferences").json()

    def set_preferences(self, prefs: dict) -> None:
        self._call("POST", "app/setPreferences", data={"json": json.dumps(prefs)})

    def ensure_category(self, name: str, save_path: str) -> None:
        existing = self._call("GET", "torrents/categories").json()
        if name in existing:
            if existing[name].get("savePath") != save_path:
                self._call("POST", "torrents/editCategory", data={"category": name, "savePath": save_path})
        else:
            self._call("POST", "torrents/createCategory", data={"category": name, "savePath": save_path})

    def set_share_limits(self, hashes: list[str], limit: int = -1) -> None:
        self._call("POST", "torrents/setShareLimits", data={
            "hashes": "|".join(hashes), "ratioLimit": limit,
            "seedingTimeLimit": limit, "inactiveSeedingTimeLimit": limit})

    def torrents(self, category: str | None = None) -> list[dict]:
        params = {"category": category} if category is not None else {}
        return self._call("GET", "torrents/info", params=params).json()

    def trackers(self, infohash: str) -> list[dict]:
        """The torrent's trackers, plus qBittorrent's own rows for DHT, PeX
        and LSD (url `** [DHT] **` and so on). In those rows num_seeds and
        num_leeches count the peers qBittorrent is connected to right now
        that it found that way, not the whole swarm."""
        return self._call("GET", "torrents/trackers", params={"hash": infohash}).json()

    def add(self, *, category: str, tags: list[str], save_path: str,
            torrent_bytes: bytes | None = None, url: str | None = None,
            filename: str = "item.torrent") -> None:
        # Set the folder explicitly: a category's folder only applies when
        # automatic torrent management is on, which it isn't by default.
        data = {"category": category, "tags": ",".join(tags), "savepath": save_path,
                "autoTMM": "false"}
        files = None
        if torrent_bytes is not None:
            files = {"torrents": (filename, torrent_bytes, "application/x-bittorrent")}
        elif url:
            data["urls"] = url
        else:
            raise ValueError("need torrent_bytes or url")
        r = self._call("POST", "torrents/add", data=data, files=files)
        if r.text.strip() == "Fails.":
            raise QbitError("qBittorrent refused the torrent")

    def export(self, infohash: str) -> bytes:
        """The .torrent file of a torrent qBittorrent holds (Web API 2.8.14+,
        qBittorrent 4.5+); only once its metadata is in."""
        try:
            return self._call("GET", "torrents/export", params={"hash": infohash}).content
        except QbitError as exc:
            if "HTTP 405" not in str(exc):
                raise
            return self._call("POST", "torrents/export", data={"hash": infohash}).content

    def _state_call(self, new: str, old: str, hashes: list[str]) -> None:
        """qBittorrent 5 renamed pause/resume to stop/start; try the new name first."""
        data = {"hashes": "|".join(hashes)}
        try:
            self._call("POST", f"torrents/{new}", data=data)
        except QbitError as exc:
            if "HTTP 404" not in str(exc):
                raise
            self._call("POST", f"torrents/{old}", data=data)

    def stop(self, hashes: list[str]) -> None:
        self._state_call("stop", "pause", hashes)

    def start(self, hashes: list[str]) -> None:
        self._state_call("start", "resume", hashes)

    def add_tags(self, hashes: list[str], tags: list[str]) -> None:
        self._call("POST", "torrents/addTags",
                   data={"hashes": "|".join(hashes), "tags": ",".join(tags)})

    def remove_tags(self, hashes: list[str], tags: list[str]) -> None:
        self._call("POST", "torrents/removeTags",
                   data={"hashes": "|".join(hashes), "tags": ",".join(tags)})

    def delete(self, hashes: list[str], delete_files: bool = True) -> None:
        self._call("POST", "torrents/delete",
                   data={"hashes": "|".join(hashes), "deleteFiles": str(delete_files).lower()})
