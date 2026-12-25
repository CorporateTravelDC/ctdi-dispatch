"""2026-12-24 (operator): the CTDI Dispatch licence key, phase 1 (report only). Token round trip and tamper, the
schema, the class rules, the commercial clocks, the capability-level gate, the hash-chained usage log and its tamper
checks, counts-only enforcement and the report-only hooks. Throwaway Ed25519 keys in tmp_path only; synthetic
holders; no network."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from common import licence as L
from common import licence_usage as U

T0 = datetime(2026, 1, 5, 12, 0, 0, tzinfo=timezone.utc)


def iso(dt):
    return L.iso(dt)


@pytest.fixture
def dev(tmp_path):
    """A throwaway developer key pair in tmp_path. Each test passes it as the trusted key."""
    k = tmp_path / "dev-test.pem"
    raw = L.generate_keypair(k)
    return {"key": k, "keys": [("test", raw)], "raw": raw}


@pytest.fixture
def install(tmp_path):
    sd = tmp_path / "licence"
    sd.mkdir()
    raw = L.generate_keypair(sd / "install-key.pem")
    inst = {"v": 1, "fingerprint": L.fingerprint_of(raw), "public_key": L.b64u(raw), "created": iso(T0)}
    (sd / "install.json").write_text(json.dumps(inst))
    return {"sd": sd, "fp": inst["fingerprint"]}


def lic(fp, cls="commercial", term="provisional", caps=None, issued=T0, not_after="auto", renew_by="auto"):
    caps = caps if caps is not None else (["*"] if cls in ("personal", "research") else ["api", "watchlists"])
    if not_after == "auto":
        not_after = {"perpetual": None, "annual": L.add_calendar_year(issued),
                     "provisional": issued + timedelta(days=30)}[term]
    if renew_by == "auto":
        renew_by = None if cls in ("personal", "research") or not not_after else min(not_after, issued + timedelta(days=30))
    return {"v": 1, "typ": "licence", "licence_id": "lic-0000000000000001", "holder": "Example Holder",
            "class": cls, "term": term, "capabilities": caps, "fingerprint": fp, "seats": 1, "issued": iso(issued),
            "not_after": iso(not_after) if not_after else None, "renew_by": iso(renew_by) if renew_by else None}


FP = "fp1-" + "0" * 32


# -- token ------------------------------------------------------------------------------------------------------

def test_token_round_trip_and_tamper(dev):
    p = lic(FP)
    tok = L.encode_token(p, dev["key"])
    assert tok.startswith("ctdi1.") and tok.count(".") == 2
    assert L.decode_token(tok, dev["keys"]) == p
    head, body, sig = tok.split(".")
    other = json.loads(L.unb64u(body)); other["capabilities"] = sorted(L.CAPABILITIES)
    forged = f"{head}.{L.b64u(L.canonical(other))}.{sig}"
    with pytest.raises(L.LicenceError, match="does not verify"):
        L.decode_token(forged, dev["keys"])
    flipped = sig[:-2] + ("A" if sig[-2] != "A" else "B") + sig[-1]
    with pytest.raises(L.LicenceError):
        L.decode_token(f"{head}.{body}.{flipped}", dev["keys"])


def test_wrong_key_and_no_trusted_key(dev, tmp_path):
    tok = L.encode_token(lic(FP), dev["key"])
    other = tmp_path / "other.pem"
    raw = L.generate_keypair(other)
    with pytest.raises(L.LicenceError, match="does not verify"):
        L.decode_token(tok, [("other", raw)])
    with pytest.raises(L.LicenceError, match="unverifiable"):
        L.decode_token(tok, [])
    assert L.TRUSTED_KEYS == ()            # phase 1 ships no developer key


def test_unknown_key_rejected(dev):
    p = lic(FP); p["unlimited"] = True
    with pytest.raises(L.LicenceError, match="unknown"):
        L.validate_payload(p)
    p = lic(FP); del p["seats"]
    with pytest.raises(L.LicenceError, match="missing"):
        L.validate_payload(p)
    with pytest.raises(L.LicenceError):
        L.encode_token({**lic(FP), "extra": 1}, dev["key"])


def test_class_rules():
    with pytest.raises(L.LicenceError, match="every capability"):
        L.validate_payload(lic(FP, cls="personal", term="perpetual", caps=["watchlists"]))
    with pytest.raises(L.LicenceError, match="never expires"):
        L.validate_payload(lic(FP, cls="personal", term="annual"))
    with pytest.raises(L.LicenceError, match="never perpetual"):
        L.validate_payload(lic(FP, term="perpetual", not_after=None))
    with pytest.raises(L.LicenceError, match="past its limit"):
        L.validate_payload(lic(FP, term="provisional", not_after=T0 + timedelta(days=31)))
    with pytest.raises(L.LicenceError, match="past its limit"):
        L.validate_payload(lic(FP, term="annual", not_after=L.add_calendar_year(T0) + timedelta(seconds=1)))
    with pytest.raises(L.LicenceError, match="api capability"):
        L.validate_payload(lic(FP, cls="api", caps=["watchlists"]))
    with pytest.raises(L.LicenceError, match="known capabilities"):
        L.validate_payload(lic(FP, caps=["*"]))
    with pytest.raises(L.LicenceError, match="known capabilities"):
        L.validate_payload(lic(FP, caps=["teleport"]))
    L.validate_payload(lic(FP, cls="api", caps=["api"]))
    L.validate_payload(lic(FP, cls="research", term="annual"))


def test_calendar_year():
    assert L.add_calendar_year(datetime(2028, 2, 29, tzinfo=timezone.utc)) == datetime(2029, 2, 28, tzinfo=timezone.utc)
    assert L.add_calendar_year(T0) == T0.replace(year=2027)


# -- verdicts ---------------------------------------------------------------------------------------------------

def ev(cap, p, now, **kw):
    kw.setdefault("fingerprint", FP)
    return L.evaluate_capability(cap, p, now, **kw)


def test_personal_has_every_capability_and_never_expires():
    p = lic(FP, cls="personal", term="perpetual")
    far = T0 + timedelta(days=365 * 40)
    for cap in L.CAPABILITIES:
        v = ev(cap, p, far)
        assert v.allowed and v.state == "active" and not v.enforced
    assert ev("watchlists", p, far, last_use={"watchlists": "2026-01-05"}).state == "active"   # no pause, no stale


def test_commercial_provisional_then_expired():
    p = lic(FP)
    assert ev("watchlists", p, T0 + timedelta(days=5)).state == "provisional"
    assert ev("watchlists", p, T0 + timedelta(days=30)).state == "expired"


def test_commercial_annual_ends_after_one_calendar_year():
    p = lic(FP, term="annual")
    end = L.add_calendar_year(T0)
    last = end - timedelta(days=1)
    v = ev("api", p, last, last_checkin=last - timedelta(days=1), last_use={"api": last.strftime("%Y-%m-%d")})
    assert v.state == "active" and v.allowed
    assert ev("api", p, end, last_checkin=end - timedelta(days=1)).state == "expired"


def test_seven_day_pause_and_refresh_clears_it():
    p = lic(FP, term="annual")
    now = T0 + timedelta(days=20)
    used = (T0 + timedelta(days=10)).strftime("%Y-%m-%d")
    assert ev("watchlists", p, now, last_use={"watchlists": used}, last_checkin=T0).state == "paused"
    assert ev("watchlists", p, T0 + timedelta(days=15), last_use={"watchlists": used}).state == "active"
    # a fresh refresh token (an accepted check-in) after the pause clears it
    assert ev("watchlists", p, now, last_use={"watchlists": used},
              last_checkin=now - timedelta(hours=1)).state == "active"
    # a pause is per capability: api was used yesterday
    assert ev("api", p, now, last_use={"api": (now - timedelta(days=1)).strftime("%Y-%m-%d")}).state == "active"


def test_thirty_day_stale():
    p = lic(FP, term="annual")
    now = T0 + timedelta(days=31)
    today = {"watchlists": now.strftime("%Y-%m-%d")}
    assert ev("watchlists", p, now, last_use=today).state == "stale"
    assert ev("watchlists", p, now, last_use=today, last_checkin=now - timedelta(days=29)).state == "active"


def test_revoked_wrong_machine_and_not_yet_valid():
    p = lic(FP, term="annual")
    now = T0 + timedelta(days=1)
    for r in (L.Revocations(licence_ids=frozenset({p["licence_id"]})), L.Revocations(fingerprints=frozenset({FP})),
              L.Revocations(token_sha256=frozenset({"a" * 64}))):
        assert ev("api", p, now, revoked=r, token_hash="a" * 64).state == "revoked"
    assert ev("api", p, now, fingerprint="fp1-" + "1" * 32).state == "wrong_machine"
    assert ev("api", p, T0 - timedelta(days=1)).state == "not_yet_valid"


def test_capability_level_gate_every_watchlist_scope():
    """Watchlists off means every watchlist scope is off: the gate has no per-scope switch."""
    p = lic(FP, caps=["api"])
    now = T0 + timedelta(days=1)
    watch_types = [t for t, c in L.USAGE_TYPES.items() if c == "watchlists"]
    assert {"watch_add_flight", "watch_add_train", "watch_add_vessel", "watch_add_flight_batch",
            "watch_add_train_batch", "watch_add_permanent_batch"} <= set(watch_types)
    for t in watch_types:
        assert ev(L.USAGE_TYPES[t], p, now).state == "capability_off"
    assert ev("api", p, now).allowed
    with pytest.raises(L.LicenceError):
        ev("watchlists.flight", p, now)            # no scope names in the registry


def test_unlicensed_and_unverifiable(install, dev, monkeypatch):
    v = L.evaluate("watchlists", T0, install["sd"], keys=dev["keys"])
    assert v.state == "unlicensed" and v.reason == "unlicensed (report only)" and not v.enforced
    (install["sd"] / "licence.token").write_text(L.encode_token(lic(install["fp"]), dev["key"]))
    assert L.evaluate("watchlists", T0, install["sd"], keys=[]).state == "unverifiable"
    assert L.evaluate("watchlists", T0 + timedelta(days=1), install["sd"], keys=dev["keys"]).state == "provisional"


# -- usage log --------------------------------------------------------------------------------------------------

def day(n):
    return T0 + timedelta(days=n)


def filled(sd):
    log = U.UsageLog(sd)
    log.record("watch_add_flight", day(0)); log.record("watch_add_flight", day(0)); log.record("admin_action", day(0))
    log.record("watch_add_train", day(1)); log.record("admin_action", day(2))
    log.close_days(day(3))
    return log


def test_chain_verifies_and_counts(tmp_path):
    log = filled(tmp_path)
    ents = log.entries()
    assert [e["seq"] for e in ents] == list(range(4)) and ents[0]["prev"] == U.GENESIS
    assert log.verify() == (True, "")
    h = log.head()
    assert h["count"] == 4 and h["totals"] == {"watch_add_flight|watchlists": 2, "admin_action|api": 2,
                                                "watch_add_train|watchlists": 1}


def test_chain_break_rewind_and_count_drop(tmp_path):
    log = filled(tmp_path)
    old = log.head()
    ents = log.entries()
    # break: an edited count
    bad = [dict(e) for e in ents]; bad[1]["count"] = 0
    assert not U.verify_chain(bad)[0]
    # rewind: a shorter log
    assert "rewind" in U.compare_heads(old, {"head": ents[1]["hash"], "count": 2, "totals": U.totals_of(ents[:2])})
    # count drop: a rebuilt chain with lower counts, same length
    rebuilt, prev = [], U.GENESIS
    for i, e in enumerate(ents):
        r = U.make_entry(i, e["day"], e["type"], max(0, e["count"] - 1), prev); rebuilt.append(r); prev = r["hash"]
    new = {"head": prev, "count": len(rebuilt), "totals": U.totals_of(rebuilt)}
    found = U.compare_heads(old, new)
    assert "count_drop" in found and "break" in found
    # and the honest continuation passes
    log.record("admin_action", day(3)); log.close_days(day(4))
    after = log.entries()
    assert U.compare_heads(old, log.head(), after[old["count"]:]) == []
    # a since-run that does not start at the old head is a break
    assert "break" in U.compare_heads(old, new, rebuilt)


def test_counts_only_nothing_else_can_be_written(tmp_path):
    log = U.UsageLog(tmp_path)
    for t in ("watch_add_flight N000TS", "QQQ123", "swimuser@example.com", "38.9N 77.0W"):
        with pytest.raises(L.LicenceError):
            log.record(t, T0)
    with pytest.raises(TypeError):
        log.record("admin_action", T0, note="free text")          # no free-text parameter exists
    with pytest.raises(L.LicenceError):
        log.record("admin_action", T0, n=1.5)
    with pytest.raises(L.LicenceError):
        U.make_entry(0, "2026-01-05", "watch_add_flight", 1, "x")
    e = U.make_entry(0, "2026-01-05", "admin_action", 1, U.GENESIS)
    assert set(e) == U.ENTRY_KEYS
    with pytest.raises(L.LicenceError):
        U.check_entry({**e, "callsign": "QQQ123"})
    with pytest.raises(L.LicenceError):
        U.check_entry({**e, "capability": "watchlists"})           # the type fixes the capability
    # a log with an extra field does not verify
    (tmp_path / "usage.jsonl").write_text(json.dumps({**e, "hex": "000001"}) + "\n")
    assert not log.verify()[0]
    with pytest.raises(L.LicenceError):
        L.save_last_use(tmp_path, "watchlists", "QQQ123")


# -- report-only hook -------------------------------------------------------------------------------------------

def test_report_counts_logs_and_never_raises(install, dev, monkeypatch):
    v = L.report("watch_add_vessel", T0, install["sd"], keys=dev["keys"])
    assert v.state == "unlicensed"
    assert U.UsageLog(install["sd"]).open_day() == {"day": "2026-01-05", "counts": {"watch_add_vessel": 1}}
    assert L.load_last_use(install["sd"]) == {"watchlists": "2026-01-05"}
    assert L.report("not_a_type", T0, install["sd"]) is None                 # never raises
    (install["sd"] / "licence.token").write_text("ctdi1.garbage.garbage")
    assert L.report("admin_action", T0, install["sd"], keys=dev["keys"]).state == "invalid"
    monkeypatch.setattr(L, "evaluate", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert L.report("admin_action", T0, install["sd"]) is None


def test_report_does_not_clear_a_pause(install, dev):
    sd = install["sd"]
    (sd / "licence.token").write_text(L.encode_token(lic(install["fp"], term="annual"), dev["key"]))
    L.save_last_use(sd, "watchlists", "2026-01-05")
    later = T0 + timedelta(days=9)
    v = L.report("watch_add_flight", later, sd, keys=dev["keys"])
    assert v.state == "paused" and not v.enforced
    assert L.load_last_use(sd)["watchlists"] == "2026-01-05"               # the pause stays
    assert U.UsageLog(sd).open_day()["counts"] == {"watch_add_flight": 1}  # the use is still counted


def test_auth_hook_never_blocks(monkeypatch):
    from auth import auth
    from common import licence
    monkeypatch.setattr(licence, "report", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert auth.report_usage("admin_action") is None
    assert auth.report_usage("watch_add_flight") is None


def test_watchlist_routes_carry_the_hook_for_every_scope():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "src/web/routes/watchlist.py").read_text()
    for t, c in L.USAGE_TYPES.items():
        if c == "watchlists":
            assert f'report_usage("{t}")' in src
