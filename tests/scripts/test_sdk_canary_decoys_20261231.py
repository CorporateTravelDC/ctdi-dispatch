"""SDK canary sections 5 and 6 (operator 2026-12-31): decoy domains ("whack-a-moles") and app-shape alerts.
Addresses come from the documentation ranges; the family file under test is written in a temp folder."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def load_mod():
    spec = importlib.util.spec_from_file_location("sdk_canary_decoys", REPO / "scripts/sdk_canary.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def family_file(tmp_path, ranges=("203.0.113.0/24",)):
    p = tmp_path / "families.json"
    p.write_text(json.dumps({"schema": 1, "families": [{
        "name": "app", "suffixes": ["example.com"], "canaries": ["m.example.com"], "cname_targets": [],
        "intended_blocks": [], "address_ranges": list(ranges), "known_decoys": ["cn-a.example.net"]}]}))
    return p


def make(m, tmp_path, monkeypatch, answered, dns, report=None, enabled=True):
    # Documentation ranges are not global; the test lets them count as public so the real checks still run.
    monkeypatch.setattr(m, "_addr", lambda v: __import__("ipaddress").ip_address(v))
    real_nets = m._nets
    monkeypatch.setattr(m, "_nets", lambda vals: [__import__("ipaddress").ip_network(v) for v in vals])
    cfg = {"SDK_CANARY_FAMILIES": str(family_file(tmp_path)), "SDK_CANARY_DECOYS_ENABLED": "1" if enabled else "0",
           "SDK_CANARY_SHAPE_EXPORT": str(tmp_path / "learned.json"),
           "SDK_CANARY_SHAPE_REPORT": str(tmp_path / "latest.json")}
    if report is not None:
        (tmp_path / "latest.json").write_text(json.dumps(report))
    monkeypatch.setattr(m, "pihole_answer", lambda name: "ok")
    monkeypatch.setattr(m, "upstream_chain", lambda name, port: [])
    sent = []

    def query(sql):
        if "status IN (2, 3, 12, 13, 14, 17)" in sql and "LIKE" not in sql:
            return answered
        return []

    def lookup(name, port):
        return dns.get(name, ([], []))
    return cfg, query, lookup, sent, real_nets


def test_a_lookalike_name_in_the_family_ranges_is_a_decoy_alerted_once_at_p5_with_email(tmp_path, monkeypatch):
    m = load_mod()
    dns = {"cn-b.example.org": ([], ["203.0.113.5"]), "news.example.org": ([], ["198.51.100.7"]),
           "m.example.com": ([], ["203.0.113.5"])}
    cfg, query, lookup, sent, _ = make(m, tmp_path, monkeypatch, ["cn-b.example.org", "news.example.org"], dns)
    state = {}
    out = m.run(cfg, state, 1000.0, query, lambda *a: sent.append(a), lookup=lookup)
    assert "decoy=1" in out
    decoy = [s for s in sent if "decoy" in s[1]]
    assert len(decoy) == 1 and decoy[0][2] == 5 and decoy[0][3] is True
    assert "cn-b.example.org" in decoy[0][0] and "sudo pihole deny cn-b.example.org" in decoy[0][0]
    assert "news.example.org" not in state["decoys"]["app"]
    sent.clear()
    m.run(cfg, state, 2000.0, query, lambda *a: sent.append(a), lookup=lookup)   # rechecked only after a day
    assert not [s for s in sent if "decoy" in s[1]]


def test_known_decoys_are_silent_and_a_cname_into_the_family_is_not_a_decoy(tmp_path, monkeypatch):
    m = load_mod()
    dns = {"cn-a.example.net": ([], ["203.0.113.5"]),
           "partner.example.org": (["edge.example.com"], ["203.0.113.5"])}
    cfg, query, lookup, sent, _ = make(m, tmp_path, monkeypatch, ["cn-a.example.net", "partner.example.org"], dns)
    state = {}
    m.run(cfg, state, 1000.0, query, lambda *a: sent.append(a), lookup=lookup)
    assert not [s for s in sent if "decoy" in s[1]]
    assert state["decoys"]["app"]["cn-a.example.net"]["kind"] == "known"
    assert "partner.example.org" not in state["decoys"]["app"]


def test_the_export_lists_ranges_decoys_and_addresses_outside_the_ranges(tmp_path, monkeypatch):
    m = load_mod()
    dns = {"m.example.com": ([], ["192.0.2.10"]), "cn-c.example.org": ([], ["192.0.2.10"])}
    cfg, query, lookup, sent, _ = make(m, tmp_path, monkeypatch, ["cn-c.example.org"], dns)
    m.run(cfg, {}, 1000.0, query, lambda *a: sent.append(a), lookup=lookup)
    doc = json.loads((tmp_path / "learned.json").read_text())
    fam = doc["families"]["app"]
    assert doc["schema"] == 1 and fam["ranges"] == ["203.0.113.0/24"]
    assert fam["addrs"] == ["192.0.2.10"]                  # learned from the family's own name, outside its range
    assert "cn-c.example.org" in fam["decoys"] and "cn-a.example.net" in fam["decoys"]


def test_disabled_by_default_changes_nothing(tmp_path, monkeypatch):
    m = load_mod()
    cfg, query, lookup, sent, _ = make(m, tmp_path, monkeypatch, ["cn-b.example.org"],
                                       {"cn-b.example.org": ([], ["203.0.113.5"])}, enabled=False)
    out = m.run(cfg, {}, 1000.0, query, lambda *a: sent.append(a), lookup=lookup)
    assert "decoy" not in out and not (tmp_path / "learned.json").exists()


def _report(now, runs):
    return {"schema": 1, "generated": now, "family": "app", "ranges": [], "runs": runs}


def test_shape_video_like_upload_and_telemetry_spike_alert_at_p5_after_a_baseline(tmp_path, monkeypatch):
    m = load_mod()
    base = [{"ts": 1000 + 180 * i, "secs": 180, "up_bytes": 100_000, "utc": "t"} for i in range(20)]
    cfg, query, lookup, sent, _ = make(m, tmp_path, monkeypatch, [], {}, report=_report(5000, base))
    state = {}
    m.run(cfg, state, 5000.0, query, lambda *a: sent.append(a), lookup=lookup)    # baseline: no shape alert
    assert not [s for s in sent if "App shape" in s[1]]
    spike = {"ts": 5000, "secs": 180, "up_bytes": 30_000_000, "capped_bytes": 3_000_000, "utc": "t",
             "top_up": [["203.0.113.5", 30_000_000]]}
    (tmp_path / "latest.json").write_text(json.dumps(_report(5100, base + [spike])))
    state["decoys"]["app"]["cn-a.example.net"]["addrs"] = ["203.0.113.5"]
    m.run(cfg, state, 5100.0, query, lambda *a: sent.append(a), lookup=lookup)
    titles = [s[1] for s in sent if s[1].startswith("App shape")]
    assert any("video-like" in t for t in titles) and any("telemetry spike" in t for t in titles)
    assert all(s[2] == 5 and s[3] is True for s in sent if s[1].startswith("App shape"))
    assert any("cn-a.example.net" in s[0] for s in sent if "video-like" in s[1])


def test_a_stale_shape_report_is_ignored(tmp_path, monkeypatch):
    m = load_mod()
    cfg, query, lookup, sent, _ = make(m, tmp_path, monkeypatch, [], {},
                                       report=_report(100, [{"ts": 90, "up_bytes": 10**9}]))
    out = m.run(cfg, {}, 5000.0, query, lambda *a: sent.append(a), lookup=lookup)
    assert "stale" in out and not [s for s in sent if "App shape" in s[1]]


def test_the_shipped_uber_family_carries_its_known_decoys_and_no_real_address():
    data = json.loads((REPO / "config/sdk-canary/families.json").read_text())
    uber = [f for f in data["families"] if f["name"] == "uber"][0]
    assert set(uber["known_decoys"]) == {"cn-dc1.oojoovae.org", "cn-cloudflare.pidetupop.com"}
    assert "address_ranges" not in uber                     # the real ranges live in the private app-shape conf


def test_ranges_from_the_app_shape_report_feed_the_matching_family(tmp_path, monkeypatch):
    m = load_mod()
    dns = {"cn-d.example.org": ([], ["198.51.100.7"])}
    report = {"schema": 1, "generated": 1000, "family": "app", "ranges": ["198.51.100.0/24"], "runs": []}
    cfg, query, lookup, sent, _ = make(m, tmp_path, monkeypatch, ["cn-d.example.org"], dns, report=report)
    out = m.run(cfg, {}, 1000.0, query, lambda *a: sent.append(a), lookup=lookup)
    assert "decoy=1" in out and "cn-d.example.org" in [s for s in sent if "decoy" in s[1]][0][0]
