import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest


@pytest.fixture(autouse=True)
def _no_compose_network(monkeypatch):
    """The Kiwix reader, Gluetun and the controller's status file exist only
    in Compose; tests that need them set these to their own fakes."""
    for name in ("KIWIX_INTERNAL_URL", "VPN_STATUS_URL", "STATUS_FILE"):
        monkeypatch.setenv(name, "")
    for name in list(__import__("os").environ):
        if name.startswith("ALERT_"):
            monkeypatch.delenv(name)
