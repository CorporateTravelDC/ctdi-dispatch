"""tests/scripts/test_pihole_lists.py -- config/pihole/lists (the exported copy of the live DNS lists) is well-formed,
agrees with its lists.json, and carries no local, private or tailnet entry (2026-12-11)."""
from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
LISTS = REPO / "config" / "pihole" / "lists"
NAMES = ("deny-exact", "deny-regex", "allow-exact", "allow-regex", "adlists", "doh-ip4", "doh-ip6")
DOMAIN_RE = re.compile(r"^[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?(\.[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?)+$")
REGEX_RE = re.compile(r"^[^\s\"'`]{1,255}$")
URL_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~%/+-]*)?$")
LOCAL = ("ts.net", "local", "lan", "home.arpa", "internal", "localdomain", "localhost", "arpa")


def body(name: str) -> list[str]:
    return [ln for ln in (LISTS / f"{name}.txt").read_text().splitlines() if ln and not ln.startswith("#")]


def test_files_and_headers():
    for n in NAMES:
        t = (LISTS / f"{n}.txt").read_text()
        assert t.startswith(f"# {n}.txt -- ") and "# generated-at: " in t and "# entries: " in t
    assert (LISTS / "lists.json").is_file() and (LISTS / "CHANGES.md").is_file()
    assert not (LISTS / "gig-apps").exists() and not (LISTS / "gig-observations.json").exists()


def test_lists_json_matches_the_text_files():
    d = json.loads((LISTS / "lists.json").read_text())
    sec = {"deny-exact": d["deny"]["exact"], "deny-regex": d["deny"]["regex"], "allow-exact": d["allow"]["exact"],
           "allow-regex": d["allow"]["regex"], "adlists": d["adlists"]["block"], "doh-ip4": d["doh"]["ip4"],
           "doh-ip6": d["doh"]["ip6"]}
    for n in NAMES:
        assert body(n) == sec[n], n
        assert d["counts"][n] == len(sec[n])


@pytest.mark.parametrize("name", NAMES)
def test_entries_are_valid_and_carry_nothing_local(name):
    for e in body(name):
        if name.endswith("exact"):
            assert DOMAIN_RE.match(e) and not any(e == s or e.endswith("." + s) for s in LOCAL), e
        elif name.endswith("regex"):
            assert REGEX_RE.match(e)
        elif name == "adlists":
            assert URL_RE.match(e)
        else:
            net = ipaddress.ip_network(e, strict=False)
            assert net.is_global and net.version == int(name[-1]), e
