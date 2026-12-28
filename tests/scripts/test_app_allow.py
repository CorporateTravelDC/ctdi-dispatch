"""config/pihole/profiles/app-allow (2026-11-30): the WhatsApp rules file validates, and its rules can only open
WhatsApp names. Synthetic names (RFC 2606 .test) for everything that is not one of the tracked rules."""
from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
D = REPO / "config/pihole/profiles/app-allow"
M = REPO / "config/pihole/profiles/merged-blocklists"


def rules(app: str, d: Path = D):
    r = subprocess.run(["bash", str(d / "apply.sh"), "rules", app], capture_output=True, text=True, timeout=30)
    return r.returncode, [l.split(" ", 1) for l in r.stdout.splitlines()], r.stderr


def allowed(name: str, rs) -> bool:
    for kind, val in rs:
        if kind == "exact" and name == val:
            return True
        if kind == "wild" and (name == val or name.endswith("." + val)):
            return True
        if kind == "regex" and re.search(val, name):
            return True
    return False


def test_whatsapp_rules_validate_and_have_checks():
    rc, rs, err = rules("whatsapp")
    assert rc == 0, err
    kinds = {k for k, _ in rs}
    assert {"wild", "regex", "exact", "allowed", "blocked"} <= kinds
    assert all("whatsapp" in v for k, v in rs if k == "regex")


def test_whatsapp_rules_open_whatsapp_and_nothing_else_on_facebook_domains():
    _, rs, _ = rules("whatsapp")
    rs = [r for r in rs if r[0] in ("wild", "regex", "exact")]
    for name in ("web.whatsapp.com", "media-x1-1.cdn.whatsapp.net", "wa.me", "whatsapp-cdn-shv-01-x1.fbcdn.net",
                 "fna-whatsapp-shv-01-x1.fbcdn.net", "whatsapp-chatd-edge-shv-01-x1.facebook.com", "whatsapp.fbsbx.com"):
        assert allowed(name, rs), name
    for name in ("facebook.com", "www.facebook.com", "graph.facebook.com", "scontent-x1-1.fbcdn.net", "fbcdn.net",
                 "fbsbx.com", "x.fbsbx.com", "whatsapp-chatd-msgr-edge-shv-01-x1.facebook.com", "notwhatsapp.com",
                 "whatsapp.com.evil.test", "whatsapp-cdn-shv-01-x1.fbcdn.net.evil.test"):
        assert not allowed(name, rs), name


def test_social_research_opens_the_named_sites_and_not_their_ad_hosts():
    rc, rs, err = rules("social-research")
    assert rc == 0, err
    opens = [r for r in rs if r[0] in ("wild", "regex", "exact")]
    for name in ("x.com", "www.twitter.com", "www.instagram.com", "static.cdninstagram.com", "www.reddit.com",
                 "www.uberpeople.net", "www.ridesharingforum.com", "feed.podbean.com"):
        assert allowed(name, opens), name
    blocked = [v for k, v in rs if k == "blocked"]
    assert {"ads-api.x.com", "analytics.twitter.com", "ads-twitter.com", "facebook.com"} <= set(blocked)
    for name in blocked + ["ads.reddit.com", "events.reddit.com", "x.com.evil.test", "notuberpeople.net"]:
        assert not allowed(name, opens), name
    for name in (v for k, v in rs if k == "allowed"):
        assert allowed(name, opens), name


def test_bad_rules_are_refused(tmp_path):
    (tmp_path / "apply.sh").write_text((D / "apply.sh").read_text())
    for body in ("regex ^.*\\.facebook\\.com$\n", "wild facebook.com;x\n", "regex ^demo.*\n", "nope demo.test\n",
                 "wild demo.test extra\n"):
        (tmp_path / "demo.allow").write_text(body)
        rc, _, err = rules("demo", tmp_path)
        assert rc != 0 and "app-allow:" in err, body
    (tmp_path / "demo.allow").write_text("wild demo.test\nregex ^demo-[a-z0-9-]+\\.example\\.test$\nallowed a.demo.test\n")
    assert rules("demo", tmp_path)[0] == 0
    assert rules("../x", tmp_path)[0] != 0


def test_merge_leaves_whatsapp_out():
    spec = importlib.util.spec_from_file_location("blocklist_merge", M / "blocklist_merge.py")
    bm = importlib.util.module_from_spec(spec); spec.loader.exec_module(bm)
    assert "whatsapp" not in bm.parse_conf((M / "merge.conf.example").read_text())["BLP_LISTS"]
    assert "whatsapp" not in bm.parse_conf("")["BLP_LISTS"]
    assert "facebook" in bm.parse_conf("")["BLP_LISTS"]


def test_whatsapp_telemetry_is_not_allowed_2026_12_28():
    """2026-12-28 (operator: block social telemetry automatically): no wild allow on whatsapp.com or whatsapp.net,
    so the crash, diagnostics and stats hosts can be blocked. Chat, web, media and registration hosts stay open."""
    _, rs, _ = rules("whatsapp")
    assert ["wild", "whatsapp.com"] not in rs and ["wild", "whatsapp.net"] not in rs
    opens = [r for r in rs if r[0] in ("wild", "regex", "exact")]
    for name in ("whatsapp.com", "www.whatsapp.com", "web.whatsapp.com", "w4.web.whatsapp.com", "e12.whatsapp.net",
                 "g.whatsapp.net", "mmg.whatsapp.net", "mmi7.whatsapp.net", "mme.whatsapp.net", "v.whatsapp.net",
                 "static.whatsapp.net", "pps.whatsapp.net", "graph.whatsapp.com", "faq.whatsapp.com",
                 "media-x1-1.cdn.whatsapp.net", "media.fx1-1.fna.whatsapp.net", "media.whatsapp.com"):
        assert allowed(name, opens), name
    for name in ("crashlogs.whatsapp.net", "dit.whatsapp.net", "privatestats.whatsapp.net", "ftl.whatsapp.com",
                 "x.crashlogs.whatsapp.net", "gx.whatsapp.net", "whatsapp.net.evil.test"):
        assert not allowed(name, opens), name
    blocked = {v for k, v in rs if k == "blocked"}
    assert {"crashlogs.whatsapp.net", "dit.whatsapp.net", "privatestats.whatsapp.net"} <= blocked
