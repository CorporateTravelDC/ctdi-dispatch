"""2027-01-02 (operator): the DNS anomaly watch no longer pushes a "new domain" alert for a name under a tracking firm
that config/trackers/tracker-firms.json blocks on purpose. It counts it per firm, and it still alerts when Pi-hole
answered the name. Names are example.* or .test; the client is a listed tailnet test peer."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CLIENT = "100.64.0.5"


def load():
    spec = importlib.util.spec_from_file_location("daw", REPO / "scripts/dns-anomaly-watch.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def run_pass(m, monkeypatch, tmp_path, new_names, answered=()):
    lst = tmp_path / "trackers.json"
    lst.write_text(json.dumps({"firms": [{"name": "exrisk", "owner": "Example Risk Holdings", "kind": "fingerprint",
                                          "block": True, "suffixes": ["metrix.test"]}]}))
    marker = sorted(m.KNOWN_MARKER_DOMAINS)[0]
    now = 1798800600
    state = {"seen_domains": ["old.example.com", marker], "last_marker_ts": {}, "last_run_ts": now - 60,
             "anomaly_discovery_log": [], "blocked_hit_counts": {}, "blocked_hit_last_ts": {},
             "blocked_hit_first_seen_ts": {}}
    sent = []

    def query(sql, db=None):
        if "status IN (2, 3" in sql and "domain IN" in sql:
            return [f"{d}|{1 if d in answered else 0}" for d in new_names if d.endswith("metrix.test")]
        if "SELECT timestamp, domain" in sql and "status" not in sql:
            return [f"{now - 50}|{marker}"] + [f"{now - 40 + i}|{d}" for i, d in enumerate(new_names)]
        return []

    monkeypatch.setattr(m, "_cfg", lambda: {"UBER_WATCH_CLIENT_IP": CLIENT, "DNS_WATCH_TRACKERS": str(lst)})
    monkeypatch.setattr(m, "load_state", lambda: state)
    monkeypatch.setattr(m, "save_state", lambda s: None)
    monkeypatch.setattr(m, "query_pihole", query)
    monkeypatch.setattr(m, "check_denylist_gaps", lambda: [])
    monkeypatch.setattr(m, "ntfy_alert", lambda cfg, msg, title, priority=4, email=False: sent.append((title, msg, priority)))
    monkeypatch.setattr(m.time, "time", lambda: float(now))
    m.watch_main()
    return state, sent


def test_blocked_tracker_names_are_counted_not_pushed(monkeypatch, tmp_path):
    m = load()
    state, sent = run_pass(m, monkeypatch, tmp_path, ["a1.g.aa.metrix.test", "h64.metrix.test"])
    assert not [s for s in sent if "new domain" in s[0]]
    assert state["tracker_quiet"]["exrisk"]["names"] == 2 and state["tracker_quiet"]["exrisk"]["answered"] == 0
    assert all(e["kind"] != "novel-in-burst" for e in state["anomaly_discovery_log"])


def test_other_new_names_still_push_without_the_tracker_names(monkeypatch, tmp_path):
    m = load()
    state, sent = run_pass(m, monkeypatch, tmp_path, ["h64.metrix.test", "new.example.net"])
    (title, msg, prio), = [s for s in sent if "new domain" in s[0]]
    assert "new.example.net" in msg and "metrix.test" not in msg and prio == 4


def test_an_answered_tracker_name_alerts_once_a_day(monkeypatch, tmp_path):
    m = load()
    state, sent = run_pass(m, monkeypatch, tmp_path, ["h64.metrix.test"], answered=("h64.metrix.test",))
    (title, msg, prio), = sent
    assert title == "DNS watch -- tracker name not blocked" and "Example Risk Holdings" in msg and prio == 4
    assert state["tracker_quiet"]["exrisk"]["answered"] == 1
    sent2 = []
    monkeypatch.setattr(m, "ntfy_alert", lambda cfg, msg, title, priority=4, email=False: sent2.append(title))
    m.tracker_pass({}, state, 1798800600 + 3600, CLIENT, 0,
                   {"h64.metrix.test": {"firm": "exrisk", "owner": "Example Risk Holdings"}})
    assert sent2 == []                      # not pushed again within the day


def test_a_missing_list_alerts_as_before(monkeypatch, tmp_path):
    m = load()
    state, sent = run_pass(m, monkeypatch, tmp_path, ["h64.metrix.test"])
    assert not [s for s in sent if "new domain" in s[0]]
    m2 = load()
    (tmp_path / "trackers.json").unlink()
    monkeypatch.setattr(m2, "_cfg", lambda: {"DNS_WATCH_TRACKERS": str(tmp_path / "absent.json")})
    others, quiet = m2.split_trackers({"DNS_WATCH_TRACKERS": str(tmp_path / "absent.json")}, ["h64.metrix.test"])
    assert others == ["h64.metrix.test"] and quiet == {}


def test_shipped_list_quiets_the_threatmetrix_shape():
    m = load()
    others, quiet = m.split_trackers({}, ["x" * 59 + ".g.aa.online-metrix.net", "api.example.com"])
    assert others == ["api.example.com"] and list(quiet.values())[0]["firm"] == "threatmetrix"
