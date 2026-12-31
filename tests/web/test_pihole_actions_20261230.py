"""2026-12-30 (operator): scoped Pi-hole actions for agents, like the watchlist adds, with deny.add.

Routes record a request (202 + id) under their own token scope; the root applier applies or refuses it after its
own live checks. Every domain here is a reserved example name (RFC 2606/6761) and every address is synthetic."""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

import web.main as web_main  # noqa: E402
from auth.auth import _hash_token, generate_token  # noqa: E402
from common import db  # noqa: E402
from common import pihole_requests as phr  # noqa: E402

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def client(monkeypatch):
    db.init_db_all()
    with db.conn() as c:
        for col in ("department", "allowed_actions"):   # the SQLite twin predates pg_schema's two columns
            try:
                c.execute(f"ALTER TABLE auth_tokens ADD COLUMN {col} TEXT")
            except Exception:  # noqa: BLE001
                pass
        c.execute("DELETE FROM auth_tokens")
        phr._ddl(c)
        c.execute("DELETE FROM pihole_requests")
        from common import slice_overcap
        slice_overcap._ddl(c)
        c.execute("DELETE FROM slice_batches")
    pushes = []
    import common.platform_sentinels as ps
    monkeypatch.setattr(ps, "push", lambda kind, msg, **kw: pushes.append((kind, msg, kw)) or True)
    tc = TestClient(web_main.app)
    tc.pushes = pushes
    return tc


def tok(user: str, actions: str, tier: str = "admin") -> dict:
    t = generate_token(user, tier, f"{user}-api-scoped", expires_at=time.time() + 3600)
    with db.conn() as c:
        c.execute("UPDATE auth_tokens SET allowed_actions = ? WHERE token_hash = ?", (actions, _hash_token(t)))
    return {"Authorization": f"Bearer {t}"}


ALL = ("pihole.read,pihole.allow.add,pihole.deny.add,pihole.rule.remove,pihole.client.label,"
       "pihole.sanctions.exclude.add")


def test_each_route_needs_its_own_scope(client):
    h = tok("ctdc-agent-x", "watchlist.flight.add,pihole.read")
    assert client.post("/api/v1/pihole/check", json={"domain": "example.com"}, headers=h).status_code == 202
    for path in ("allow", "deny", "remove", "sanctions-exclude"):
        r = client.post(f"/api/v1/pihole/{path}", json={"domain": "example.com"}, headers=h)
        assert r.status_code == 403, path
    r = client.post("/api/v1/pihole/client-label", json={"client": "100.64.0.11", "label": "phone"}, headers=h)
    assert r.status_code == 403
    assert client.get("/api/v1/pihole/pending", headers=h).status_code == 403      # applier scope only
    assert client.post("/api/v1/pihole/allow", json={"domain": "example.com"}).status_code in (401, 403)


def test_a_request_is_recorded_pending_with_the_actor(client):
    h = tok("ctdc-agent-x", ALL)
    r = client.post("/api/v1/pihole/deny", json={"domain": "Ads.Example.COM.", "kind": "exact", "reason": "tracker"},
                    headers=h)
    assert r.status_code == 202 and r.json()["state"] == "pending"
    row = client.get(r.json()["read"], headers=h).json()
    assert row["actor"] == "ctdc-agent-x" and row["domain"] == "ads.example.com" and row["action"] == "deny.add"


@pytest.mark.parametrize("body,want", [
    ({"domain": "com", "kind": "wild"}, "plain host name"),
    ({"domain": "co.uk", "kind": "wild"}, "public suffix"),
    ({"domain": "github.io", "kind": "wild"}, "public suffix"),
    ({"domain": "example.com", "kind": "regex"}, "never add a regex"),
    ({"domain": "printer.lan"}, "local or tailnet"),
    ({"domain": "box.tail0000.ts.net"}, "local or tailnet"),
    ({"domain": "bad_name!.example"}, "plain host name"),
    ({"domain": "example.com", "reason": "rm -rf (now)"}, "reason"),
])
def test_shape_refusals(client, body, want):
    h = tok("ctdc-agent-x", ALL)
    r = client.post("/api/v1/pihole/allow", json=body, headers=h)
    assert r.status_code == 400 and want in r.json()["detail"]


def test_client_label_only_for_tailnet_and_home_addresses(client):
    h = tok("ctdc-agent-x", ALL)
    ok = client.post("/api/v1/pihole/client-label", json={"client": "100.64.0.11", "label": "phone"}, headers=h)
    assert ok.status_code == 202
    bad = client.post("/api/v1/pihole/client-label", json={"client": "198.51.100.7", "label": "x"}, headers=h)
    assert bad.status_code == 400 and "tailnet or home" in bad.json()["detail"]


def test_the_daily_cap_counts_changes_not_checks(client, monkeypatch):
    # 2026-12-31: over the cap a change waits for a signed approval (tests/common/test_slice_overcap_20261231.py)
    from common import slice_overcap
    monkeypatch.setitem(slice_overcap.SLICE_CAPS, "pihole", {"day": 3, "hour": 10})
    h = tok("ctdc-agent-x", ALL)
    for i in range(3):
        assert client.post("/api/v1/pihole/deny", json={"domain": f"n{i}.example.com"}, headers=h).status_code == 202
    r = client.post("/api/v1/pihole/deny", json={"domain": "n9.example.com"}, headers=h)
    assert r.status_code == 202 and r.json()["state"] == "awaiting-approval" and "daily cap" in r.json()["result"]
    assert client.post("/api/v1/pihole/check", json={"domain": "n9.example.com"}, headers=h).status_code == 202


def test_a_sanctions_exclusion_pushes_and_emails_the_operator(client):
    h = tok("ctdc-agent-x", ALL)
    r = client.post("/api/v1/pihole/sanctions-exclude", json={"domain": "maps.example.net", "reason": "car app"},
                    headers=h)
    assert r.status_code == 202
    kind, msg, kw = client.pushes[0]
    assert kind == "pihole_sanctions_exception" and kw["email"] is True and kw["priority"] == 4
    assert "maps.example.net" in msg and kw["detail"]["request"] == r.json()["id"]
    old = client.post("/api/v1/pihole/embargo-exclude", json={"domain": "maps.example.net"}, headers=h)
    assert old.status_code in (404, 405)                                       # the country-block route is gone


def test_the_applier_takes_pending_and_records_once(client):
    a = tok("ctdc-agent-x", ALL)
    ap = tok("pihole-applier", "pihole.request.apply")
    rid = client.post("/api/v1/pihole/allow", json={"domain": "example.org"}, headers=a).json()["id"]
    pend = client.get("/api/v1/pihole/pending", headers=ap).json()["requests"]
    assert [p["id"] for p in pend] == [rid]
    r = client.post(f"/api/v1/pihole/requests/{rid}/result", json={"state": "applied", "result": "allowed"},
                    headers=ap)
    assert r.status_code == 200
    again = client.post(f"/api/v1/pihole/requests/{rid}/result", json={"state": "failed", "result": "x"}, headers=ap)
    assert again.status_code == 409                                        # a finished request never changes
    assert client.get(f"/api/v1/pihole/requests/{rid}", headers=a).json()["state"] == "applied"
    assert client.get("/api/v1/pihole/pending", headers=ap).json()["requests"] == []
    # the applier token cannot ask for a change itself
    assert client.post("/api/v1/pihole/allow", json={"domain": "example.org"}, headers=ap).status_code == 403


def test_the_two_suffix_lists_are_the_same():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ps_", REPO / "config/pihole-actions/public_suffixes.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    assert m.PUBLIC_SUFFIXES == phr.PUBLIC_SUFFIXES
