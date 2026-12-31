# Contributing to Pharos Ember

Thanks for helping keep open knowledge seeded. Bug reports, fixes, new open
sources for `feeds.txt` or `torznab/sources.txt`, and better docs are all
welcome.

## Before you open an issue

- Search the existing issues first.
- Say what you ran, what you expected and what happened, with your OS,
  Docker version and VPN provider.
- Paste logs from `docker logs <container>`, but **remove anything secret
  first**: never post your `.env`, a WireGuard or Tailscale key, a password,
  a Torznab API key or your real IP address. If one gets posted by accident,
  revoke it with your provider and make a new one; deleting the comment is
  not enough.
- Security problems go through `SECURITY.md`, not a public issue.

## Working on the code

```bash
git clone https://github.com/sp-squared/pharos-ember
cd pharos-ember
cp .env.example .env          # Windows PowerShell: Copy-Item .env.example .env
```

Run the tests before you send a change (they need no VPN, Docker or
internet):

```bash
pip install requests defusedxml libzim pytest
(cd controller && python -m pytest -q)
(cd torznab && python -m pytest -q)
python -m unittest discover -s qbittorrent/tests
python -m pytest seed-kits/tests -q
```

To try the whole stack without a VPN account, use
`docker-compose.novpn.yml` as the README describes. Check that the merged
compose files still parse with `docker compose config`.

## Pull requests

- One change per pull request, on its own branch, with tests where the
  change touches code.
- Keep the scripts that run inside containers (`*.sh`) with Linux line
  endings; `.gitattributes` does this when you work through git.
- Keep `seed-kits` and `feeds.txt` to works that are public domain or
  openly licensed, and note the license and source of anything new.
- Update the README or the folder's own notes when you change how something
  is set up.
- Never commit `.env` or anything from `DATA_DIR`. `.gitignore` covers the
  usual paths, but check `git status` before you commit.

## License

Pharos Ember is licensed under the GNU AGPL-3.0-or-later. By sending a
contribution you agree that it is released under that license.
