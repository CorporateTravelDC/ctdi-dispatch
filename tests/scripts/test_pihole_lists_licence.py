"""tests/scripts/test_pihole_lists_licence.py -- selective GPL (operator 2026-12-12): config/pihole/lists/doh-ip4.txt,
derived from HaGeZi's GPL-3.0 ips/doh.txt, ships with its GPL notice, the unchanged licence text and the credit, inside
this BSL-licensed repository."""
from __future__ import annotations

import hashlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
L = REPO / "config/pihole/lists"
GPL3_SHA256 = "8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903"   # the FSF's gpl-3.0.txt


def test_full_gpl_text_is_shipped_unchanged():
    assert hashlib.sha256((L / "LICENSE-GPL-3.0.txt").read_bytes()).hexdigest() == GPL3_SHA256


def test_notice_and_credit():
    n = (L / "NOTICE-doh-ip4.md").read_text()
    for must in ("doh-ip4.txt", "https://github.com/hagezi/dns-blocklists", "ips/doh.txt", "GPL-3.0",
                 "LICENSE-GPL-3.0.txt", "Modification notice", "Business Source License"):
        assert must in n, must
    assert "NOTICE-doh-ip4.md" in (L / "README.md").read_text()
    assert "hagezi/dns-blocklists" in (REPO / "CONTRIBUTORS.md").read_text()


def test_lists_folder_never_reaches_the_public_ctdi_mirror():
    # 2026-12-12: the public push refused the folder's resolver addresses; its public home is the DNS repo.
    import importlib.util
    spec = importlib.util.spec_from_file_location("scrub", REPO / "scripts/scrub-public-tree.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert "config/pihole/lists" in m.DROP_DIRS
