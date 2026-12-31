"""The start-up check on TORZNAB_API_KEY."""
import pytest

import app


@pytest.mark.parametrize("key", ["", "   ", "changeme", "your-api-key", "placeholder",
                                 "<api key>", "xxxxxxxxxxxx", "12345678", "torznab"])
def test_empty_or_placeholder_keys_are_refused(key):
    errors, _ = app.api_key_problems(key)
    assert errors


def test_key_length():
    assert "shorter than 8" in app.api_key_problems("k9Lz2v")[0][0]
    errors, warnings = app.api_key_problems("k9Lz2vQr7Wm")
    assert not errors and "fewer than 20" in warnings[0]
    assert app.api_key_problems("f3a9c1e07b5d4a8e9c2b6d1f0a7e3c5b") == ([], [])


def test_main_refuses_to_start_with_an_empty_key(monkeypatch, caplog):
    monkeypatch.setenv("API_KEY", "")
    monkeypatch.setattr(app, "Node", lambda s: pytest.fail("must not start"))
    assert app.main() == 1
    assert "TORZNAB_API_KEY is empty" in caplog.text


def test_main_never_logs_the_key(monkeypatch, caplog):
    monkeypatch.setenv("API_KEY", "changeme-now")
    monkeypatch.setattr(app, "Node", lambda s: pytest.fail("must not start"))
    assert app.main() == 1
    assert "changeme-now" not in caplog.text
