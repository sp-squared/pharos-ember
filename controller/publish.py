"""Publish the node manifest over IPFS under the node's own key (IPNS).

With FEDERATION_PUBLISH=true, the controller asks Kubo for a key called
`pharos-ember-node` (made once, kept in Kubo's own volume). The key's IPNS
name, `k51...`, is this node's address: give it to the people whose nodes
should read yours. Each cycle the controller adds node-manifest.json to Kubo
(pinned) and points the IPNS name at it, when the manifest changed or the last
publish is older than FEDERATION_REPUBLISH_HOURS. Kubo signs every IPNS record
with the key, so nobody else can publish under this address or change what it
points to.

Anyone with the address can then read the manifest:
    ipfs name resolve /ipns/k51...       then   ipfs cat <cid>
    http://localhost:8082/ipns/k51...    (this node's gateway)

Off by default: publishing tells the IPFS network (the DHT) that this key
exists and serves this list, from the VPN's address. Nothing changes until
FEDERATION_PUBLISH=true is set in .env.

    docker exec alexandria-controller python app.py node    shows the address
"""
from __future__ import annotations

import logging

from kubo import Kubo, KuboError

log = logging.getLogger("alexandria.publish")
KEY_NAME = "pharos-ember-node"
STATE_KEY = "node_publish"


class Publisher:
    def __init__(self, kubo: Kubo, db, now, republish_seconds: float = 12 * 3600,
                 lifetime: str = "48h", publish_timeout: float = 300):
        self.kubo, self.db, self.now = kubo, db, now
        self.republish, self.lifetime, self.publish_timeout = (
            republish_seconds, lifetime, publish_timeout)

    def state(self) -> dict:
        return self.db.get_kv(STATE_KEY, {}) or {}

    def _save(self, **fields) -> dict:
        st = {**self.state(), **fields}
        self.db.set_kv(STATE_KEY, st)
        return st

    def node_name(self) -> str:
        """This node's IPNS name, making the key the first time."""
        name = self.kubo.key_id(KEY_NAME)
        if name is None:
            name = self.kubo.key_gen(KEY_NAME)
            log.info("made this node's IPNS key %s: its address is %s", KEY_NAME, name)
        if self.state().get("name") != name:
            self._save(name=name)
        return name

    def publish(self, data: bytes) -> dict:
        """Add the manifest bytes and publish them if they changed or the
        record is due again. Returns the publish state."""
        st = self.state()
        cid = self.kubo.add(data, "node-manifest.json")
        due = (cid != st.get("cid") or st.get("error")
               or self.now() - (st.get("published_at") or 0) >= self.republish)
        if not due:
            return st
        try:
            name = self.kubo.publish(cid, KEY_NAME, lifetime=self.lifetime,
                                     timeout=self.publish_timeout)
        except KuboError as exc:
            if cid != st.get("cid"):
                self.kubo.unpin(cid)          # keep only what the record points to
            log.warning("could not publish the node manifest: %s", exc)
            return self._save(error=str(exc)[:300], error_at=self.now())
        old = st.get("cid")
        st = self._save(name=name, cid=cid, published_at=self.now(), error=None, error_at=None)
        if old and old != cid:
            try:
                self.kubo.unpin(old)
            except KuboError as exc:
                log.debug("could not unpin the earlier manifest %s: %s", old, exc)
        log.info("published the node manifest at /ipns/%s (-> /ipfs/%s)", name, cid)
        return st
