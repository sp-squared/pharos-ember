"""Node publishing against a mocked Kubo RPC API served over HTTP (stdlib
server; no IPFS needed)."""
import base64
import hashlib
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import manifest
import publish
from kubo import Kubo, KuboError
from statedb import StateDB
from test_allocator import setup

NAME = "k51qzi5uqu5dlvj2baxnqndepeb86cbk3ng7n3i46uzyxzyqj2xjonzllnv0v8"


class FakeKubo:
    def __init__(self):
        self.keys, self.pins, self.records, self.calls = {}, set(), {}, []
        self.fail_publish = None
        self.blobs = {}
        server = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._reply(405, {"Message": "405 - Method Not Allowed", "Code": 0, "Type": "error"})

            def do_POST(self):
                url = urllib.parse.urlsplit(self.path)
                path = url.path.removeprefix("/api/v0/")
                q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                server.calls.append((path, q))
                if path == "key/list":
                    assert q.get("ipns-base") == "base36"
                    return self._reply(200, {"Keys": [{"Name": "self", "Id": "k51self"}] + [
                        {"Name": n, "Id": i} for n, i in server.keys.items()]})
                if path == "key/gen":
                    assert q["type"] == "ed25519"
                    server.keys[q["arg"]] = NAME
                    return self._reply(200, {"Name": q["arg"], "Id": NAME})
                if path == "add":
                    assert q["pin"] == "true" and q["cid-version"] == "1"
                    data = body.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
                    cid = "bafkrei" + base64.b32encode(hashlib.sha256(data).digest()).decode().lower()[:52]
                    server.blobs[cid] = data
                    server.pins.add(cid)
                    return self._reply(200, {"Name": "node-manifest.json", "Hash": cid, "Size": "1"})
                if path == "name/publish":
                    if server.fail_publish:
                        return self._reply(500, {"Message": server.fail_publish, "Code": 0})
                    name = server.keys[q["key"]]
                    server.records[name] = q["arg"]
                    return self._reply(200, {"Name": name, "Value": q["arg"]})
                if path == "name/resolve":
                    name = q["arg"].removeprefix("/ipns/")
                    if name not in server.records:
                        return self._reply(500, {"Message": "routing: not found"})
                    return self._reply(200, {"Path": server.records[name]})
                if path == "cat":
                    cid = q["arg"].removeprefix("/ipfs/")
                    if cid not in server.blobs:
                        return self._reply(500, {"Message": "block was not found locally"})
                    data = server.blobs[cid][: int(q.get("length", 1 << 40))]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    return self.wfile.write(data)
                if path == "pin/rm":
                    if q["arg"] not in server.pins:
                        return self._reply(500, {"Message": "not pinned or pinned indirectly"})
                    server.pins.discard(q["arg"])
                    return self._reply(200, {"Pins": [q["arg"]]})
                return self._reply(404, {"Message": f"unknown {path}"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def kubo():
    k = FakeKubo()
    yield k
    k.close()


def make_publisher(kubo, clock, republish=12 * 3600):
    db = StateDB(":memory:", now=lambda: clock["t"])
    return publish.Publisher(Kubo(kubo.url), db, lambda: clock["t"], republish_seconds=republish)


def test_key_is_made_once_and_kept(kubo):
    clock = {"t": 1000}
    p = make_publisher(kubo, clock)
    assert p.node_name() == NAME
    assert p.node_name() == NAME
    assert [c for c, _ in kubo.calls].count("key/gen") == 1
    assert p.state()["name"] == NAME


def test_publish_only_when_changed_or_due(kubo):
    clock = {"t": 1000}
    p = make_publisher(kubo, clock)
    p.node_name()
    st = p.publish(b'{"a":1}')
    first = st["cid"]
    assert kubo.records[NAME] == f"/ipfs/{first}" and st["published_at"] == 1000
    clock["t"] += 3600
    p.publish(b'{"a":1}')                                     # same bytes, not due yet
    assert [c for c, _ in kubo.calls].count("name/publish") == 1
    clock["t"] += 12 * 3600
    p.publish(b'{"a":1}')                                     # due again: republish
    assert [c for c, _ in kubo.calls].count("name/publish") == 2
    st = p.publish(b'{"a":2}')                                # changed: publish, unpin old
    assert st["cid"] != first and first not in kubo.pins and st["cid"] in kubo.pins
    assert kubo.records[NAME] == f"/ipfs/{st['cid']}"


def test_failed_publish_is_kept_and_retried(kubo):
    clock = {"t": 1000}
    p = make_publisher(kubo, clock)
    p.node_name()
    kubo.fail_publish = "context deadline exceeded"
    st = p.publish(b'{"a":1}')
    assert "context deadline exceeded" in st["error"] and "cid" not in st
    assert not kubo.pins                                      # nothing left pinned for it
    kubo.fail_publish = None
    clock["t"] += 60
    st = p.publish(b'{"a":1}')                                # retried on the next cycle
    assert st["error"] is None and kubo.records[NAME] == f"/ipfs/{st['cid']}"


def test_kubo_down_is_a_kubo_error():
    with pytest.raises(KuboError, match="not reachable"):
        Kubo("http://127.0.0.1:9", timeout=2).key_id("x")


def test_cycle_publishes_manifest_with_node_name(tmp_path, kubo):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 2}, max_storage=10 * 1024 ** 3,
                      federation_publish=True, ipfs_api=kubo.url)
    alloc.run_once()
    qb.finish("a", swarm_seeds=2)
    alloc.run_once()
    m = json.loads(open(alloc.cfg.manifest_file).read())
    assert m["node"] == NAME and len(m["items"]) == 1
    cid = alloc.publisher.state()["cid"]
    assert kubo.records[NAME] == f"/ipfs/{cid}"
    assert json.loads(kubo.blobs[cid]) == m                   # what was published is the file


def test_publishing_off_by_default_never_calls_kubo(tmp_path, kubo):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 2}, max_storage=10 * 1024 ** 3, ipfs_api=kubo.url)
    assert alloc.run_once()["added"] == ["a"]
    assert kubo.calls == []
    assert json.loads(open(alloc.cfg.manifest_file).read())["node"] is None


def test_kubo_down_does_not_stop_the_cycle(tmp_path):
    alloc, qb = setup(tmp_path, {"a": 1}, {"a": 2}, max_storage=10 * 1024 ** 3,
                      federation_publish=True, ipfs_api="http://127.0.0.1:9")
    assert alloc.run_once()["added"] == ["a"]
    assert manifest.FILE_NAME in alloc.cfg.manifest_file
    assert json.loads(open(alloc.cfg.manifest_file).read())["node"] is None
