"""The homelab templates: python -m pytest homelab/tests -q (needs PyYAML)."""
import copy
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import check_templates as ct  # noqa: E402

PINNED = ct.main_stack_images()


def test_all_templates_pass():
    assert ct.check() == []


@pytest.fixture(params=sorted(ct.COMPOSES))
def compose(request):
    return request.param, ct.load(ct.COMPOSES[request.param])


def broken(doc, change):
    doc = copy.deepcopy(doc)
    change(doc["services"])
    return doc


def set_env(svc, key, value):
    env = svc.setdefault("environment", {})
    if isinstance(env, list):
        svc["environment"] = [e for e in env if not e.startswith(key + "=")] + [f"{key}={value}"]
    else:
        env[key] = value


@pytest.mark.parametrize("change, message", [
    (lambda s: set_env(s["gluetun"], "WIREGUARD_PRIVATE_KEY", "aGVsbG8gd29ybGQ="), "must be left"),
    (lambda s: s["qbittorrent"].pop("network_mode"), "only Gluetun's network"),
    (lambda s: s["ipfs"].update(network_mode="bridge"), "only Gluetun's network"),
    (lambda s: s["archive-controller"].update(ports=["8080:8080"]), "publishes ports"),
    (lambda s: s["gluetun"].setdefault("ports", []).append("5001:5001"), "Kubo's API"),
    (lambda s: s["torznab"].update(build="./torznab"), "builds an image"),
    (lambda s: s["qbittorrent"].update(image="lscr.io/linuxserver/qbittorrent:latest"), "main stack pins"),
    (lambda s: s["qbittorrent"]["environment"].pop() if isinstance(s["qbittorrent"]["environment"], list)
     else s["qbittorrent"]["environment"].pop("QBIT_PASS"), "QBIT_PASS"),
    (lambda s: set_env(s["archive-controller"], "QBIT_PASS", "something-else"), "different QBIT_PASS"),
])
def test_a_broken_template_is_caught(compose, change, message):
    name, doc = compose
    errs = ct.check_compose(name, broken(doc, change), PINNED)
    assert any(message in e for e in errs), errs


def test_umbrel_needs_its_vpn_config_folder():
    doc = ct.load(ct.COMPOSES["umbrel"])
    def drop(s):
        s["gluetun"]["volumes"] = [v for v in s["gluetun"]["volumes"] if "wireguard" not in v]
    assert any("WireGuard config folder" in e for e in ct.check_compose("umbrel", broken(doc, drop), PINNED))


def test_unraid_secrets_and_commit(tmp_path, monkeypatch):
    tree = ET.parse(ct.UNRAID)
    root = tree.getroot()
    for c in root.findall("Config"):
        if c.get("Target") == "QBIT_PASS":
            c.set("Default", "adminadmin")
    root.find("ComposeSourceCommit").text = "main"
    bad = tmp_path / "t.xml"
    tree.write(bad)
    monkeypatch.setattr(ct, "UNRAID", bad)
    errs = ct.check_unraid()
    assert any("has a default" in e for e in errs)
    assert any("40-character" in e for e in errs)
    ct.release("a" * 40)
    assert "<ComposeSourceCommit>" + "a" * 40 in bad.read_text()
    with pytest.raises(SystemExit):
        ct.release("main")


def test_compose_files_hold_together():
    """docker compose reads each template (skipped where Docker isn't installed)."""
    import shutil
    if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"],
                                                     capture_output=True).returncode:
        pytest.skip("needs docker compose")
    env = {"VPN_SERVICE_PROVIDER": "custom", "WIREGUARD_PRIVATE_KEY": "x", "WIREGUARD_ADDRESSES": "10.0.0.2/32",
           "QBIT_PASS": "placeholder", "TORZNAB_API_KEY": "k", "APPDATA_DIR": "/a", "LIBRARY_DIR": "/l",
           "AppID": "pharos-ember", "PUID": "1000", "PGID": "1000", "TZ": "UTC",
           "APP_DATA_DIR": "/a", "UMBREL_ROOT": "/u", "APP_PASSWORD": "pw123456", "APP_SEED": "s",
           "PATH": __import__("os").environ["PATH"]}
    for name, path in ct.COMPOSES.items():
        files = ["-f", str(path)]
        if name == "umbrel":   # umbrelOS adds app_proxy's image itself
            extra = path.parent / ".ci-app-proxy.yml"
        else:
            extra = None
        try:
            if extra:
                extra.write_text("services:\n  app_proxy:\n    image: getumbrel/app-proxy\n")
                files += ["-f", str(extra)]
            r = subprocess.run(["docker", "compose", *files, "config", "-q"], env=env,
                               capture_output=True, text=True)
            assert r.returncode == 0, (name, r.stderr)
        finally:
            if extra:
                extra.unlink()
    # compose.yaml refuses to start without the VPN key
    r = subprocess.run(["docker", "compose", "-f", str(ct.COMPOSES["compose.yaml"]), "config", "-q"],
                       env={k: v for k, v in env.items() if k != "WIREGUARD_PRIVATE_KEY"},
                       capture_output=True, text=True)
    assert r.returncode != 0 and "WIREGUARD_PRIVATE_KEY" in r.stderr


def test_inline_scripts_follow_the_repo(tmp_path, monkeypatch):
    """A template whose reader or Kubo script, or starting feeds.txt, differs
    from the repo's is caught, and `sync` puts the repo's back."""
    copies = {name: tmp_path / f"{name}.yml" for name in ct.COMPOSES}
    for name, path in ct.COMPOSES.items():
        copies[name].write_text(path.read_text())
    original = copies["casaos"].read_text()
    copies["casaos"].write_text(original.replace("CHECK=$${CHECK_SECONDS:-60}", "CHECK=5", 1))
    monkeypatch.setattr(ct, "COMPOSES", copies)
    errs = ct.check_inline("casaos", ct.load(copies["casaos"]))
    assert errs and "sync" in errs[0]
    assert ct.sync() == [str(copies["casaos"])]
    assert copies["casaos"].read_text() == original


def test_compose_turns_the_scripts_back_into_the_repos(tmp_path):
    """After Compose reads `$$` as `$`, each script is byte for byte the repo's."""
    doc = ct.load(ct.COMPOSES["compose.yaml"])
    reader = doc["services"]["kiwix-reader"]["entrypoint"][2].replace("$$", "$")
    assert reader == (ct.ROOT / "kiwix/reader.sh").read_text()
    kubo = doc["services"]["ipfs"]["entrypoint"][2].replace("$$", "$")
    assert (ct.ROOT / "ipfs/init.sh").read_text() in kubo
    assert kubo.endswith(ct.KUBO_START)
    controller = doc["services"]["archive-controller"]["command"][2].replace("$$", "$")
    assert (ct.ROOT / "feeds.txt").read_text() in controller
    assert controller.rstrip().endswith("exec python app.py")
    qbit = doc["services"]["qbittorrent"]["entrypoint"][2].replace("$$", "$")
    assert (ct.ROOT / "qbittorrent/webui_login.py").read_text() in qbit
    assert qbit.rstrip().endswith("exec /init")
