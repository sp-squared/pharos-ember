"""qbit_preseed.py: qBittorrent's first settings for the homelab templates."""
import hashlib
import base64
import os

import pytest

import qbit_preseed as qp


def conf(tmp_path):
    return (tmp_path / "qBittorrent" / "qBittorrent.conf").read_text()


def test_fresh_volume_gets_login_paths_and_tunnel(tmp_path):
    env = {"QBIT_USER": "admin", "QBIT_PASS": "s3cret-pass", "TORRENT_PORT": "51413"}
    assert qp.preseed(str(tmp_path), env) == "written"
    text = conf(tmp_path)
    sections = qp.parse(text)
    assert qp.get(sections, "Preferences", "WebUI\\Username") == "admin"
    assert qp.check_password(qp.get(sections, "Preferences", "WebUI\\Password_PBKDF2"), "s3cret-pass")
    assert not qp.check_password(qp.get(sections, "Preferences", "WebUI\\Password_PBKDF2"), "wrong")
    assert qp.get(sections, "BitTorrent", "Session\\DefaultSavePath") == "/downloads/complete"
    assert qp.get(sections, "BitTorrent", "Session\\TempPath") == "/downloads/incomplete"
    assert qp.get(sections, "BitTorrent", "Session\\Interface") == "tun0"
    assert qp.get(sections, "BitTorrent", "Session\\Port") == "51413"
    assert qp.get(sections, "Preferences", "Connection\\UPnP") == "false"
    assert oct(os.stat(tmp_path / "qBittorrent" / "qBittorrent.conf").st_mode & 0o777) == "0o600"


def test_matches_qbittorrents_own_format():
    # qBittorrent: PBKDF2-HMAC-SHA512, 100,000 rounds, 16-byte salt, 64-byte key,
    # base64 "salt:key" inside @ByteArray(...)
    salt = bytes(range(16))
    value = qp.pbkdf2_value("adminadmin", salt)
    key = hashlib.pbkdf2_hmac("sha512", b"adminadmin", salt, 100_000, 64)
    assert value == f'"@ByteArray({base64.b64encode(salt).decode()}:{base64.b64encode(key).decode()})"'


def test_a_password_already_set_is_left_alone(tmp_path):
    assert qp.preseed(str(tmp_path), {"QBIT_PASS": "first-pass"}) == "written"
    before = conf(tmp_path)
    assert qp.preseed(str(tmp_path), {"QBIT_PASS": "other-pass"}) == "unchanged"
    assert conf(tmp_path) == before


def test_existing_file_without_login_keeps_its_settings(tmp_path):
    (tmp_path / "qBittorrent").mkdir()
    (tmp_path / "qBittorrent" / "qBittorrent.conf").write_text(
        "[BitTorrent]\nSession\\Port=6881\n\n[Preferences]\nWebUI\\Address=*\nDownloads\\SavePath=/x/\n")
    assert qp.preseed(str(tmp_path), {"QBIT_USER": "me", "QBIT_PASS": "longenough"}) == "login added"
    sections = qp.parse(conf(tmp_path))
    assert qp.get(sections, "Preferences", "Downloads\\SavePath") == "/x/"
    assert qp.get(sections, "Preferences", "WebUI\\Username") == "me"
    assert qp.get(sections, "BitTorrent", "Session\\Interface") is None   # only fresh files get it


@pytest.mark.parametrize("env", [{}, {"QBIT_PASS": "short"}, {"QBIT_PASS": "longenough", "QBIT_USER": "a=b"}])
def test_refuses_a_login_qbittorrent_wont_take(tmp_path, env):
    with pytest.raises(ValueError):
        qp.preseed(str(tmp_path), env)
    assert not (tmp_path / "qBittorrent").exists()


def test_main_reports_and_fails_cleanly(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("QBIT_PASS", "x")
    assert qp.main([str(tmp_path)]) == 1
    assert "at least 6" in capsys.readouterr().err
    monkeypatch.setenv("QBIT_PASS", "good-password")
    monkeypatch.setenv("PUID", str(os.getuid()))
    monkeypatch.setenv("PGID", str(os.getgid()))
    assert qp.main([str(tmp_path)]) == 0
    assert "written" in capsys.readouterr().out


def test_a_password_moved_by_qbittorrent_5_is_left_alone(tmp_path):
    (tmp_path / "qBittorrent").mkdir()
    text = "[WebUI]\nUsername=me\nPassword_PBKDF2=\"@ByteArray(abc:def)\"\n"
    (tmp_path / "qBittorrent" / "qBittorrent.conf").write_text(text)
    assert qp.preseed(str(tmp_path), {"QBIT_PASS": "longenough"}) == "unchanged"
    assert conf(tmp_path) == text
