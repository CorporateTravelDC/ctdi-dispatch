"""Ground delay program blankets ("CDM DELAY ADJUSTMENT", operator 2026-12-24): the parser, the signals, the push at a
push airport only, the resolved notice when the period ends, and the push kind. Facility and airport ids are public
FAA identifiers; advisory numbers, totals and times are made up."""
from __future__ import annotations

import datetime as dt

from common import nas_disruption as nd
from common import nas_infra
from common import tmi_adjust

T = dt.datetime(2026, 11, 17, 18, 25, tzinfo=dt.timezone.utc).timestamp()   # 13:25 ET: outside the quiet windows

TITLE = "ATCSCC ADVZY 901 QAA/QZZ 11/17/2026 CDM DELAY ADJUSTMENT"
BODY = """CTL ELEMENT: QAA
ELEMENT TYPE: APT
ADL TIME: 1750Z
DELAY ADJUSTMENT PERIOD: 17/1900Z - 17/2129Z
CUMULATIVE PROGRAM PERIOD: 17/1500Z - 18/0259Z
DEP SCOPE: 1200
CANADIAN DEP ARPTS INCLUDED:  NONE
PREVIOUS TOTAL, MAXIMUM, AVERAGE DELAYS: 1000 / 150 / 60
NEW TOTAL, MAXIMUM, AVERAGE DELAYS: 1500 / 175 / 85
IMPACTING CONDITION: WEATHER / SNOW-ICE
COMMENTS: DELAY ADJUSTMENT IMPLEMENTED TO BRING VOLUME CLOSER TO
 THE ARRIVAL RATE.
171755-172159
26/11/17 17:55 FIXTURE"""


def _init():
    from common import db
    db.init_db_all() if hasattr(db, "init_db_all") else db.init_db()


def test_parse_reads_the_blanket_and_the_period():
    a = tmi_adjust.parse(TITLE, BODY, T)
    assert a["element"] == "QAA" and a["centre"] == "QZZ" and a["advisory"] == "901"
    assert a["blanket_min"] == 25 and a["max_delta"] == 25
    assert a["previous"] == {"total": 1000, "max": 150, "avg": 60} and a["new"]["avg"] == 85
    assert dt.datetime.fromtimestamp(a["period_start"], dt.timezone.utc).strftime("%d %H%M") == "17 1900"
    assert dt.datetime.fromtimestamp(a["period_end"], dt.timezone.utc).strftime("%d %H%M") == "17 2129"
    assert a["condition"] == "WEATHER / SNOW-ICE" and a["dep_scope"] == "1200"
    assert a["comments"].startswith("DELAY ADJUSTMENT IMPLEMENTED") and "ARRIVAL RATE." in a["comments"]


def test_other_advisories_and_garbage_are_skipped_without_raising():
    assert tmi_adjust.parse("ATCSCC ADVZY 902 QAA/QZZ 11/17/2026 CDM GROUND DELAY PROGRAM", BODY, T) is None
    assert tmi_adjust.parse(TITLE, None, T)["element"] == "QAA"          # the title still names the element
    assert tmi_adjust.parse(None, None, T) is None
    assert tmi_adjust.parse("CDM DELAY ADJUSTMENT", "nothing here", T) is None


def test_a_period_across_the_month_end_resolves_to_the_next_month():
    late = dt.datetime(2026, 11, 30, 23, 50, tzinfo=dt.timezone.utc).timestamp()
    body = BODY.replace("17/1900Z - 17/2129Z", "01/0100Z - 01/0329Z")
    a = tmi_adjust.parse(TITLE, body, late)
    assert dt.datetime.fromtimestamp(a["period_start"], dt.timezone.utc).strftime("%m-%d %H%M") == "12-01 0100"


def test_signals_never_escalate_and_the_end_comes_after_the_period():
    rows = [{"advisory_number": "0901", "advisory_key": "0901|fixture", "title": TITLE, "body": BODY, "received_at": T}]
    s = nd.delay_adjustment_signals(rows, T)
    assert [(x.trigger, x.level) for x in s] == [("gdp_delay_adjustment", None)]
    assert s[0].detail["blanket_min"] == 25 and s[0].detail["airports"] == ["QAA"]
    after = nd.delay_adjustment_signals(rows, T + 4 * 3600)
    assert [x.trigger for x in after] == ["gdp_delay_adjustment", "gdp_delay_adjustment_end"]


def test_summary_fits_a_push():
    line = tmi_adjust.summary(tmi_adjust.parse(TITLE, BODY, T), nd.fmt_utc_et)
    assert len(line) <= 200 and "+25 min" in line and "60->85" in line and "ET" in line


def test_run_pushes_nationwide_once_each_then_resolves(monkeypatch, tmp_path):
    _init()
    from common import db, reconcile_alert as ra
    sent = []
    monkeypatch.setenv("RECONCILE_ALERT_STATE", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(ra, "SENDER", lambda n: sent.append(n) or True, raising=False)
    monkeypatch.setattr(db, "get_watchlist_entries", lambda *a, **k: [])
    monkeypatch.setattr(nas_infra, "read_gs_report", lambda: None)
    monkeypatch.setattr(nas_infra, "read_failover", lambda: False)
    monkeypatch.setattr(nas_infra, "read_load_tier", lambda: 0)
    monkeypatch.setattr(nas_infra, "_send", lambda *a, **k: True)
    monkeypatch.setattr(ra, "in_quiet_window", lambda now: False)
    from common import flow_alerts, platform_sentinels as ps
    monkeypatch.setattr(ps, "write_report", lambda *a, **k: None)      # never the live report file
    monkeypatch.setattr(flow_alerts, "SENDER", lambda n: True)
    nas_infra.store_advisory("0901", "QZZ", TITLE, BODY, T - 60)
    nas_infra.store_advisory("0903", "QZY", TITLE.replace("901 QAA/QZZ", "903 QBB/QZY"),
                             BODY.replace("CTL ELEMENT: QAA", "CTL ELEMENT: QBB"), T - 60)
    nas_infra.run(now=T)
    tmi = [n for n in sent if n["kind"] == nas_infra.TMI_PUSH_KIND]
    # operator 2026-12-24: nationwide by default, so both airports push, each once, each with its blanket
    assert len(tmi) == 2 and {"QAA", "QBB"} <= {w for n in tmi for w in ("QAA", "QBB") if w in n["message"]}
    assert all("+25 min" in n["message"] for n in tmi)
    nas_infra.run(now=T + 600)
    assert len([n for n in sent if n["kind"] == nas_infra.TMI_PUSH_KIND]) == 2               # once per advisory
    nas_infra.run(now=T + 4 * 3600)
    ends = [n for n in sent if n["kind"] == nas_infra.TMI_END_KIND and "QAA" in n["title"]]
    assert ends and all(n.get("topic") == "tfms-alerts" and n.get("vertical") == "nas" for n in tmi + ends)
    with db.conn() as c:
        n = c.execute("SELECT COUNT(*) FROM nas_disruption_signals WHERE trigger = 'gdp_delay_adjustment'").fetchone()[0]
    assert n == 2                                                   # both recorded for the map, both pushed


def test_a_push_list_narrows_the_nationwide_default(monkeypatch):
    from common import db
    monkeypatch.setenv("NAS_TMI_PUSH_AIRPORTS", "QAA")
    monkeypatch.setattr(db, "get_watchlist_entries", lambda *a, **k: [])
    assert nas_infra._tmi_push_airports() == {"QAA"}
    monkeypatch.setenv("NAS_TMI_PUSH_AIRPORTS", "ALL")
    assert nas_infra._tmi_push_airports() is None
    monkeypatch.delenv("NAS_TMI_PUSH_AIRPORTS", raising=False)
    assert nas_infra._tmi_push_airports() is None                    # unset = nationwide


def test_push_kind_registered():
    from common import push_policy_registry as reg
    assert reg.resolve("nas", nas_infra.TMI_PUSH_KIND) is not None          # 12-24: on the TFMS flow alerts
    assert reg.resolve("nas", nas_infra.TMI_END_KIND) is not None
    assert reg.resolve("nas", nas_infra.TMI_HIGH_KIND) is not None
    assert reg.resolve("platform_ops", nas_infra.TMI_PUSH_KIND) is None
