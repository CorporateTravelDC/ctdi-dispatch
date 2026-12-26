"""common.cause_check: METAR and TAF reading and the cause verdicts (operator 2026-12-26). Placeholder station QQAA."""
import calendar

from common import cause_check as cc

STORM = "QQAA 131551Z 31018G29KT 1 1/2SM -TSRA BR BKN008 OVC020CB 12/10 A2990 RMK AO2"
CLEAR = "QQAA 131551Z 18005KT 10SM FEW250 12/01 A3010"
TAF = ("TAF QQAA 131120Z 1312/1418 22010KT P6SM SCT050 TEMPO 1314/1318 3SM TSRA BKN015CB "
       "FM131900 30015G28KT P6SM BKN040 FM140200 32008KT P6SM SKC=")


def _t(d, h):
    return calendar.timegm((2026, 11, d, h, 0, 0))


def test_parse_metar_fields():
    o = cc.parse_metar(STORM)
    assert (o.wind_kt, o.gust_kt, o.vis_sm, o.ceiling_ft, o.cb) == (18, 29, 1.5, 800, True)
    assert {"TS", "RA", "BR"} <= o.wx
    c = cc.parse_metar(CLEAR)
    assert c.vis_sm == 10.0 and c.ceiling_ft is None and not c.wx
    assert cc.parse_metar("") is None


def test_visibility_forms():
    assert cc._vis("M1/4SM") == 0.25 and cc._vis("P6SM") == 6.0 and cc._vis("XSM") is None


def test_taf_periods_and_conditions_at():
    ps = cc.parse_taf(TAF, _t(13, 11) + 1200)
    prevailing = [p for p in ps if not p.tempo]
    assert [p.start for p in prevailing] == [_t(13, 12), _t(13, 19), _t(14, 2)]
    assert prevailing[0].end == _t(13, 19)
    at15 = cc.conditions_at(ps, _t(13, 15))
    assert len(at15) == 2 and any(o.cb for o in at15)              # prevailing + TEMPO thunderstorms
    at20 = cc.conditions_at(ps, _t(13, 20))
    assert len(at20) == 1 and at20[0].gust_kt == 28


def test_cause_classes_do_not_read_ground_stop_as_hail():
    assert cc.cause_classes("GS") == set()
    assert cc.cause_classes("RA/LOW CIGS") == {"rain", "ceiling"}


def test_verdicts():
    storm, clear = cc.parse_metar(STORM), cc.parse_metar(CLEAR)
    assert cc.verdict("TSTMS", [storm], []) == "supported"
    assert cc.verdict("LOW CIGS", [clear], []) == "unsupported"
    assert cc.verdict("WIND", [clear], [storm]) == "supported"     # the TAF for the planned time bears it out
    assert cc.verdict("VOLUME", [clear], []) == "not_weather"
    assert cc.verdict("", [clear], []) == "no_cause"
    assert cc.verdict("TSTMS", [], []) == "unknown"
    assert cc.verdict("WX", [storm], []) == "supported"
