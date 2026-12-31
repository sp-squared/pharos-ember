# Security

## Reporting a problem

If you find a security problem in Pharos Ember, such as a way traffic could
leave outside the VPN, a service exposed beyond 127.0.0.1 by default, or a
way for a feed or catalog to run code or write outside `DATA_DIR`, please
report it privately:

- Use **Report a vulnerability** on the repository's **Security** tab on
  GitHub, if it is shown.
- If it isn't, open an issue that says only that you have a security report
  and how to reach you, with no details, and the maintainer will get in
  touch.

Please don't post details publicly until a fix is out.

## Keeping your own node safe

- `.env` holds your VPN key, passwords and API keys. It is in `.gitignore`;
  never commit it, paste it, or share a screenshot of it.
- If a key or password leaks, revoke it with your provider (Proton VPN,
  Mullvad, Tailscale and so on) and make a new one. Removing it from a
  message or a commit does not undo the leak.
- Keep the WebUI, reader, IPFS gateway and Torznab bound to 127.0.0.1 (the
  default) unless you need them on your LAN. Kubo's API on 5001 has full
  control of the IPFS node and always stays local.
- Use Tailscale `serve`, never `funnel`, for remote access, so nothing is
  open to the whole internet.
- Run `gluetun/verify-vpn.sh` after setup and after changing VPN settings to
  check that torrent traffic only leaves through the tunnel. Leave
  `VPN_GUARD=true`: the controller then stops every torrent while the tunnel
  is down (`docker exec alexandria-controller python app.py vpn` shows what
  it sees).
- Use long random values for `QBIT_PASS` and `TORZNAB_API_KEY`. The
  controller and the indexer refuse to start with empty, placeholder or
  well-known default values.
- CI checks that every web page and API is published on 127.0.0.1 by
  default (`.github/scripts/check_binds.py`).
- Use a separate WireGuard key for this node rather than one shared with
  your router or other devices.
