"""config/pihole-actions/applier.py (2026-12-30, operator): the root side of the scoped Pi-hole actions.

A stand-in `pihole` command edits a copy of gravity.db the way Pi-hole does, so every refusal and every change is
checked against the rows it leaves. Reserved example names (RFC 2606/6761) and synthetic addresses only."""
from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import time
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("pha", REPO / "config/pihole-actions/applier.py")
ap = importlib.util.module_from_spec(spec); spec.loader.exec_module(ap)

DOH = "https://lists.example/adblock/doh.txt"
PRO = "https://lists.example/adblock/pro.txt"
SANC = "file:///etc/pihole/ctdc-merged/sanctions-feed.txt"


@pytest.fixture
def box(tmp_path):
    g = tmp_path / "gravity.db"
    with sqlite3.connect(g) as db:
        db.executescript("""
        CREATE TABLE domainlist (id INTEGER PRIMARY KEY, type INTEGER, domain TEXT, enabled INTEGER DEFAULT 1,
                                 date_added INTEGER, comment TEXT, UNIQUE(domain, type));
        CREATE TABLE adlist (id INTEGER PRIMARY KEY, address TEXT);
        CREATE TABLE gravity (domain TEXT, adlist_id INTEGER);
        CREATE TABLE client (id INTEGER PRIMARY KEY, ip TEXT UNIQUE, date_added INTEGER, date_modified INTEGER,
                             comment TEXT);
        """)
        db.execute("INSERT INTO adlist VALUES (1, ?), (2, ?), (3, ?)", (DOH, PRO, SANC))
        db.execute("INSERT INTO gravity VALUES ('doh.example.net', 1), ('ads.example.com', 2), ('shop.example.su', 3)")
        db.execute("INSERT INTO domainlist (type, domain, comment) VALUES (1, 'operator-block.example.com', 'mine')")
        db.execute("INSERT INTO domainlist (type, domain, comment) VALUES (1, 'old.example.su', 'operator 2026-12-30')")
        db.execute("INSERT INTO domainlist (type, domain, comment) VALUES (0, 'kept.example.org', 'operator allow')")
        db.execute("INSERT INTO client (ip, comment) VALUES ('100.64.0.12', 'operator phone')")
    f = tmp_path / "ftl.db"
    with sqlite3.connect(f) as db:
        db.execute("CREATE TABLE queries (timestamp REAL, status INTEGER, domain TEXT, client TEXT)")
        now = time.time()
        db.executemany("INSERT INTO queries VALUES (?, ?, ?, ?)", [
            (now - 3600, 2, "busy.example.com", "100.64.0.11"),
            (now - 86400 * 3, 3, "cdn.busy2.example.com", "100.64.0.11"),
            (now - 86400 * 40, 2, "stale.example.com", "100.64.0.11")])
    (tmp_path / "sanctions").mkdir()
    allow = tmp_path / "sanctions" / "exclude.local"
    allow.write_text("# never list these\n")
    c = {**ap.ENV, "GRAVITY_DB": str(g), "FTL_DB": str(f), "SANCTIONS_EXCLUDE": str(allow), "STATE": str(tmp_path / "st"),
         "PROTECTED": str(tmp_path / "protected.conf"), "PIHOLE": "pihole"}
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        out = ""
        if cmd[0] == "pihole":
            a = cmd[1:]
            flag = a[0]
            comment = a[a.index("--comment") + 1] if "--comment" in a else ""
            names = [x for x in a[1:] if x not in ("-q", "-d", "--comment", comment)]
            typ = {"allow": 0, "deny": 1, "--allow-wild": 2, "--wild": 3}.get(flag)
            with sqlite3.connect(g) as db:
                for n in names:
                    dom = ap.wild_rx(n) if typ in (2, 3) else n
                    if "-d" in a:
                        db.execute("DELETE FROM domainlist WHERE domain = ? AND type = ?", (dom, typ))
                    elif typ is not None:
                        db.execute("INSERT OR IGNORE INTO domainlist (type, domain, comment) VALUES (?, ?, ?)",
                                   (typ, dom, comment))
        elif cmd[0].endswith("dig"):
            out = "0.0.0.0\n" if cmd[-2].endswith(".example.su") else "192.0.2.10\n"
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    return {"c": c, "run": runner, "calls": calls, "g": g, "allow": allow}


def req(action, domain="", kind="exact", **kw):
    return {"id": "phr_00112233445566aa", "actor": "ctdc-agent-x", "action": action, "domain": domain, "kind": kind,
            **kw}


def rows(g, **where):
    with sqlite3.connect(g) as db:
        return {(t, d, cm) for t, d, cm in db.execute("SELECT type, domain, comment FROM domainlist")}


def go(box, r, led=None):
    return ap.handle(box["c"], r, {} if led is None else led, box["run"])


def test_allow_adds_one_tagged_rule_and_leaves_the_rest(box):
    before = rows(box["g"])
    st, res, det = go(box, req("allow.add", "new.example.org"))
    after = rows(box["g"])
    assert st == "applied" and det["changed"]
    added = after - before
    assert len(added) == 1 and next(iter(added))[:2] == (0, "new.example.org")
    assert next(iter(added))[2].startswith("agent ctdc-agent-x phr_00112233445566aa ")
    assert before <= after                                                   # nothing else touched
    assert go(box, req("allow.add", "new.example.org"))[2] == {"changed": False}   # a rerun changes nothing


def test_allow_refuses_doh_operator_and_sanctions_names(box):
    assert go(box, req("allow.add", "doh.example.net"))[0] == "refused"
    st, res, _ = go(box, req("allow.add", "example.net", "wild"))
    assert st == "refused" and "doh.txt" in res                              # a wildcard over a DoH name
    assert "operator deny" in go(box, req("allow.add", "operator-block.example.com"))[1]
    assert "sanctions-exclude" in go(box, req("allow.add", "shop.example.su"))[1]
    assert not [c for c in box["calls"] if c[0] == "pihole"]


def test_deny_refuses_names_in_use_and_protected_names(box):
    st, res, det = go(box, req("deny.add", "busy.example.com"))
    assert st == "refused" and "in use" in res and det["in_use"]["answered"] == 1
    assert "in use" in go(box, req("deny.add", "busy2.example.com", "wild"))[1]     # a subdomain is in use
    assert go(box, req("deny.add", "stale.example.com"))[0] == "applied"           # 40 days ago: not in use
    assert "protected" in go(box, req("deny.add", "login.tailscale.com"))[1]
    Path(box["c"]["PROTECTED"]).write_text("example.org\n")
    assert "protected" in go(box, req("deny.add", "x.example.org"))[1]


def test_wildcards_never_on_a_suffix(box):
    for d in ("co.uk", "github.io", "amazonaws.com"):
        assert go(box, req("deny.add", d, "wild"))[0] == "refused"
        assert go(box, req("allow.add", d, "wild"))[0] == "refused"
    assert go(box, req("deny.add", "com", "wild"))[0] == "refused"


def test_remove_only_agent_rules(box):
    go(box, req("deny.add", "stale.example.com"))
    assert "not an agent rule" in go(box, req("rule.remove", "operator-block.example.com"))[1]
    assert "not an agent rule" in go(box, req("rule.remove", "kept.example.org"))[1]
    st, _, det = go(box, req("rule.remove", "stale.example.com"))
    assert st == "applied" and det["removed"] == 1
    assert (1, "operator-block.example.com", "mine") in rows(box["g"])
    assert go(box, req("rule.remove", "stale.example.com"))[0] == "refused"        # gone: nothing to remove


def test_client_label_never_over_the_operator(box):
    assert "operator set" in go(box, req("client.label", client="100.64.0.12", label="x"))[1]
    st, _, _ = go(box, req("client.label", client="100.64.0.11", label="tablet"))
    assert st == "applied"
    with sqlite3.connect(box["g"]) as db:
        assert db.execute("SELECT comment FROM client WHERE ip = '100.64.0.11'").fetchone()[0] == "tablet (agent)"
        assert db.execute("SELECT comment FROM client WHERE ip = '100.64.0.12'").fetchone()[0] == "operator phone"
    assert go(box, req("client.label", client="198.51.100.7", label="x"))[0] == "refused"
    assert ["pihole", "reloadlists"] in box["calls"]


def test_sanctions_exclusion_writes_one_line_and_starts_a_build(box):
    before = rows(box["g"])
    st, _, det = go(box, req("sanctions.exclude.add", "shop.example.su"))
    assert st == "applied" and det["exclude_line"] and det["build_started"]
    lines = box["allow"].read_text().splitlines()
    assert lines[0] == "# never list these" and lines[1].startswith("shop.example.su  # agent ctdc-agent-x")
    assert rows(box["g"]) == before                                           # never an allow, never a Pi-hole row
    assert ["/usr/bin/systemctl", "start", "--no-block", "ctdc-sanctions-build.service"] in box["calls"]
    again = go(box, req("sanctions.exclude.add", "shop.example.su"))
    assert again[0] == "applied" and not again[2]["exclude_line"] and len(box["allow"].read_text().splitlines()) == 2
    assert go(box, req("sanctions.exclude.add", "co.uk"))[0] == "refused"


def test_sanctions_exclusion_fails_cleanly_when_the_feed_is_not_installed(box, tmp_path):
    c = {**box["c"], "SANCTIONS_EXCLUDE": str(tmp_path / "missing" / "exclude.local")}
    st, res, _ = ap.handle(c, req("sanctions.exclude.add", "shop.example.su"), {}, box["run"])
    assert st == "failed" and "not installed" in res


def test_check_reports_without_changing(box):
    before = rows(box["g"])
    st, res, det = go(box, req("check", "old.example.su"))
    assert st == "applied" and det["answer_now"] == "blocked" and "exact deny (operator)" in det["rules"]
    assert rows(box["g"]) == before


def test_the_daily_cap_and_the_run_loop(box, monkeypatch):
    box["c"]["DAILY_CAP"] = "1"
    led = {}
    assert go(box, req("deny.add", "stale.example.com"), led)[0] == "applied"
    assert "over the cap" in go(box, req("deny.add", "other.example.com"), led)[1]
    posted = []
    pend = [req("allow.add", "a.example.org"), req("bogus")]
    pend[1]["id"] = "phr_00112233445566bb"

    def fake_api(c, method, path, body=None):
        if method == "GET":
            return 200, {"requests": pend}
        posted.append((path, body["state"]))
        return 200, {}
    box["c"]["DAILY_CAP"] = "50"
    out = ap.run(box["c"], box["run"], fake_api)
    assert out["applied"] == 1 and out["refused"] == 1 and out["unrecorded"] == 0
    assert posted == [("/api/v1/pihole/requests/phr_00112233445566aa/result", "applied"),
                      ("/api/v1/pihole/requests/phr_00112233445566bb/result", "refused")]
    assert json.loads((Path(box["c"]["STATE"]) / "last.json").read_text())["applied"] == 1


def test_the_token_never_leaves_the_request(box, tmp_path, monkeypatch):
    t = tmp_path / "token"
    t.write_text("ctdc_test_" + "a" * 20 + "\n")
    box["c"]["TOKEN_FILE"] = str(t)
    seen = {}

    class R:
        status = 200
        def read(self): return b'{"requests": []}'
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_open(rq, timeout):
        seen["auth"] = rq.get_header("Authorization")
        seen["url"] = rq.full_url
        return R()
    monkeypatch.setattr(ap.urllib.request, "urlopen", fake_open)
    code, body = ap.api(box["c"], "GET", "/api/v1/pihole/pending")
    assert code == 200 and seen["auth"].startswith("Bearer ctdc_test_") and "ctdc_test" not in seen["url"]
    assert re.fullmatch(r"http://127\.0\.0\.1:8000/api/v1/pihole/pending", seen["url"])
