"""common.config.ntfy_url (2026-12-13): the container address in NTFY_URL is swapped for the box's address on the
host (backup pushes were dropped since 11-29).

2026-12-21: inside a container too. The 12-13 test kept the alias in a container, which contradicts the operator's
address rule (2026-11-04: anything that goes into another container uses 100.x.x.x, hard-set; ntfy is always
another container). The default is the literal hard-set address."""
from common import config


def test_host_swaps_the_container_name(monkeypatch):
    monkeypatch.setattr(config, "get", lambda k, d="": "http://host.containers.internal:2586" if k == "NTFY_URL" else d)
    monkeypatch.setattr(config, "_in_container", lambda: False)
    assert config.ntfy_url() == f"http://{config.BOX_ADDRESS}:2586"


def test_container_swaps_the_container_name_too(monkeypatch):
    monkeypatch.setattr(config, "get", lambda k, d="": "http://host.containers.internal:2586" if k == "NTFY_URL" else d)
    monkeypatch.setattr(config, "_in_container", lambda: True)
    assert config.ntfy_url() == "http://100.x.x.x:2586"


def test_default_is_the_hardset_address(monkeypatch):
    monkeypatch.setattr(config, "get", lambda k, d="": d)
    for inside in (True, False):
        monkeypatch.setattr(config, "_in_container", lambda inside=inside: inside)
        assert config.ntfy_url() == "http://100.x.x.x:2586" == config.NTFY_HARDSET_URL


def test_other_addresses_are_untouched(monkeypatch):
    monkeypatch.setattr(config, "get", lambda k, d="": "http://127.0.0.1:2586" if k == "NTFY_URL" else d)
    monkeypatch.setattr(config, "_in_container", lambda: False)
    assert config.ntfy_url() == "http://127.0.0.1:2586"
