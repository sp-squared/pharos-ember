# New Alexandria Torznab indexer

A small service that lets Prowlarr (and through it Readarr, Radarr, Lidarr)
search the node's catalog of public-domain and openly licensed collections.
It speaks the Torznab API on port 9090, so Prowlarr adds it as a
**Generic Torznab** indexer.

What it indexes (see `sources.txt`):

| Source | What | How the torrent comes |
|---|---|---|
| Project Gutenberg | ~75,000 public-domain books | Made on request (see below) |
| Kiwix | Offline Wikipedia, Wikibooks, Wikivoyage, the Gutenberg library, ... | Kiwix's own `.zim.torrent` |
| Internet Archive | LibriVox audiobooks, Prelinger films (queries you choose) | IA's `_archive.torrent` |
| Academic Torrents | Hand-picked datasets with a known open licence | Academic Torrents' `.torrent` |

## How a Gutenberg book becomes a torrent

Gutenberg publishes files, not torrents. The first time someone grabs a book,
the service downloads its EPUB once, builds a torrent for it with Gutenberg's
URL as a **web seed**, and keeps that torrent in `/data/torrents`. qBittorrent
then downloads the book from the web seed and seeds it from then on.

The torrent holds only the file, its name and a fixed piece size, so the same
EPUB always gives the same info-hash. Every New Alexandria node that serves a
book therefore joins one swarm for it. That's the distributed part: the more
nodes, the less anyone depends on Gutenberg's own servers.

Until a book has been grabbed once, its size in search results is an estimate
(`ESTIMATED_BOOK_KB`, 1 MB by default); after that it's the real size.

## Add it to the node

Put the service in `docker-compose.yml` next to the others (paths are relative
to the folder that holds `docker-compose.yml`):

```yaml
  torznab:
    build: ./torznab
    container_name: alexandria-torznab
    environment:
      - API_KEY=${TORZNAB_API_KEY:?set TORZNAB_API_KEY in .env}
      - REFRESH_HOURS=${TORZNAB_REFRESH_HOURS:-168}
      - IA_MAX_ITEMS=${TORZNAB_IA_MAX_ITEMS:-10000}
      - TZ=${TZ:-America/Los_Angeles}
    volumes:
      - torznab-data:/data      # a Docker volume, declared under top-level volumes:
      - ./torznab/sources.txt:/config/sources.txt:ro
    ports:
      - "${TORZNAB_BIND:-127.0.0.1}:9090:9090"
    deploy:
      resources:
        limits:
          memory: 384M
    restart: unless-stopped
```

And to `.env`:

```
TORZNAB_API_KEY=pick-a-long-random-string
TORZNAB_BIND=127.0.0.1   # 0.0.0.0 if Prowlarr runs on another machine
```

The catalog is a SQLite database in the `torznab-data` Docker volume. A
Windows folder mount doesn't work for it (SQLite reports "database or disk is
full"). The container fixes the owner of /data at start, then runs as
PUID/PGID (default 1000).

The indexer only fetches catalogs and EPUBs over plain HTTPS, so it doesn't
need the VPN. With `docker-compose.vpn.yml` it can stay on the normal network.

The first catalog build takes a few minutes (the Gutenberg CSV is about 15 MB
and the Internet Archive lines page through up to `IA_MAX_ITEMS` each). Watch
it with `docker logs -f alexandria-torznab`, or open
`http://localhost:9090/health`, which shows each source's item count or error.

## Add it to Prowlarr

1. In Prowlarr: **Indexers → Add Indexer → Generic Torznab**.
2. **URL**: `http://alexandria-torznab:9090` if Prowlarr is in the same Docker
   network, otherwise `http://<node's IP>:9090`.
3. **API Path**: `/api`
4. **API Key**: your `TORZNAB_API_KEY`.
5. Press **Test**, then **Save**. Prowlarr reads the categories from the
   indexer, so Readarr gets Books (7000/7020), Lidarr Audio (3000/3030) and
   Radarr Movies (2000).

Readarr searches by author and title (`t=book`), and book results come back as
`Author - Title [EPUB]`, which Readarr parses well.

## Settings

| Variable | Default | |
|---|---|---|
| `API_KEY` | empty | Required by Prowlarr's form; if empty, no key is checked |
| `REFRESH_HOURS` | 168 | How often every source is re-imported |
| `IA_MAX_ITEMS` | 10000 | Most items each `ia` line imports |
| `AT_FETCH_TORRENTS` | 200 | `.torrent` files read per Academic Torrents collection to learn sizes |
| `GUTENBERG_EPUB_URL` | `https://www.gutenberg.org/cache/epub/{id}/pg{id}-images-3.epub` | Where book files come from; becomes the web seed |
| `GUTENBERG_MAX_MB` | 100 | Largest EPUB it will fetch |
| `ESTIMATED_BOOK_KB` | 1024 | Size shown for a book that hasn't been grabbed yet |
| `TRACKERS` | empty | Comma-separated trackers to put in generated torrents (DHT and the web seed work without any) |
| `PUBLIC_URL` | from the request | Set if Prowlarr reaches the indexer through a proxy |
| `LIBRARY_DIR` | `/library/complete` | The finished books, mounted read-only, for the search page |
| `LIBRARY_SCAN_SECONDS` | 300 | How often the search page re-reads that folder |
| `READER_URL`, `IPFS_GATEWAY_URL` | this host on 8081, 8082 | Where the page's Kiwix and IPFS links point |
| `READER_PORT`, `IPFS_GATEWAY_PORT` | 8081, 8082 | Or just their ports on this host (the homelab templates use 9191, 9193) |

A source that fails (a site down, a changed format) keeps its items from the
last good import; `/health` shows the error. Deleting a line from
`sources.txt` removes its items at the next refresh.

## Endpoints

- `GET /api?t=caps`
- `GET /api?t=search&q=...` (no `q` lists the newest items, which is what Prowlarr's Test uses)
- `GET /api?t=book&author=...&title=...`, `t=movie`, `t=music`, `t=audio`
- `GET /dl/<item id>`: the `.torrent`, or a redirect to it
- `GET /health`

For people (no API key; see the main README's Search section):

- `GET /` and `GET /search?q=...&where=all|node|catalog&cat=books|audiobooks|kiwix|video|archive|data&page=N`
- `GET /books/<path>`: a finished file from the library (with range requests,
  so audio and video can seek), or a folder listing. Nothing outside the
  library folder, no hidden or partial files and no `.torrent` files are
  served, and HTML or SVG from a torrent is served sandboxed.

TV search and ID searches (`imdbid`, `tvdbid`) return no results instead of an
error, as the Torznab spec asks.

## Tests

```
cd torznab/tests && python -m pytest -q
```

They run each importer on sample feeds, then drive the HTTP server the way
Prowlarr does when you add an indexer: read caps, run the empty Test search,
and parse every item's title, guid, date, size, enclosure and categories.
