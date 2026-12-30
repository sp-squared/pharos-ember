# Notes from the integration test (Dec 29, 2026)

Tested against qBittorrent v5.3.2 (linuxserver image) in Docker, with a local
feed server and a generated test ZIM. For whoever builds on this controller.

Already fixed in this code:
- qBittorrent 5.2+ answers login with HTTP 204 on success and 401 on failure
  (older versions: 200 "Ok." / "Fails."). qbit.py accepts both.
- A category's save folder only applies with automatic torrent management on,
  which is off by default. Torrents landed in /downloads instead of
  /downloads/complete until `torrents/add` got `savepath` and `autoTMM=false`.
- Share limits (ratio, seeding time, inactive time) are switched off at start.

Still open:
- Over-quota cleanup (`enforce_quota`) deletes torrents whatever their seeder
  count, including dead ones (0 seeders). That conflicts with the rule
  "never rotate or delete dead torrents". With a quota lowered below what was
  committed, it removed both test torrents, including the finished ZIM.
- Its order is "most swarm seeders, then newest". With ties it removed a small
  torrent first that freed too little, then a big one; removing the one big
  torrent alone would have been enough.
- Suggested: never remove torrents with 0 or unknown seeders automatically;
  when over quota, stop adding and log a warning instead, and pick the fewest
  removals that free enough.

Worked as intended: feed (RSS) -> .torrent fetch -> add with category/tags ->
seeding (stalledUP at 100 %) -> library.xml written with the ZIM's UUID and
metadata -> kiwix-serve (3.5, `--library --monitorLibrary`) loaded it and
picked up a second book without a restart; it also starts with an empty library.

## Resolved (controller task, Dec 29, 2026)

- Nothing is deleted by default any more. Over MAX_STORAGE_GB the controller
  follows OVER_QUOTA_ACTION: `stop` (default) stops the unfinished torrents
  that pushed it over, keeps their files and restarts them once they fit;
  `remove` deletes unfinished ones, then finished ones with at least
  PRUNE_SEEDERS seeders; `none` only logs. Finished torrents with 0 or unknown
  seeders are never stopped or removed, in any mode.
- It picks the fewest torrents that free enough (one big one over several
  small ones).
- State is now SQLite (STATE_DIR/alexandria.db; STATE_DIR defaults to the
  folder of STATE_FILE, so the current compose works unchanged).
- Quota is counted from qBittorrent's total_size.
- Re-tested against qBittorrent v5.3.2 (docker.io/linuxserver/qbittorrent),
  controller sharing qBittorrent's network namespace as it does under gluetun.
