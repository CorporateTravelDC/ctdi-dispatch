"""2027-01-02 (operator): a CNAME block whose chain reaches a tracking firm on config/trackers/tracker-firms.json is a
deliberate block. The canary names the firm and offers no carve-out. Names are example.* or .test."""
from __future__ import annotations

import importlib.util
import json
import types
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def load_mod():
    spec = importlib.util.spec_from_file_location("sdk_canary", REPO / "scripts/sdk_canary.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def setup(tmp_path, monkeypatch, rows, dig):
    m = load_mod()
    (tmp_path / "families.json").write_text(json.dumps({"families": []}))
    (tmp_path / "trackers.json").write_text(json.dumps({"firms": [
        {"name": "exrisk", "owner": "Example Risk Holdings", "kind": "device fingerprint", "block": True,
         "suffixes": ["metrix.test"]},
        {"name": "exwatch", "owner": "Example Watch", "kind": "bot check", "block": False,
         "suffixes": ["watch.test"]}]}))

    def fake_run(args, **k):
        out = dig.get(args[-2], "") if any(a.startswith("-p") for a in args) else ""
        return types.SimpleNamespace(stdout=out, returncode=0, stderr="")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    sent = []
    cfg = {"SDK_CANARY_FAMILIES": str(tmp_path / "families.json"), "SDK_CANARY_TRACKERS": str(tmp_path / "trackers.json")}
    return m, cfg, (lambda sql: [] if "status IN (2, 3" in sql else list(rows)), \
        (lambda msg, title, prio, email: sent.append((title, msg, prio, email))), sent


def test_cloaked_tracker_is_named_without_carve_out(tmp_path, monkeypatch):
    m, cfg, q, send, sent = setup(tmp_path, monkeypatch, ["fp.shop.example|10|3|2"],
                                  {"fp.shop.example": "h.aa.metrix.test.\n192.0.2.10\n"})
    summary = m.run(cfg, {}, 1000.0, q, send)
    (title, msg, prio, email), = [s for s in sent if s[0].startswith("Tracker cloaked")]
    assert title == "Tracker cloaked behind fp.shop.example"
    assert "exrisk (Example Risk Holdings, device fingerprint)" in msg and "fp.shop.example -> h.aa.metrix.test" in msg
    assert "pihole allow" not in msg and prio == 3 and email is False
    assert not [s for s in sent if "blocked by CNAME" in s[0]]
    assert "cloaked=1" in summary and "cname=0" in summary


def test_watch_only_firm_and_other_chains_keep_the_carve_out(tmp_path, monkeypatch):
    m, cfg, q, send, sent = setup(tmp_path, monkeypatch, ["a.shop.example|10|1|1", "b.shop.example|10|1|1"],
                                  {"a.shop.example": "x.watch.test.\n", "b.shop.example": "edge.cdn.example.\n"})
    m.run(cfg, {}, 1000.0, q, send)
    titles = sorted(s[0] for s in sent)
    assert titles == ["SDK canary: a.shop.example blocked by CNAME", "SDK canary: b.shop.example blocked by CNAME"]
    assert all("pihole allow" in s[1] for s in sent)


def test_missing_list_keeps_the_old_behaviour(tmp_path, monkeypatch):
    m, cfg, q, send, sent = setup(tmp_path, monkeypatch, ["fp.shop.example|10|1|1"],
                                  {"fp.shop.example": "h.metrix.test.\n"})
    cfg["SDK_CANARY_TRACKERS"] = str(tmp_path / "absent.json")
    m.run(cfg, {}, 1000.0, q, send)
    assert [s[0] for s in sent] == ["SDK canary: fp.shop.example blocked by CNAME"]


def test_shipped_list_covers_the_hexagon_alias():
    m = load_mod()
    tr = m.load_trackers(m.DEFAULT_TRACKERS)
    assert m.tracker_in(["s-cdn.anthropic.com", "b-0.hexagon-cdn.com"], tr)["firm"] == "sift"
    assert m.tracker_in(["x.g.aa.online-metrix.net"], tr)["firm"] == "threatmetrix"
    assert m.tracker_in(["claude.ai", "api.anthropic.com"], tr) is None
