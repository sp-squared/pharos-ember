"""The search page: one form over the books on this node and the catalog.

Plain server-rendered HTML with no scripts. Every value from the catalog or
the library is escaped, and only http(s) and magnet links are ever written
into a page.
"""
from __future__ import annotations

import html
import re
import time
import urllib.parse

from catalog import CATEGORIES

PAGE_SIZE = 50
PREVIEW_NODE, PREVIEW_CATALOG = 8, 20

# catalog filters shown on the page: label -> Torznab categories
FILTERS = [
    ("", "Everything", None),
    ("books", "Books", [7000]),
    ("audiobooks", "Audiobooks", [3030]),
    ("kiwix", "Kiwix libraries", [100010]),
    ("video", "Films", [2000]),
    ("archive", "Internet Archive", [100020]),
    ("data", "Datasets", [100030]),
]
FILTER_CATS = {key: cats for key, _, cats in FILTERS}

SOURCES = {"gutenberg": "Project Gutenberg", "kiwix": "Kiwix", "ia": "Internet Archive",
           "at": "Academic Torrents"}

CSS = """
:root{color-scheme:light dark;--bg:#fbfaf7;--fg:#1d1b18;--muted:#6b665e;--line:#e4e0d8;
--accent:#8a4b12;--chip:#f1ece3;--ok:#2f6b3a}
@media (prefers-color-scheme:dark){:root{--bg:#171512;--fg:#ece7df;--muted:#a39d93;
--line:#34302a;--accent:#e3a15a;--chip:#26231e;--ok:#8fcf98}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:980px;margin:0 auto;padding:24px 20px 60px}
header{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}
h1{font-size:22px;margin:0}h1 a{color:inherit;text-decoration:none}
.sub{color:var(--muted);font-size:14px}
form{display:flex;gap:8px;flex-wrap:wrap;margin:18px 0 8px}
input[type=search]{flex:1 1 320px;font:inherit;padding:10px 12px;border:1px solid var(--line);
border-radius:8px;background:transparent;color:inherit}
select,button{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid var(--line);
background:var(--chip);color:inherit}button{cursor:pointer}
h2{font-size:17px;margin:28px 0 6px;display:flex;gap:10px;align-items:baseline}
h2 .n{color:var(--muted);font-weight:normal;font-size:14px}
ol{list-style:none;padding:0;margin:0}li{padding:12px 0;border-top:1px solid var(--line)}
.t{font-weight:600}.t a{color:inherit}.by{color:var(--muted)}
.meta{color:var(--muted);font-size:14px;margin-top:2px}
.ed{font-size:14px;margin-top:2px}
.acts{margin-top:6px;display:flex;gap:6px;flex-wrap:wrap}
.acts a,.tag{font-size:13px;padding:2px 9px;border-radius:999px;background:var(--chip);
color:var(--accent);text-decoration:none;border:1px solid var(--line)}
.tag.ok{color:var(--ok)}
.more{display:inline-block;margin-top:10px;color:var(--accent)}
.empty{color:var(--muted);padding:10px 0}
.pager{display:flex;gap:12px;margin-top:16px}.pager a{color:var(--accent)}
footer{margin-top:40px;color:var(--muted);font-size:13px}
code{font-size:13px}
"""


def esc(value) -> str:
    return html.escape(str(value or ""), quote=True)


def safe_url(url: str) -> str:
    """Only http(s) and magnet links are written into the page."""
    url = (url or "").strip()
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    return url if scheme in ("http", "https", "magnet") else ""


def fmt_size(n: int) -> str:
    if not n:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


_CC = re.compile(r"creativecommons\.org/licenses/([a-z-]+)/(\d\.\d)", re.I)


def license_label(text: str) -> str:
    """Creative Commons links as their short names; anything else as it is."""
    text = (text or "").strip()
    low = text.lower()
    if "creativecommons.org/publicdomain/mark" in low:
        return "Public domain"
    if "creativecommons.org/publicdomain/zero" in low:
        return "CC0"
    m = _CC.search(text)
    if m:
        return f"CC {m.group(1).upper()} {m.group(2)}"
    return text[:80]


def book_url(path: str, download: bool = False) -> str:
    url = "/books/" + urllib.parse.quote(path)
    return url + "?download=1" if download else url


def link(href: str, text: str) -> str:
    return f'<a href="{esc(href)}">{esc(text)}</a>' if href else ""


class Links:
    """Where the reader and the IPFS gateway are, as seen from the browser."""

    def __init__(self, reader: str, ipfs: str):
        self.reader, self.ipfs = reader.rstrip("/"), ipfs.rstrip("/")


def open_url(e: dict, links: Links) -> str:
    """Where a book opens: a ZIM in the Kiwix reader, a folder as a listing, a file as itself."""
    name = e["path"].rsplit("/", 1)[-1]
    if e["is_dir"]:
        return book_url(e["path"]) + "/"
    if name.lower().endswith(".zim"):
        return f"{links.reader}/content/{urllib.parse.quote(name[:-4])}"
    return book_url(e["path"])


def node_item(e: dict, links: Links) -> str:
    name = e["path"].rsplit("/", 1)[-1]
    open_url_ = open_url(e, links)
    title = f'<span class="t">{link(open_url_, e["title"])}</span>'
    if e["author"]:
        title += f' <span class="by">by {esc(e["author"])}</span>'
    meta = [e["kind"], fmt_size(e["size"]), license_label(e["license"])]
    if e["kit"] and not e["is_dir"]:
        meta.append(f"in {e['kit']}")
    acts = [link(open_url_, "Read in Kiwix" if name.lower().endswith(".zim") else "Open")]
    if not e["is_dir"]:
        acts.append(link(book_url(e["path"], download=True), "Download"))
    if e["ipfs"]:
        acts.append(link(f"{links.ipfs}/ipfs/{urllib.parse.quote(e['ipfs'])}"
                         f"?filename={urllib.parse.quote(name)}", "IPFS"))
    acts.append(link(safe_url(e["source_url"]), "Source page"))
    edition = f'<div class="ed">{esc(e["edition"][:300])}</div>' if e["edition"] else ""
    return (f"<li>{title}{edition}<div class=meta>{esc(' · '.join(m for m in meta if m))}</div>"
            f"<div class=acts>{''.join(a for a in acts if a)}</div></li>")


def catalog_item(row, on_node: dict | None, links: Links) -> str:
    source = SOURCES.get(row["id"].split(":", 1)[0], "Your list")
    title = f'<span class="t">{link(safe_url(row["info_url"]), row["title"]) or esc(row["title"])}</span>'
    if row["author"]:
        title += f' <span class="by">by {esc(row["author"])}</span>'
    cats = [CATEGORIES.get(int(c), "") for c in row["categories"].split() if c.isdigit()]
    year = (row["pub_date"] or "")[:4]
    meta = [source, cats[0] if cats else "", fmt_size(row["size"]), year, license_label(row["license"])]
    acts = []
    if on_node:
        acts.append(f'<a class="tag ok" href="{esc(open_url(on_node, links))}">On this node</a>')
    torrent = safe_url(row["torrent_url"]) or safe_url(row["magnet"])
    if torrent:
        acts.append(link(torrent, "Magnet" if torrent.startswith("magnet:") else ".torrent"))
    acts.append(link(safe_url(row["info_url"]), "Source page"))
    desc = (row["description"] or "").strip()
    desc = f'<div class="ed">{esc(desc[:240])}{"…" if len(desc) > 240 else ""}</div>' if desc else ""
    return (f"<li>{title}{desc}<div class=meta>{esc(' · '.join(m for m in meta if m))}</div>"
            f"<div class=acts>{''.join(a for a in acts if a)}</div></li>")


def query_url(**params) -> str:
    return "/search?" + urllib.parse.urlencode({k: v for k, v in params.items() if v not in ("", None, 0)})


def pager(q, where, cat, page, total) -> str:
    if total <= PAGE_SIZE:
        return ""
    last = (total - 1) // PAGE_SIZE + 1
    parts = []
    if page > 1:
        parts.append(link(query_url(q=q, where=where, cat=cat, page=page - 1), "← Previous"))
    parts.append(f"<span>Page {page} of {last}</span>")
    if page < last:
        parts.append(link(query_url(q=q, where=where, cat=cat, page=page + 1), "Next →"))
    return f'<div class="pager">{"".join(parts)}</div>'


def render(*, q: str, where: str, cat: str, page: int, node, catalog, links: Links,
           stats: dict, path_for) -> bytes:
    """node / catalog: (rows, total) or None when that part isn't shown."""
    opts = "".join(f'<option value="{esc(k)}"{" selected" if k == cat else ""}>{esc(label)}</option>'
                   for k, label, _ in FILTERS)
    wheres = "".join(f'<option value="{k}"{" selected" if k == where else ""}>{label}</option>'
                     for k, label in (("all", "On this node and in the catalog"),
                                      ("node", "Only on this node"), ("catalog", "Only the catalog")))
    out = [f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(q + ' · ' if q else '')}Pharos Ember search</title><style>{CSS}</style></head>
<body><main><header><h1><a href="/">Pharos Ember</a></h1>
<span class="sub">{stats['books']:,} on this node · {stats['catalog']:,} in the catalog</span></header>
<form action="/search" method="get" role="search">
<input type="search" name="q" value="{esc(q)}" placeholder="Title, author or subject" autofocus>
<select name="where" aria-label="Where">{wheres}</select>
<select name="cat" aria-label="Kind">{opts}</select>
<button type="submit">Search</button></form>"""]

    if node is not None:
        rows, total = node
        heading = "On this node" if q else "Newest on this node"
        out.append(f'<h2>{heading} <span class="n">{total:,}</span></h2>')
        if rows:
            out.append("<ol>" + "".join(node_item(e, links) for e in rows) + "</ol>")
            if where == "all" and total > len(rows):
                out.append(f'<a class="more" href="{esc(query_url(q=q, where="node"))}">'
                           f"All {total:,} on this node →</a>")
            elif where == "node":
                out.append(pager(q, where, cat, page, total))
        else:
            out.append('<p class="empty">' + (
                "Nothing on this node matches." if q else
                stats.get("library_error") or "No finished books yet. They appear here as "
                "downloads finish.") + "</p>")

    if catalog is not None:
        rows, total = catalog
        heading = "In the catalog" if q or cat else "Newest in the catalog"
        out.append(f'<h2>{heading} <span class="n">{total:,}</span></h2>')
        if rows:
            out.append("<ol>" + "".join(catalog_item(r, path_for(r["id"]), links) for r in rows) + "</ol>")
            if where == "all" and total > len(rows):
                out.append(f'<a class="more" href="{esc(query_url(q=q, where="catalog", cat=cat))}">'
                           f"All {total:,} in the catalog →</a>")
            elif where == "catalog":
                out.append(pager(q, where, cat, page, total))
        else:
            out.append('<p class="empty">Nothing in the catalog matches.</p>')

    scanned = time.strftime("%H:%M", time.localtime(stats["scanned_at"])) if stats["scanned_at"] else "not yet"
    out.append(f"""<footer>Books on this node were last checked at {esc(scanned)}; new ones show
up within {stats['scan_minutes']} minute{'' if stats['scan_minutes'] == 1 else 's'}. The catalog is also a Torznab indexer for Prowlarr:
add <code>{esc(stats['api_url'])}</code> as a Generic Torznab indexer.</footer>
</main></body></html>""")
    return "".join(out).encode("utf-8")


def render_folder(rel: str, entries: list[tuple[str, bool, int]]) -> bytes:
    """A plain listing of one library folder: (name, is_dir, size)."""
    crumbs = ['<a href="/">Pharos Ember</a>']
    acc = []
    for part in [p for p in rel.split("/") if p]:
        acc.append(part)
        crumbs.append(link(book_url("/".join(acc)) + "/", part))
    items = []
    for name, is_dir, size in entries:
        path = f"{rel.strip('/')}/{name}".strip("/")
        if is_dir:
            items.append(f"<li><span class=t>{link(book_url(path) + '/', name + '/')}</span></li>")
        else:
            items.append(f"<li><span class=t>{link(book_url(path), name)}</span>"
                         f"<div class=meta>{esc(fmt_size(size))}</div>"
                         f"<div class=acts>{link(book_url(path, True), 'Download')}</div></li>")
    body = "<ol>" + "".join(items) + "</ol>" if items else '<p class="empty">This folder is empty.</p>'
    return (f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(rel)} · Pharos Ember</title><style>{CSS}</style></head><body><main>
<header><h1>{' / '.join(crumbs)}</h1></header>{body}</main></body></html>""").encode("utf-8")
