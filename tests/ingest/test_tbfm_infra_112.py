"""NAS tripwire spec v4 11.2 (2026-12-12): TBFM interface status (oth/int) and departure release mode (con/scc).
Fixtures follow the shape of the 2026-12-10..12 census samples; centre and airport ids are the public FAA
identifiers, message ids, stream numbers and stream names are made up."""
from __future__ import annotations

import pytest

from common import nas_status, tbfm_infra as ti
from ingest import swim_client as sc

NS = 'xmlns="urn:us:gov:dot:faa:atm:tfm:tbfmmeteringpublication:1.1.0"'
T0 = 1_795_500_000.0          # 2026-11-17T...Z; only differences matter
ISO = "2026-11-17T{:02d}:{:02d}:{:02d}Z"


def _iso(t: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _int(artcc="ZDC", ifn="ZDC", ift="ERAM", ifs="UP", ifm="UP", t=T0) -> bytes:
    return (f'<?xml version="1.0"?><env {NS} envSrce="TMA.{artcc}.FAA.GOV" envTime="{_iso(t)}">'
            f'<tma msgId="1" msgTime="{_iso(t)}"><oth><int><ifn>{ifn}</ifn><ift>{ift}</ift><ifs>{ifs}</ifs>'
            f'<ifm>{ifm}</ifm></int></oth></tma></env>').encode()


def _dest(artcc, kind, sync="RTM"):
    return f"TBFM/All/{artcc}/A/{kind}/{sync}"


def _cc(apt, apreq, sch="ACCEPT", cc_type="AMD"):
    return (f'<cc ccType="{cc_type}"><apt>{apt[1:]}</apt><apt_icao>{apt}</apt_icao><apreq>{apreq}</apreq>'
            f'<sch>{sch}</sch></cc>')


def _ssc(ssn, ccs, ssc_type="AMD", name="Q_TEST_STREAM"):
    inner = f"<ssn>{ssn}</ssn>" + (f"<sscname>{name}</sscname>" if name else "")
    if ccs is not None:
        inner += "<ccs>" + "".join(ccs) + "</ccs>"
    return f'<ssc sscType="{ssc_type}">{inner}</ssc>'


def _scc(artcc, sscs, t=T0, scc_type="NOW", tra="D01", tim=None) -> bytes:
    return (f'<?xml version="1.0"?><env {NS} envSrce="TMA.{artcc}.FAA.GOV" envTime="{_iso(t)}">'
            f'<tma msgTime="{_iso(t)}" msgId="2"><con><scc sccType="{scc_type}"><tra>{tra}</tra>'
            f'<tim>{tim or _iso(t)}</tim><sscs>{"".join(sscs)}</sscs></scc></con></tma></env>').encode()


@pytest.fixture(autouse=True)
def _fresh():
    ti._reset_for_tests()
    nas_status._reset_for_tests()
    yield
    ti._reset_for_tests()
    nas_status._reset_for_tests()


def _trans():
    return nas_status.get_transitions(0, source=ti.IFACE_SOURCE, limit=100)

# ------------------------------------------------------------------ classification


def test_classify_by_destination_then_sniff():
    assert ti.classify(_dest("ZDC", "oth/int"), b"<x/>") == "int"
    assert ti.classify(_dest("ZDC", "con/scc", "PER"), b"<x/>") == "scc"
    assert ti.classify(_dest("ZDC", "air/flt"), _int()) is None        # destination wins
    assert ti.classify(None, _int()) == "int"
    assert ti.classify(None, _scc("ZDC", [])) == "scc"
    assert ti.classify(None, b"<env><tma><air/></tma></env>") is None
    assert ti._kind_from_dest(_dest("ZTL", "oth/int", "PER")) == ("ZTL", "oth/int", "PER")

# ------------------------------------------------------------------ interface status


def test_dn_counts_only_after_holding_a_full_cycle():
    ti.handle_int(_int(ifn="WXIF1", ift="WXIF", t=T0), _dest("ZDC", "oth/int"), T0)
    assert [t["new_state"] for t in _trans()] == ["UP"]
    ti.handle_int(_int(ifn="WXIF1", ift="WXIF", ifs="DN", t=T0 + 60), _dest("ZDC", "oth/int"), T0 + 60)
    ti.sweep(T0 + 60 + 600)                                            # 10 min: still pending
    assert [t["new_state"] for t in _trans()] == ["UP"]
    ti.sweep(T0 + 60 + ti.HOLD_S + 1)
    rows = _trans()
    assert rows[0]["new_state"] == "DN" and rows[0]["prev_state"] == "UP"
    assert '"episode": "open"' in rows[0]["detail"]
    assert ti.wxif_down("ZDC")[0]["ifn"] == "WXIF1"
    t_up = T0 + 60 + ti.HOLD_S + 120
    ti.handle_int(_int(ifn="WXIF1", ift="WXIF", t=t_up), _dest("ZDC", "oth/int", "PER"), t_up)
    rows = _trans()
    assert rows[0]["new_state"] == "UP" and '"episode": "close"' in rows[0]["detail"]
    assert rows[0]["msg_kind"] == "PER"


def test_short_dn_is_a_blip_not_an_episode():
    d = _dest("ZDC", "oth/int")
    ti.handle_int(_int(t=T0), d, T0)
    ti.handle_int(_int(ifs="DN", t=T0 + 10), d, T0 + 10)
    ti.handle_int(_int(t=T0 + 40), d, T0 + 40)
    assert [t["new_state"] for t in _trans()] == ["UP"]
    assert ti._ifaces[("ZDC", "ERAM", "ZDC")]["blips"] == 1


def test_vanished_versus_not_observed():
    d = _dest("ZDC", "oth/int")
    ti.handle_int(_int(ifn="A80", ift="STAR", t=T0), d, T0)
    ti.handle_int(_int(ifn="ZDC", ift="ERAM", t=T0), d, T0)
    ti.handle_int(_int(artcc="ZNY", ifn="ZNY", ift="ERAM", t=T0), _dest("ZNY", "oth/int"), T0)
    later = T0 + ti.VANISH_S + 60
    ti.handle_int(_int(ifn="ZDC", ift="ERAM", t=later), d, later)      # ZDC's ERAM still reports
    ti.sweep(later + 1)
    st = {k: v["state"] for k, v in ti._ifaces.items()}
    assert st[("ZDC", "STAR", "A80")] == "VANISHED"
    assert st[("ZNY", "ERAM", "ZNY")] == "NOT_OBSERVED"
    assert st[("ZDC", "ERAM", "ZDC")] == "UP"
    assert not ti.wxif_down("ZNY")
    ti.handle_int(_int(ifn="A80", ift="STAR", t=later + 30), d, later + 30)
    assert ti._ifaces[("ZDC", "STAR", "A80")]["state"] == "UP"
    assert _trans()[0]["prev_state"] == "VANISHED"


def test_ifm_is_carried_not_judged_and_replays_ignored():
    d = _dest("ZDC", "oth/int")
    ti.handle_int(_int(ifm="DN", t=T0), d, T0)
    st = ti._ifaces[("ZDC", "ERAM", "ZDC")]
    assert st["ifm"] == "DN" and st["state"] == "UP"
    ti.handle_int(_int(ifs="DN", t=T0 - 100), d, T0)                   # older body
    assert st["ifs"] == "UP"


def test_state_survives_a_restart():
    d = _dest("ZDC", "oth/int")
    ti.handle_int(_int(ifs="DN", t=T0), d, T0)
    ti.sweep(T0 + ti.HOLD_S + 1)
    n = len(_trans())
    ti._reset_for_tests()
    nas_status._reset_for_tests()
    ti.handle_int(_int(ifs="DN", t=T0 + ti.HOLD_S + 30), d, T0 + ti.HOLD_S + 30)
    ti.sweep(T0 + ti.HOLD_S + 90)
    assert len(_trans()) == n                                           # nothing re-emitted

# ------------------------------------------------------------------ release mode


def test_release_changes_only_on_apreq_or_sch_change():
    d = _dest("ZFW", "con/scc", "PER")
    rows = ti.handle_scc(_scc("ZFW", [_ssc("7", [_cc("KDFW", "OFF"), _cc("KDAL", "OFF")], "NEW")], t=T0), d, T0)
    assert sorted((r["airport"], r["change_kind"], r["new_apreq"]) for r in rows) == [
        ("KDAL", "initial", "OFF"), ("KDFW", "initial", "OFF")]
    assert all(r["sync"] == "PER" for r in rows)
    # PER restatement, same content, different type attributes: hashed equal, not parsed, nothing written
    assert ti.handle_scc(_scc("ZFW", [_ssc("7", [_cc("KDFW", "OFF", cc_type="NEW"), _cc("KDAL", "OFF",
                                                                                         cc_type="NEW")], "NEW")],
                              t=T0 + 900), d, T0 + 900) == []
    # RTM amendment: one airport to MANUAL
    rows = ti.handle_scc(_scc("ZFW", [_ssc("7", [_cc("KDFW", "MANUAL"), _cc("KDAL", "OFF")])], t=T0 + 1000),
                         _dest("ZFW", "con/scc", "RTM"), T0 + 1000)
    assert [(r["airport"], r["prev_apreq"], r["new_apreq"], r["change_kind"], r["sync"]) for r in rows] == [
        ("KDFW", "OFF", "MANUAL", "change", "RTM")]
    assert {r["apreq"] for r in ti.release_mode("DFW")} == {"MANUAL"}
    # a new airport in a known centre is "added"
    rows = ti.handle_scc(_scc("ZFW", [_ssc("8", [_cc("KAUS", "AUTO")])], t=T0 + 1100), d, T0 + 1100)
    assert rows[0]["change_kind"] == "added"


def test_unchanged_per_body_is_not_parsed(monkeypatch):
    d = _dest("ZFW", "con/scc", "PER")
    body = _scc("ZFW", [_ssc("7", [_cc("KDFW", "OFF")], "NEW")], t=T0)
    ti.handle_scc(body, d, T0)
    calls = []
    real = ti._parse_ssc
    monkeypatch.setattr(ti, "_parse_ssc", lambda chunk: calls.append(1) or real(chunk))
    ti.handle_scc(_scc("ZFW", [_ssc("7", [_cc("KDFW", "OFF")], "NEW")], t=T0 + 900), d, T0 + 900)
    assert calls == []


def test_ssc_del_emits_deleted_for_every_airport_and_cc_del_for_one():
    d = _dest("ZID", "con/scc")
    ti.handle_scc(_scc("ZID", [_ssc("11", [_cc("KCVG", "AUTO"), _cc("KSDF", "AUTO"), _cc("KIND", "AUTO")])],
                       t=T0), d, T0)
    rows = ti.handle_scc(_scc("ZID", [_ssc("11", [_cc("KIND", "AUTO", cc_type="DEL")])], t=T0 + 60), d, T0 + 60)
    assert [(r["airport"], r["change_kind"]) for r in rows] == [("KIND", "deleted")]
    rows = ti.handle_scc(_scc("ZID", [_ssc("11", None, "DEL", name=None)], t=T0 + 120), d, T0 + 120)
    assert sorted((r["airport"], r["change_kind"]) for r in rows) == [("KCVG", "deleted"), ("KSDF", "deleted")]
    assert ti.release_mode("KCVG") == []


def test_amendment_without_airports_and_plans_stored_apart():
    d = _dest("ZID", "con/scc")
    assert ti.handle_scc(_scc("ZID", ['<ssc sscType="AMD"><ssn>111</ssn><ssd>0.0</ssd></ssc>'], t=T0), d, T0) == []
    plan = _scc("ZID", [_ssc("12", [_cc("KCVG", "MANUAL")])], t=T0, scc_type="CHG", tim=_iso(T0 + 3600))
    assert ti.handle_scc(plan, d, T0) == []
    assert ti.release_mode("KCVG") == []
    from common import db
    with db.conn() as c:
        p = [dict(r) for r in c.execute("SELECT artcc, scc_type, effective_at FROM tbfm_release_plans")]
    assert p == [{"artcc": "ZID", "scc_type": "CHG", "effective_at": T0 + 3600}]


def test_replay_ignored_and_restart_reemits_nothing():
    d = _dest("ZOB", "con/scc")
    ti.handle_scc(_scc("ZOB", [_ssc("3", [_cc("KCLE", "AUTO")])], t=T0 + 100), d, T0 + 100)
    assert ti.handle_scc(_scc("ZOB", [_ssc("3", [_cc("KCLE", "MANUAL")])], t=T0), d, T0 + 200) == []
    ti._reset_for_tests()
    assert ti.handle_scc(_scc("ZOB", [_ssc("3", [_cc("KCLE", "AUTO")], "NEW")], t=T0 + 900), d, T0 + 900) == []
    rows = ti.handle_scc(_scc("ZOB", [_ssc("3", [_cc("KCLE", "SEMI")])], t=T0 + 1000), d, T0 + 1000)
    assert [(r["prev_apreq"], r["new_apreq"]) for r in rows] == [("AUTO", "SEMI")]


def test_failed_write_drops_memory_and_reseeds(monkeypatch):
    d = _dest("ZOB", "con/scc")
    ti.handle_scc(_scc("ZOB", [_ssc("3", [_cc("KCLE", "AUTO")])], t=T0), d, T0)
    monkeypatch.setattr(ti, "_write_release", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    assert ti.handle_scc(_scc("ZOB", [_ssc("3", [_cc("KCLE", "MANUAL")])], t=T0 + 60), d, T0 + 60) == []
    assert not any(k[0] == "ZOB" for k in ti._rel)
    monkeypatch.undo()
    rows = ti.handle_scc(_scc("ZOB", [_ssc("3", [_cc("KCLE", "MANUAL")])], t=T0 + 120), d, T0 + 120)
    assert [(r["prev_apreq"], r["new_apreq"]) for r in rows] == [("AUTO", "MANUAL")]

# ------------------------------------------------------------------ signal


def test_manual_surge_needs_four_centres_inside_fifteen_minutes():
    def ch(a, t, new="MANUAL", prev="AUTO"):
        return {"artcc": a, "prev_apreq": prev, "new_apreq": new, "source_time": t}
    now = T0 + 900
    rows = [ch("ZDC", T0 + 100), ch("ZNY", T0 + 200), ch("ZOB", T0 + 300)]
    assert ti.manual_surge(rows, now) is None
    rows.append(ch("ZID", T0 + 400))
    sig = ti.manual_surge(rows, now)
    assert sig["centres"] == ["ZDC", "ZID", "ZNY", "ZOB"] and sig["count"] == 4
    assert ti.manual_surge(rows, now + 200) is None                     # ZDC fell out of the window
    already = [ch(a, T0 + 100, prev="MANUAL") for a in ("ZDC", "ZNY", "ZOB", "ZID")]
    assert ti.manual_surge(already, now) is None                        # no switch, no signal
    assert ti.manual_surge([ch(a, T0 + 100, new="SEMI") for a in ("ZDC", "ZNY", "ZOB", "ZID")], now) is None


def test_manual_surge_from_stored_changes():
    for i, a in enumerate(("ZDC", "ZNY", "ZOB", "ZID")):
        d = _dest(a, "con/scc")
        ti.handle_scc(_scc(a, [_ssc("1", [_cc("KIAD", "AUTO")])], t=T0), d, T0)
        ti.handle_scc(_scc(a, [_ssc("1", [_cc("KIAD", "MANUAL")])], t=T0 + 60 * (i + 1)), d, T0 + 60 * (i + 1))
    sig = ti.manual_surge(ti.recent_changes(T0), T0 + 300)
    assert sig and sig["count"] == 4

# ------------------------------------------------------------------ handler wiring


def test_tbfm_handler_routes_infra_messages_before_the_flight_parser(monkeypatch):
    import ingest.parsers.tbfm_parser as tp
    monkeypatch.setattr(tp, "parse_tbfm_message", lambda *_a: pytest.fail("flight parser must be skipped"))
    assert sc._handle_tbfm_message(_int(), {sc.DEST_HEADER: _dest("ZDC", "oth/int")}) is True
    assert sc._handle_tbfm_message(_scc("ZDC", [_ssc("1", [_cc("KIAD", "AUTO")])]),
                                   {sc.DEST_HEADER: _dest("ZDC", "con/scc", "PER")}) is True
    assert sc._handle_tbfm_message(_int(), None) is True                 # no header: byte sniff


def test_flight_messages_still_reach_the_flight_parser(monkeypatch):
    import ingest.parsers.tbfm_parser as tp
    seen = []
    monkeypatch.setattr(tp, "parse_tbfm_message", lambda p: seen.append(p) or [])
    sc._handle_tbfm_message(b'<env><tma><air apt="DCA"/></tma></env>', {sc.DEST_HEADER: "TBFM/All/ZDC/A/air/flt/RTM"})
    assert len(seen) == 1
