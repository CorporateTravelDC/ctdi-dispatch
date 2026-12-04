"""
2026-11-30 (operator: one known list of synthetic values, reconciled everywhere): the machine-readable
"known-good" block in docs/SYNTHETIC_FIXTURES.md must agree with the guards themselves. Every value listed
must pass the public scrub's own allowlists, so the doc can never recommend a value the push would refuse.
"""
from __future__ import annotations

import importlib.util
import ipaddress
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DOC = REPO / "docs" / "SYNTHETIC_FIXTURES.md"


def load_scrub():
    spec = importlib.util.spec_from_file_location("scrub_public_tree_fx", REPO / "scripts" / "scrub-public-tree.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m


def known_good() -> list[tuple[str, str]]:
    text = DOC.read_text()
    block = re.search(r"```known-good\n(.*?)```", text, re.S)
    assert block, "docs/SYNTHETIC_FIXTURES.md lost its known-good block"
    out = []
    for line in block.group(1).splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            kind, value = line.split(None, 1)
            out.append((kind, value.strip()))
    return out


def test_block_covers_every_kind():
    kinds = {k for k, _ in known_good()}
    assert {"uuid", "ipv4", "email", "domain", "tail", "hex", "callsign"} <= kinds


def test_uuids_pass_the_scrub():
    m = load_scrub()
    for kind, v in known_good():
        if kind == "uuid":
            b = v.encode()
            assert m.ALLOWED_UUID_RE.fullmatch(b) or b in m.ALLOWED_UUIDS, v


def test_ipv4s_pass_the_scrub():
    m = load_scrub()
    for kind, v in known_good():
        if kind == "ipv4":
            b = v.encode()
            assert m._is_documentation_ipv4(b) or b in m.ALLOWED_IPV4, v
            ipaddress.IPv4Address(v)


def test_emails_and_domains_pass_the_scrub():
    m = load_scrub()
    for kind, v in known_good():
        if kind in ("email", "domain"):
            b = v.encode()
            host = b.split(b"@", 1)[-1]
            assert b in m.ALLOWED_EMAILS or any(host == s.lstrip(b".") or host.endswith(b"." + s.lstrip(b"."))
                                                for s in m.ALLOWED_EMAIL_DOMAIN_SUFFIXES), v


def test_aircraft_values_are_never_registration_shaped():
    n_reg = re.compile(r"^N[1-9][0-9]{0,4}[A-Z]{0,2}$")
    for kind, v in known_good():
        if kind in ("tail", "callsign"):
            assert not n_reg.match(v), v
        if kind == "hex":
            assert re.fullmatch(r"0000[0-9a-f]{2}", v), v


def test_doc_is_linked_from_the_pamphlet_template():
    tmpl = (REPO / "scripts" / "agent-segmentation" / "onboarding-template.md").read_text()
    assert "docs/SYNTHETIC_FIXTURES.md" in tmpl
