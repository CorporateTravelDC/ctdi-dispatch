"""common.config.ntfy_url (2026-12-13): the container address in NTFY_URL is swapped for the box's address on the
host (backup pushes were dropped since 11-29), and left alone inside a container."""
from common import config


def test_host_swaps_the_container_name(monkeypatch):
    monkeypatch.setattr(config, "get", lambda k, d="": "http://host.containers.internal:2586" if k == "NTFY_URL" else d)
    monkeypatch.setattr(config, "_in_container", lambda: False)
    assert config.ntfy_url() == f"http://{config.BOX_ADDRESS}:2586"


def test_container_keeps_the_container_name(monkeypatch):
    monkeypatch.setattr(config, "get", lambda k, d="": "http://host.containers.internal:2586" if k == "NTFY_URL" else d)
    monkeypatch.setattr(config, "_in_container", lambda: True)
    assert config.ntfy_url() == "http://host.containers.internal:2586"


def test_other_addresses_are_untouched(monkeypatch):
    monkeypatch.setattr(config, "get", lambda k, d="": "http://127.0.0.1:2586" if k == "NTFY_URL" else d)
    monkeypatch.setattr(config, "_in_container", lambda: False)
    assert config.ntfy_url() == "http://127.0.0.1:2586"
