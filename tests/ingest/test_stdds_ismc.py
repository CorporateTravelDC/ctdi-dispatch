"""NAS tripwire spec v4 11.1 (2026-12-12): STDDS ISMC link state and DS data-flow meters. Fixtures are shaped on
the census samples of 12-10..12-12 (element paths, value vocabulary); facility ids are public FAA airport and
TRACON identifiers, counts and times are made up."""
from __future__ import annotations

import pytest

from common import db, nas_status
from common import stdds_ismc as ismc
from ingest import census
from ingest import swim_client as sc
from ingest.parsers import ismc_parser as ip

T0 = 1_795_500_000.0          # 2026-11-23T.. UTC; hour = time.gmtime(T0).tm_hour


@pytest.fixture(autouse=True)
def _fresh():
    nas_status._reset_for_tests()
    ip._reset_for_tests()
    census._reset_for_tests()
    yield
    nas_status._reset_for_tests()
    ip._reset_for_tests()
    census._reset_for_tests()


def _conn(name, status="Normal", state="Active"):
    return (f"<connection><name>{name}</name><connectionStatus>{status}</connectionStatus>"
            f"<connectionState>{state}</connectionState><connectionMode>Online</connectionMode></connection>")


def _stars(link_status="Normal", b_state="Active", rollup="Available"):
    return (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><ns2:TerminalAutomationInformationServiceStatus '
            f'xmlns:ns2="urn:us:gov:dot:faa:atm:terminal:entities:v4-0:status"><serviceStatus>{rollup}</serviceStatus>'
            f'<starsLinks><starsLink><name>Y90_STARS</name><linkStatus>{link_status}</linkStatus><linkMode>Online'
            f'</linkMode><connections>{_conn("Y90_STARS_A")}{_conn("Y90_STARS_B", state=b_state)}</connections>'
            f'</starsLink><starsLink><name>ALB_STARS</name><linkStatus>Normal</linkStatus><linkMode>Online</linkMode>'
            f'<connections>{_conn("ALB_STARS_A")}</connections></starsLink></starsLinks>'
            f'</ns2:TerminalAutomationInformationServiceStatus>').encode()


TDLS = (b'<?xml version="1.0"?><ns2:TowerDepartureEventServiceStatus xmlns:ns2="urn:us:gov:dot:faa:atm:terminal:'
        b'entities:v4-0:status"><serviceStatus>Available</serviceStatus><efstsLinks/><tdlsLinks><tdlsLink><name>'
        b'KVNY_TDLS</name><linkStatus>Failed</linkStatus><linkMode>Online</linkMode></tdlsLink></tdlsLinks>'
        b'</ns2:TowerDepartureEventServiceStatus>')


def _ls(link="KVNY_TDLS", state="FAILED", t="2026-12-10T00:21:16.964Z", fac="SCT"):
    return (f'<?xml version="1.0"?><ns3:AssetMonitorMessage id="1" timestamp="{t}" messageType="SE" '
            f'xmlns:ns2="https://mmixm.aero/features/1.1.1" xmlns:ns3="https://mmixm.aero/base/1.1.1"><ns2:Monitoring>'
            f'<severity>High</severity><eventTime>{t}</eventTime><AssetOperationalState><assetName>STDDS TDES'
            f'</assetName><additionalInformation><namevalue name="OMI_EVENT_TITLE" value="{fac} {link} {state}"/>'
            f'<namevalue name="OMI_EVENT_DESCRIPTION" value="{link} {state}"/></additionalInformation>'
            f'<assetIdentifier><associatedOperationalReference><facilityType>TRACO</facilityType><facilityIdent>{fac}'
            f'</facilityIdent></associatedOperationalReference></assetIdentifier></AssetOperationalState>'
            f'</ns2:Monitoring></ns3:AssetMonitorMessage>').encode()


HEARTBEAT = (b'<?xml version="1.0"?><ns3:AssetMessage id="9" timestamp="2026-12-11T23:59:55.618Z" messageType="Heartbeat"'
             b' xmlns:ns2="https://mmixm.aero/features/1.1.1" xmlns:ns3="https://mmixm.aero/base/1.1.1"><ns2:Asset>'
             b'<assetName>STDDS Heartbeat</assetName><additionalInformation><namevalue name="OMI_EVENT_SUBCATEGORY" '
             b'value="SCT"/></additionalInformation></ns2:Asset></ns3:AssetMessage>')


def _ds(counts: dict, log=()):
    meters = "".join(
        f'<p k="DRS:messageFreq:{m}" v="Meter"><p k="count" v="{c}"/><p k="mean" v="1.0"/><p k="m1" v="9.9"/></p>'
        for m, c in counts.items())
    ev = "".join(f'<p k="{i}" v="{line}"/>' for i, line in enumerate(log))
    return (f'<?xml version="1.0"?><ns2:STDDSStatus xmlns:ns2="urn:us:gov:dot:faa:atm:terminal:entities:v4-0:status">'
            f'<p k="mwStatus" v="NORMAL"/><p k="DRS" v=""><p k="metrics" v="">{meters}</p></p>'
            f'<p k="linkStatusDetails"><p k="KVNY_RVR" v="unknown"/></p><p k="systemEvents">{ev}</p>'
            f'</ns2:STDDSStatus>').encode()


def _rows(source=None):
    with db.conn() as c:
        ip._ensure(c)
        sql = "SELECT * FROM nas_status_transitions" + (" WHERE source = ?" if source else "") + " ORDER BY id"
        return [dict(r) for r in c.execute(sql, (source,) if source else ()).fetchall()]


# -- classification and decoding -----------------------------------------------------------------------------

def test_classifier_takes_every_ismc_root_and_nothing_else():
    for p in (_stars(), TDLS, _ls(), HEARTBEAT, _ds({"SMS:e06:KLAX_ASDE-X_A": 1})):
        assert ismc.is_ismc(p)
    assert ismc.is_ismc(b'<?xml version="1.0"?><ns2:TAStatus xmlns:ns2="urn:x"><src>MLI</src></ns2:TAStatus>')
    assert not ismc.is_ismc(b'<?xml version="1.0"?><ns2:TATrackAndFlightPlan xmlns:ns2="urn:x"/>')
    assert not ismc.is_ismc(b'<asdexMsg/>')


def test_service_status_any_link_family_and_placement():
    dec = ismc.decode_service_status(_stars())
    assert dec["service"] == "TerminalAutomationInformationServiceStatus" and dec["service_status"] == "Available"
    y90 = next(l for l in dec["links"] if l["link"] == "Y90_STARS")
    assert (y90["family"], y90["facility"]) == ("STARS", "Y90")
    assert [c["connectionState"] for c in y90["connections"]] == ["Active", "Active"]
    tdls = ismc.decode_service_status(TDLS)["links"]
    assert [(l["link"], l["family"], l["facility"], l["link_status"]) for l in tdls] == \
        [("KVNY_TDLS", "TDLS", "KVNY", "Failed")]
    assert ismc.placement("KLAX_ASDE-X") == "KLAX" and ismc.family_of("asdexLink", "PANC_ASSC") == "ASSC"


def test_ls_event_and_heartbeat_decode():
    ev = ismc.decode_asset(_ls())
    assert (ev["kind"], ev["facility"], ev["link"], ev["system"], ev["state"]) == \
        ("ls", "SCT", "KVNY_TDLS", "TDLS", "FAILED")
    assert ismc.decode_asset(HEARTBEAT)["kind"] == "heartbeat"


def test_ds_decode_counts_and_ring_buffer():
    dec = ismc.decode_ds(_ds({"SMS:e06:KLAX_ASDE-X_A": 53, "RDS:r1:KVNY_RVR_A": 7},
                             ["2026-12-11T23:44:42Z,ExternalLinkStatus:KSAN_RVR Link Status: FAILED (KSAN_RVR)"]))
    assert dec["meters"] == {"SMS:e06:KLAX_ASDE-X_A": 53.0, "RDS:r1:KVNY_RVR_A": 7.0}
    (t, cat, text, link, state), = dec["log"]
    assert (cat, link, state) == ("ExternalLinkStatus", "KSAN_RVR", "FAILED") and t is not None
    assert ismc.meter_target("SMS:e06:KLAX_ASDE-X_A") == ("SMS", "e06", "KLAX_ASDE-X_A")


# -- storage --------------------------------------------------------------------------------------------------

def test_verbatim_repeats_upsert_and_only_changes_write_transitions():
    for i in range(5):
        assert ip.handle(_stars(), received_at=T0 + i)
    with db.conn() as c:
        rows = [dict(r) for r in c.execute("SELECT link, seen_count, link_status FROM stdds_ismc_links ORDER BY link")]
    assert [r["link"] for r in rows] == ["ALB_STARS", "Y90_STARS"]
    first = len(_rows("stdds_link"))
    assert first > 0 and all(r["change_kind"] == "initial" for r in _rows("stdds_link"))
    # B side takes over (A/B failover) and the link degrades: only the changed fields are written
    ip.handle(_stars(link_status="Failed", b_state="Standby"), received_at=T0 + 10)
    new = _rows("stdds_link")[first:]
    assert {(r["facility"], r["field"], r["prev_state"], r["new_state"]) for r in new} == {
        ("Y90_STARS", "linkStatus", "Normal", "Failed"),
        ("Y90_STARS", "Y90_STARS_B:connectionState", "Active", "Standby")}


def test_repeat_counts_flush_after_the_interval():
    ip.handle(_stars(), received_at=T0)
    for i in range(1, 4):
        ip.handle(_stars(), received_at=T0 + i)
    ip.handle(_stars(), received_at=T0 + ip.LINK_FLUSH_S + 1)
    with db.conn() as c:
        r = dict(c.execute("SELECT seen_count, last_seen FROM stdds_ismc_links WHERE link = 'Y90_STARS'").fetchone())
    assert r["seen_count"] == 5 and r["last_seen"] == T0 + ip.LINK_FLUSH_S + 1


def test_restart_reemits_nothing():
    ip.handle(_stars(), received_at=T0)
    n = len(_rows())
    nas_status._reset_for_tests()
    ip._reset_for_tests()
    ip.handle(_stars(), received_at=T0 + 60)
    assert len(_rows()) == n


def test_ls_events_flap_into_one_episode_key_and_replays_are_ignored():
    ip.handle(_ls(state="FAILED", t="2026-12-10T00:21:16Z"), received_at=T0)
    ip.handle(_ls(state="NORMAL", t="2026-12-10T00:21:51Z"), received_at=T0 + 1)
    ip.handle(_ls(state="FAILED", t="2026-12-10T00:22:30Z"), received_at=T0 + 2)
    ip.handle(_ls(state="NORMAL", t="2026-12-10T00:21:51Z"), received_at=T0 + 3)      # replay: older body
    rows = _rows("stdds_ls")
    assert [r["new_state"] for r in rows] == ["FAILED", "NORMAL", "FAILED"]
    import json
    assert len({json.loads(r["detail"])["episode_key"] for r in rows}) == 1
    assert ip.handle(HEARTBEAT, received_at=T0) is True and len(_rows("stdds_ls")) == 3


def test_ring_buffer_lines_are_stored_once():
    log = ["2026-12-11T23:44:42Z,ExternalLinkStatus:KSAN_RVR Link Status: FAILED (KSAN_RVR)",
           "2026-12-10T13:56:28Z,ExternalLinkStatus:KSNA_TDLS Link Status: NORMAL (KSNA_TDLS)"]
    ip.handle(_ds({"SMS:e06:KLAX_ASDE-X_A": 1}, log), "STDDS/ISMC/DS/SCT", received_at=T0)
    ip.handle(_ds({"SMS:e06:KLAX_ASDE-X_A": 2}, log), "STDDS/ISMC/DS/SCT", received_at=T0 + 120)
    ip._reset_for_tests()                                                     # restart: watermark re-seeded
    ip.handle(_ds({"SMS:e06:KLAX_ASDE-X_A": 3}, log), "STDDS/ISMC/DS/SCT", received_at=T0 + 240)
    rows = _rows("stdds_log")
    assert sorted((r["facility"], r["new_state"]) for r in rows) == [("KSAN_RVR", "FAILED"), ("KSNA_TDLS", "NORMAL")]


def test_tastatus_transitions():
    p = b'<?xml version="1.0"?><ns2:TAStatus xmlns:ns2="urn:x"><src>MLI</src><mode>normal</mode><errCode>0</errCode></ns2:TAStatus>'
    assert ip.handle(p, received_at=T0)
    assert {(r["facility"], r["field"], r["new_state"]) for r in _rows("stdds_tais")} == {
        ("MLI", "mode", "normal"), ("MLI", "errCode", "0")}


# -- judging the meters ---------------------------------------------------------------------------------------

STEADY = {"SMS:e06:KLAX_ASDE-X_A": "steady", "TAS:t1:SCT_STARS_A": "steady"}


def _run(pubs, roles=STEADY):
    state, changes = {}, []
    for counts in pubs:
        state, ch = ismc.judge_publication(state, counts, roles)
        for v in state.values():
            v.pop("advanced", None)
        changes.append(ch)
    return state, changes


def test_frozen_after_three_flat_publications_while_another_meter_advances():
    pubs = [{"SMS:e06:KLAX_ASDE-X_A": 100, "TAS:t1:SCT_STARS_A": 10}]
    pubs += [{"SMS:e06:KLAX_ASDE-X_A": 100, "TAS:t1:SCT_STARS_A": 10 + i} for i in range(1, 4)]
    state, changes = _run(pubs)
    assert state["SMS:e06:KLAX_ASDE-X_A"]["verdict"] == "frozen"
    assert changes[3] == {"SMS:e06:KLAX_ASDE-X_A": ("flowing", "frozen")}
    assert state["TAS:t1:SCT_STARS_A"]["verdict"] == "flowing"


def test_recovers_after_two_advancing_publications():
    pubs = [{"SMS:e06:KLAX_ASDE-X_A": 100, "TAS:t1:SCT_STARS_A": 10}]
    pubs += [{"SMS:e06:KLAX_ASDE-X_A": 100, "TAS:t1:SCT_STARS_A": 10 + i} for i in range(1, 4)]
    pubs += [{"SMS:e06:KLAX_ASDE-X_A": 101, "TAS:t1:SCT_STARS_A": 20},
             {"SMS:e06:KLAX_ASDE-X_A": 102, "TAS:t1:SCT_STARS_A": 21}]
    state, changes = _run(pubs)
    assert changes[4] == {} and changes[5] == {"SMS:e06:KLAX_ASDE-X_A": ("frozen", "flowing")}


def test_could_not_tell_never_freezes():
    # everything flat: the DS itself may be stale -> never frozen
    pubs = [{"SMS:e06:KLAX_ASDE-X_A": 100, "TAS:t1:SCT_STARS_A": 10}] * 5
    state, changes = _run(pubs)
    assert {v["verdict"] for v in state.values()} == {"could_not_tell"} and not any(changes)
    # a counter reset is unknown, not a stop
    state, changes = _run([{"SMS:e06:KLAX_ASDE-X_A": 100, "TAS:t1:SCT_STARS_A": 10},
                           {"SMS:e06:KLAX_ASDE-X_A": 3, "TAS:t1:SCT_STARS_A": 11}])
    assert state["SMS:e06:KLAX_ASDE-X_A"]["verdict"] == "could_not_tell"


def test_only_streams_that_normally_move_at_this_hour_are_judged():
    pubs = [{"SMS:e06:KLAX_ASDE-X_A": 100, "TAS:t1:SCT_STARS_A": 10}]
    pubs += [{"SMS:e06:KLAX_ASDE-X_A": 100, "TAS:t1:SCT_STARS_A": 10 + i} for i in range(1, 5)]
    state, changes = _run(pubs, roles={"TAS:t1:SCT_STARS_A": "steady", "SMS:e06:KLAX_ASDE-X_A": "sporadic"})
    assert state["SMS:e06:KLAX_ASDE-X_A"]["verdict"] == "not_judged" and not any(changes)


def test_stream_roles():
    assert ismc.stream_role(5, 5) == "unknown"
    assert ismc.stream_role(20, 0) == "dead"
    assert ismc.stream_role(20, 19) == "steady"
    assert ismc.stream_role(20, 12) == "traffic-following"
    assert ismc.stream_role(20, 3) == "sporadic"


def test_ds_store_learns_roles_and_records_frozen(monkeypatch):
    monkeypatch.setattr(ismc, "ROLE_MIN_PUBS", 3)
    a, b = "SMS:e06:KLAX_ASDE-X_A", "TAS:t1:SCT_STARS_A"
    t = T0
    for i in range(5):                                   # both advance: both learn "steady" at this hour
        ip.handle(_ds({a: 100 + i, b: 10 + i}), "STDDS/ISMC/DS/SCT", received_at=t)
        t += 120
    for i in range(3):                                   # a stops, b keeps moving
        ip.handle(_ds({a: 104, b: 20 + i}), "STDDS/ISMC/DS/SCT", received_at=t)
        t += 120
    rows = _rows("stdds_flow")
    assert [(r["facility"], r["system"], r["field"], r["new_state"]) for r in rows] == [("KLAX", "SMS", a, "frozen")]


# -- the national signal --------------------------------------------------------------------------------------

def test_six_facilities_failed_in_fifteen_minutes():
    ev = [(T0 + i * 60, f, "FAILED") for i, f in enumerate(["KVNY", "KSAN", "KSNA", "KLAX", "KBUR"])]
    assert ismc.failed_facilities_signal(ev, T0 + 600) is None
    ev.append((T0 + 400, "KONT", "FAILED"))
    sig = ismc.failed_facilities_signal(ev, T0 + 600)
    assert sig["count"] == 6 and "KONT" in sig["facilities"]
    assert ismc.failed_facilities_signal(ev, T0 + 600 + ismc.FAILED_WINDOW_S) is None     # window passed
    ev2 = ev + [(T0 + 500, "KONT", "NORMAL")]
    assert ismc.failed_facilities_signal(ev2, T0 + 600)["count"] == 6


def test_recent_link_events_feed_the_signal():
    for i, (link, fac) in enumerate([("KVNY_TDLS", "SCT"), ("KSAN_RVR", "SCT"), ("KSNA_TDLS", "SCT"),
                                     ("KLAX_RVR", "SCT"), ("KBUR_TDLS", "SCT"), ("KONT_RVR", "SCT")]):
        ip.handle(_ls(link=link, fac=fac, t=f"2026-12-10T00:2{i}:00Z"), received_at=T0 + i)
    ev = ip.recent_link_events(T0 - 1)
    sig = ismc.failed_facilities_signal(ev, ismc.iso_epoch("2026-12-10T00:30:00Z"))
    assert sig is not None and sig["count"] == 6


# -- the handler ----------------------------------------------------------------------------------------------

def test_stdds_handler_routes_ismc_first(monkeypatch):
    from ingest.parsers import smes_parser as sp
    called = []
    monkeypatch.setattr(sp, "parse_smes_message", lambda p: called.append(p) or [])
    assert sc._handle_stdds_message(_stars(), {"destination": "STDDS/ISMC/TS"}) is True
    assert called == []
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM stdds_ismc_links").fetchone()[0] == 2


def test_a_store_error_never_raises(monkeypatch):
    monkeypatch.setattr(ip, "store_service_status", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert ip.handle(_stars(), received_at=T0) is False
