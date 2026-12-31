#!/usr/bin/env python3
"""Check the homelab templates against each other and the main stack.

    python homelab/check_templates.py                 check everything (CI runs this)
    python homelab/check_templates.py sync            copy kiwix/reader.sh, ipfs/init.sh,
                                                      qbittorrent/webui_login.py and feeds.txt
                                                      into the templates
    python homelab/check_templates.py release COMMIT  put COMMIT (full 40-character
                                                      hash) in the Unraid template

What it holds them to:
  - nothing builds: every service runs a published image
  - the VPN fails closed: qBittorrent, the controller and Kubo use only
    Gluetun's network, publish no ports of their own, and no template carries
    a working VPN key (each must be filled in by the person installing it)
  - Kubo's API (5001) is never published
  - qBittorrent and the controller use the same QBIT_PASS
  - the scripts written into the upstream reader, Kubo and qBittorrent
    images, and the controller's starting feeds.txt, are exactly this repo's
    kiwix/reader.sh, ipfs/init.sh, qbittorrent/webui_login.py and feeds.txt
    (`sync` copies them in)
  - the pharos-ember images carry one tag, equal to each store's app
    version; third-party images that differ from the main stack's pins are
    reported as warnings
  - the Unraid template is well-formed, every Config has its nine
    attributes, secrets are masked with no default
  - Umbrel's app id starts with the store id, and APP_HOST names a service
Needs PyYAML.
"""
from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

HOMELAB = Path(__file__).resolve().parent
ROOT = HOMELAB.parent
COMPOSES = {
    "compose.yaml": HOMELAB / "compose.yaml",
    "casaos": HOMELAB / "casaos" / "Apps" / "PharosEmber" / "docker-compose.yml",
    "umbrel": HOMELAB / "umbrel" / "pharos-ember" / "docker-compose.yml",
}
UNRAID = HOMELAB / "unraid" / "templates" / "pharos-ember.xml"
UMBREL_APP = HOMELAB / "umbrel" / "pharos-ember" / "umbrel-app.yml"
UMBREL_STORE = HOMELAB / "umbrel" / "umbrel-app-store.yml"
OWN = "ghcr.io/sp-squared/pharos-ember-"
BEHIND_VPN = ("qbittorrent", "archive-controller", "ipfs")
VPN_SECRETS = ("WIREGUARD_PRIVATE_KEY", "WIREGUARD_PRESHARED_KEY", "OPENVPN_PASSWORD")
CONFIG_ATTRS = {"Name", "Target", "Default", "Mode", "Description", "Type", "Display", "Required", "Mask"}


class _Loader(yaml.SafeLoader):
    """Compose's own tags (!override, !reset) read as plain values."""


_Loader.add_multi_constructor("!", lambda loader, suffix, node: (
    loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode) else
    loader.construct_mapping(node) if isinstance(node, yaml.MappingNode) else
    loader.construct_scalar(node)))


def load(path: Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        return yaml.load(fh, Loader=_Loader)


def env_of(service: dict) -> dict[str, str]:
    env = service.get("environment") or {}
    if isinstance(env, list):
        return dict(item.split("=", 1) if "=" in item else (item, "") for item in env)
    return {k: "" if v is None else str(v) for k, v in env.items()}


def main_stack_images() -> set[str]:
    images = set()
    for f in ("docker-compose.yml", "gluetun/docker-compose.gluetun.yml"):
        for svc in (load(ROOT / f).get("services") or {}).values():
            if svc.get("image"):
                images.add(svc["image"])
    for f in ("controller/Dockerfile", "torznab/Dockerfile"):
        images |= set(re.findall(r"^FROM\s+(\S+)", (ROOT / f).read_text(), re.M))
    return images


def check_compose(name: str, doc: dict, pinned: set[str]) -> list[str]:
    errs = []
    services = doc.get("services") or {}
    for svc_name, svc in services.items():
        where = f"{name}: {svc_name}"
        if "build" in svc:
            errs.append(f"{where} builds an image; templates must use published images")
        image = svc.get("image")
        if svc_name == "app_proxy" and name == "umbrel":
            continue
        if not image:
            errs.append(f"{where} has no image")
        elif not image.startswith(OWN) and pinned is not None and image not in pinned:
            errs.append(f"{where}: {image} isn't the version the main stack pins")
        for p in svc.get("ports") or []:
            target = str(p.get("target") if isinstance(p, dict) else p).rsplit(":", 1)[-1].split("/")[0]
            if target == "5001":
                errs.append(f"{where} publishes Kubo's API (5001)")
        env = env_of(svc)
        for key in VPN_SECRETS:
            value = env.get(key, "")
            if value and not re.fullmatch(r"\$\{" + key + r"(:\?[^}]*|:-)\}", value):
                errs.append(f"{where}: {key} has a value; it must be left for the installer to fill in")
    if "gluetun" not in services:
        return errs + [f"{name}: no gluetun service"]
    for svc_name in BEHIND_VPN:
        svc = services.get(svc_name)
        if not svc:
            errs.append(f"{name}: no {svc_name} service")
            continue
        if svc.get("network_mode") != "service:gluetun":
            errs.append(f"{name}: {svc_name} must use only Gluetun's network (network_mode: service:gluetun)")
        if svc.get("ports"):
            errs.append(f"{name}: {svc_name} publishes ports; publish them on gluetun")
    gl = env_of(services["gluetun"])
    if gl.get("VPN_SERVICE_PROVIDER") == "custom":
        mounts = [str(v.get("target") if isinstance(v, dict) else v).split(":")[1]
                  for v in services["gluetun"].get("volumes") or []]
        if "/gluetun/wireguard" not in mounts:
            errs.append(f"{name}: custom VPN provider without a WireGuard config folder")
    elif gl.get("VPN_SERVICE_PROVIDER", "") not in ("",) and "${" not in gl.get("VPN_SERVICE_PROVIDER", ""):
        errs.append(f"{name}: VPN_SERVICE_PROVIDER is set; leave it for the installer")
    a = env_of(services["qbittorrent"]).get("QBIT_PASS")
    b = env_of(services["archive-controller"]).get("QBIT_PASS", "")
    if a is None:
        errs.append(f"{name}: qbittorrent has no QBIT_PASS for its login")
    elif not (a == b or re.sub(r":\?[^}]*", "", a) == b):
        errs.append(f"{name}: qbittorrent and archive-controller use different QBIT_PASS ({a!r}, {b!r})")
    return errs


def own_tags(doc: dict) -> set[str]:
    return {svc["image"].rsplit(":", 1)[1] for svc in (doc.get("services") or {}).values()
            if str(svc.get("image", "")).startswith(OWN)}


def check_unraid() -> list[str]:
    errs = []
    root = ET.parse(UNRAID).getroot()
    if root.tag != "Container" or root.get("version") != "2":
        errs.append("unraid: root must be <Container version=\"2\">")
    for tag in ("Name", "Overview", "Repository", "Project", "Support", "Category", "Icon"):
        if not (root.findtext(tag) or "").strip():
            errs.append(f"unraid: <{tag}> is empty")
    if root.findtext("AppTemplateType") == "compose":
        path = ROOT / root.findtext("ComposeProjectPath", "")
        if not (path / "compose.yaml").is_file():
            errs.append(f"unraid: ComposeProjectPath has no compose.yaml ({path})")
        if not re.fullmatch(r"[0-9a-f]{40}", root.findtext("ComposeSourceCommit", "")):
            errs.append("unraid: ComposeSourceCommit must be a full 40-character commit")
    names = set()
    for c in root.findall("Config"):
        missing = CONFIG_ATTRS - set(c.attrib)
        if missing:
            errs.append(f"unraid: Config {c.get('Name')} lacks {', '.join(sorted(missing))}")
        if c.get("Mask") == "true" and c.get("Default"):
            errs.append(f"unraid: secret {c.get('Name')} has a default")
        names.add(c.get("Target"))
    compose_vars = set(re.findall(r"\$\{([A-Z_]+)", (HOMELAB / "compose.yaml").read_text()))
    for t in names - compose_vars:
        errs.append(f"unraid: Config {t} isn't a variable of compose.yaml")
    return errs


def check_umbrel(doc: dict) -> list[str]:
    errs = []
    app, store = load(UMBREL_APP), load(UMBREL_STORE)
    for key in ("manifestVersion", "id", "name", "version", "tagline", "icon", "category", "port",
                "description", "developer", "website", "repo", "support", "submitter"):
        if app.get(key) in (None, ""):
            errs.append(f"umbrel: umbrel-app.yml has no {key}")
    if not str(app.get("id", "")).startswith(store["id"] + "-"):
        errs.append(f"umbrel: app id {app.get('id')} must start with the store id {store['id']}-")
    host = env_of(doc["services"]["app_proxy"]).get("APP_HOST", "")
    m = re.fullmatch(re.escape(str(app.get("id"))) + r"_(.+)_1", host)
    if not m or m.group(1) not in doc["services"]:
        errs.append(f"umbrel: APP_HOST {host} must be {app.get('id')}_<service>_1")
    return errs


# --------------------------------------------------------------- inline scripts
# The templates run upstream images, so this repo's small scripts are written
# into the Compose files (with $ doubled, which Compose turns back into $).
KUBO_START = "exec /sbin/tini -- /usr/local/bin/start_ipfs daemon --migrate=true --agent-version-suffix=docker\n"


def _escaped(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8").replace("$", "$$")


def inline_scripts() -> dict[tuple[str, str], list[str]]:
    """{(service, key): the value it must have}."""
    reader = _escaped("kiwix/reader.sh")
    kubo = ("cat > /container-init.d/050-pharos-ember.sh <<'PHAROS_INIT'\n" + _escaped("ipfs/init.sh")
            + "PHAROS_INIT\nchmod 755 /container-init.d/050-pharos-ember.sh\n" + KUBO_START)
    controller = ("if [ -d /config ] && [ ! -e /config/feeds.txt ]; then\n"
                  "cat > /config/feeds.txt <<'PHAROS_FEEDS'\n" + _escaped("feeds.txt") + "PHAROS_FEEDS\n"
                  'chown "$${PUID:-1000}:$${PGID:-1000}" /config/feeds.txt || true\n'
                  'echo "wrote a starting feeds.txt; edit it to choose what this node seeds"\n'
                  "fi\n"
                  "exec python app.py\n")
    qbit = ("cat > /tmp/webui_login.py <<'PHAROS_LOGIN'\n" + _escaped("qbittorrent/webui_login.py")
            + "PHAROS_LOGIN\npython3 /tmp/webui_login.py\nexec /init\n")
    return {("kiwix-reader", "entrypoint"): ["/bin/sh", "-c", reader],
            ("ipfs", "entrypoint"): ["/bin/sh", "-c", kubo],
            ("qbittorrent", "entrypoint"): ["/bin/sh", "-c", qbit],
            ("archive-controller", "command"): ["/bin/sh", "-c", controller]}


def check_inline(name: str, doc: dict) -> list[str]:
    errs = []
    for (svc, key), want in inline_scripts().items():
        if (doc.get("services", {}).get(svc) or {}).get(key) != want:
            errs.append(f"{name}: {svc} {key} isn't this repo's script; run "
                        "`python homelab/check_templates.py sync`")
    return errs


def _block(key: str, value: list[str]) -> str:
    lines = [f"    {key}:", f"      - {value[0]}", f"      - {value[1]}", "      - |"]
    lines += [("        " + ln) if ln else "" for ln in value[2].rstrip("\n").split("\n")]
    return "\n".join(lines) + "\n"


def sync() -> list[str]:
    """Rewrite the inline scripts in each Compose file; returns the files changed."""
    changed = []
    for name, path in COMPOSES.items():
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines(keepends=True)
        for (svc, key), want in inline_scripts().items():
            i = next(n for n, ln in enumerate(lines) if ln.rstrip("\n") == f"  {svc}:")
            j = next(n for n in range(i + 1, len(lines)) if lines[n].startswith(f"    {key}:"))
            k = j + 1
            while k < len(lines) and (not lines[k].strip() or lines[k].startswith("      ")):
                k += 1
            while lines[k - 1].strip() == "":     # keep the blank line before the next key
                k -= 1
            lines[j:k] = [_block(key, want)]
        new = "".join(lines)
        if new != text:
            path.write_text(new, encoding="utf-8")
            changed.append(str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path))
    return changed


def drift() -> list[str]:
    """Images whose version differs from the main stack's. Reported, not
    failed: Dependabot bumps each folder in its own pull request, so the two
    differ until both are merged."""
    pinned = main_stack_images()
    out = []
    for name, path in COMPOSES.items():
        out += [e for e in check_compose(name, load(path), pinned) if "main stack pins" in e]
    return out


def check() -> list[str]:
    errs, tags = [], set()
    docs = {}
    for name, path in COMPOSES.items():
        docs[name] = load(path)
        errs += check_compose(name, docs[name], None)
        tags |= own_tags(docs[name])
    unraid_repo = ET.parse(UNRAID).getroot().findtext("Repository", "")
    if unraid_repo.startswith(OWN):
        tags.add(unraid_repo.rsplit(":", 1)[1])
    versions = {"casaos": str(docs["casaos"]["x-casaos"]["version"]),
                "umbrel": str(load(UMBREL_APP)["version"])}
    if len(tags) != 1:
        errs.append(f"the pharos-ember images carry different tags: {sorted(tags)}")
    for store, v in versions.items():
        if tags and v not in tags:
            errs.append(f"{store}: app version {v} differs from the image tag {sorted(tags)}")
    errs += check_unraid() + check_umbrel(docs["umbrel"])
    for name, doc in docs.items():
        errs += check_inline(name, doc)
    return errs


def release(commit: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise SystemExit("give the full 40-character commit, lower case")
    text = UNRAID.read_text(encoding="utf-8")
    text = re.sub(r"<ComposeSourceCommit>[^<]*</ComposeSourceCommit>",
                  f"<ComposeSourceCommit>{commit}</ComposeSourceCommit>", text)
    UNRAID.write_text(text, encoding="utf-8")
    print(f"Unraid template now installs commit {commit}")


def main(argv: list[str]) -> int:
    if argv == ["sync"]:
        changed = sync()
        print("updated " + ", ".join(changed) if changed else "templates already match the scripts")
        return 0
    if argv[:1] == ["release"] and len(argv) == 2:
        release(argv[1])
        return 0
    if argv:
        print(__doc__)
        return 2
    errs = check()
    for e in errs:
        print("FAIL", e)
    for w in drift():
        print("WARN", w, "(update the other folder to match)")
    if not errs:
        print("homelab templates: all checks passed")
        if ET.parse(UNRAID).getroot().findtext("ComposeSourceCommit") == "0" * 40:
            print("note: the Unraid template has no release commit yet "
                  "(python homelab/check_templates.py release <commit>)")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
