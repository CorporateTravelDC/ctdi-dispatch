"""tests/ingest/test_itws_recorded_products.py -- 2026-11-27 (docs/SWIM_PARSER_SPEC.md, ITWS).

Forecast Accuracy, Configured Alerts, Precipitation 5nm and Wind Profile are now decoded and recorded.
Every message here is SYNTHETIC: the structure follows the census's redacted samples (element names only),
and every value is invented. Writes go to the per-test SQLite file from tests/conftest.py.
"""
from __future__ import annotations

import json

import pytest

from common import db
from ingest import census
from ingest.parsers import itws_parser as ip

GEN = 1795700000          # 2026-11-26T13:33:20Z
GEN_ISO = "2026-11-26T13:33:20Z"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch, tmp_path):
    monkeypatch.setattr(ip, "_DEBUG_SAMPLE_DIR", str(tmp_path / "itws"))
    monkeypatch.setattr(ip, "_PRODUCT_SAMPLE_DIR", str(tmp_path / "itws_prod"))
    monkeypatch.setattr(ip, "_PARSE_FAILURE_DIR", str(tmp_path / "itws_fail"))
    census._reset_for_tests()
    db.init_db_v6()                                      # itws_alerts
    with db.conn() as c:
        db._itws_products_ddl(c)
    yield
    census._reset_for_tests()


def msg(name: str, body: str, airport: str = "DCA", gen: int = GEN, packet: tuple[int, int] = (1, 1)) -> bytes:
    return f"""<itws_msg>
<packet_header><packet_header_msgno>7</packet_header_msgno><packet_header_product>1</packet_header_product>
<packet_header_packet_index>{packet[0]}</packet_header_packet_index>
<packet_header_packets_in_msg>{packet[1]}</packet_header_packets_in_msg><packet_header_packetsize>1</packet_header_packetsize></packet_header>
<product_header><product_header_msg_id><product_msg_id>9</product_msg_id><product_msg_name>{name}</product_msg_name></product_header_msg_id>
<product_header_itws_sites>XYZ</product_header_itws_sites><product_header_airports>{airport}</product_header_airports>
<product_header_generation_time_seconds gregorian="x">{gen}</product_header_generation_time_seconds>
<product_header_expiration_time_seconds gregorian="x">{gen + 360}</product_header_expiration_time_seconds>
</product_header>{body}</itws_msg>""".encode()


def fca(sa30: float = 0.81) -> bytes:
    vals = {"fca_sa30": sa30, "fca_sa60": 0.7, "fca_sr30": 0.6, "fca_sr60": 0.5,
            "fca_wa30": 0.4, "fca_wa60": 0.3, "fca_wr30": 0.2, "fca_wr60": 0.1}
    return msg("Forecast Accuracy Product",
               "<forecast_accuracy>" + "".join(f"<{k}>{v}</{k}>" for k, v in vals.items()) + "</forecast_accuracy>")


def ca(regions: list[tuple[str, str, float]], wind: float = 10, llwas_impaired: int = 0) -> bytes:
    ras = "".join(f"""<ca_rwy_alert count="{i + 1}"><ca_ra_region_id>{r}</ca_ra_region_id><ca_ra_type>{t}</ca_ra_type>
<ca_ra_value unit="knots">{v}</ca_ra_value><ca_ra_first_loc>A1</ca_ra_first_loc><ca_ra_last_loc>A2</ca_ra_last_loc>
<ca_ra_llwas_wind_dir unit="degrees">200</ca_ra_llwas_wind_dir><ca_ra_llwas_wind_speed unit="knots">{wind}</ca_ra_llwas_wind_speed>
<ca_ra_num_rbdt_ids>0</ca_ra_num_rbdt_ids></ca_rwy_alert>""" for i, (r, t, v) in enumerate(regions))
    return msg("Configured Alerts Product", f"""<configured_alert>
<ca_seconds unit="epoch_time" gregorian="x">{GEN}</ca_seconds><ca_rwy_name>CONFIG1</ca_rwy_name>
<ca_aw_wind_dir unit="degrees">210</ca_aw_wind_dir><ca_aw_wind_speed unit="knots">{wind}</ca_aw_wind_speed>
<ca_aw_gust_speed unit="knots">0</ca_aw_gust_speed><ca_radar_impaired>0</ca_radar_impaired>
<ca_llwas_impaired>{llwas_impaired}</ca_llwas_impaired><ca_num_rwys>{len(regions)}</ca_num_rwys>
<ca_rwy_valid_seconds unit="epoch_time" gregorian="x">{GEN + 60}</ca_rwy_valid_seconds>{ras}</configured_alert>""")


def rle_grid(rows: int, cols: int, centre_level: int = 0, background: int = 1, bad: int = 9) -> str:
    """A rows x cols grid: one bad-value cell first, `background` elsewhere, `centre_level` at the centre."""
    cells = [background] * (rows * cols)
    cells[0] = bad
    cells[(rows // 2) * cols + cols // 2] = centre_level or background
    out, prev, n = [], cells[0], 0
    for c in cells:
        if c == prev:
            n += 1
        else:
            out.append(f"{prev},{n}"); prev, n = c, 1
    out.append(f"{prev},{n}")
    return " ".join(out)


def precip(encoded: str, rows: int = 75, cols: int = 75, gen: int = GEN, packet=(1, 1),
           scheme: str = "Simple Run-Length Encoding") -> bytes:
    return msg("Precipitation 5nm Product", f"""<precip><prcp_dx unit="meters">250</prcp_dx><prcp_dy unit="meters">250</prcp_dy>
<prcp_nrows>{rows}</prcp_nrows><prcp_ncols>{cols}</prcp_ncols><prcp_nlevels>1</prcp_nlevels>
<prcp_bad_value>9</prcp_bad_value><prcp_no_coverage>15</prcp_no_coverage>
<prcp_nws_levels><prcp_grid_max_x>{cols}</prcp_grid_max_x><prcp_grid_max_y>{rows}</prcp_grid_max_y>
<prcp_grid_compression_encoding_scheme>{scheme}</prcp_grid_compression_encoding_scheme>
<prcp_grid_compressed>{encoded}</prcp_grid_compressed><prcp_grid_max_precip_level>2</prcp_grid_max_precip_level>
</prcp_nws_levels></precip>""", gen=gen, packet=packet)


def wind(speed: float = 20, gen: int = GEN) -> bytes:
    profs = "".join(f"""<tw_profile count="{i + 1}"><twpro_loc_name>L{i}</twpro_loc_name><twpro_sd_row>{i}</twpro_sd_row>
<twpro_sd_col>{i}</twpro_sd_col><twpro_num_altitudes>2</twpro_num_altitudes>
<tw_profile_line count="1"><twln_altitude unit="ft">1000</twln_altitude><twln_direction unit="degrees">250</twln_direction>
<twln_speed unit="knots">{speed}</twln_speed><twln_quality>GOOD</twln_quality></tw_profile_line>
<tw_profile_line count="2"><twln_altitude unit="ft">3000</twln_altitude><twln_direction unit="degrees">260</twln_direction>
<twln_speed unit="knots">{speed + i}</twln_speed><twln_quality>VALID</twln_quality></tw_profile_line></tw_profile>""" for i in range(2))
    return msg("Wind Profile Product", f"<wind_profile><tw_user_name>U</tw_user_name><tw_num_profiles>2</tw_num_profiles>{profs}</wind_profile>", gen=gen)


def run(xml: bytes) -> list[dict]:
    alerts = ip.parse_itws_message(xml)
    ip.write_itws_alerts(alerts)
    return alerts


def rows(sql: str, *args) -> list[dict]:
    with db.conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


# ── dispatch ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["Forecast Accuracy Product", "Configured Alerts Product",
                                  "Precipitation 5nm Product", "Wind Profile Product"])
def test_the_four_products_are_handled_not_dropped(name):
    assert name in ip._RECORDING_HANDLERS and name not in ip._KNOWN_UNHANDLED_PRODUCTS
    assert name not in ip._PRODUCT_HANDLERS


def test_census_counts_them_as_handled(monkeypatch):
    seen = []
    monkeypatch.setattr(ip._census, "record", lambda feed, t, handled, sample=None: seen.append((t, handled)))
    ip.parse_itws_message(fca())
    assert seen == [("Forecast Accuracy Product", True)]


def test_a_non_dc_airport_is_parsed_but_not_pushed():
    """SUPERSEDED 2026-12-24 (operator: nationwide parsers). Was: a non-DC site is ignored. Now every site is
    parsed and stored; a national site is never pushed (itws_alerts_for)."""
    out = ip.parse_itws_message(msg("Forecast Accuracy Product", "<forecast_accuracy/>", airport="QDD"))
    assert out and out[0]["airport"] == "KQDD"
    assert ip.itws_alerts_for("KQDD") is False


def test_records_stay_out_of_raw_json():
    a = ip.parse_itws_message(fca())[0]
    assert "records" in a and "records" not in json.loads(a["raw_json"])


# ── Forecast Accuracy ─────────────────────────────────────────────────────────

def test_forecast_accuracy_is_one_row_per_generation_and_a_repeat_is_ignored():
    run(fca(0.81)); run(fca(0.99))                       # the same generation re-delivered
    got = rows("SELECT * FROM itws_forecast_accuracy")
    assert len(got) == 1 and got[0]["generation_time"] == GEN_ISO and got[0]["sa30"] == 0.81
    assert got[0]["wr60"] == 0.1
    s = rows("SELECT severity, detail FROM itws_alerts WHERE product_type='Forecast Accuracy Product'")[0]
    assert s["severity"] == 0 and "sa30=" in s["detail"] and "wr60=0.1" in s["detail"]


# ── Configured Alerts ─────────────────────────────────────────────────────────

def test_quiet_regions_are_recorded_with_no_alert_and_severity_0():
    a = run(ca([("R1", "", 0), ("R2", "", 0)], llwas_impaired=1))[0]
    assert a["severity"] == 0 and "No runway alerts in 2 region(s)" in a["detail"] and "LLWAS impaired" in a["detail"]
    got = rows("SELECT region_id, alert_type, llwas_impaired, alert_time FROM itws_runway_alerts ORDER BY region_id")
    assert [r["region_id"] for r in got] == ["R1", "R2"]
    assert all(r["alert_type"] is None and r["llwas_impaired"] == 1 and r["alert_time"] == GEN_ISO for r in got)


def test_an_active_alert_is_severity_3_never_a_push(monkeypatch):
    fired = []
    monkeypatch.setattr(ip, "_fire_ntfy_dual", lambda *a, **k: fired.append(a))
    alerts = run(ca([("R1", "WSA", 25), ("R2", "", 0)]))
    ip.check_itws_alerts(alerts)
    assert alerts[0]["severity"] == 3 and "R1 WSA" in alerts[0]["detail"]
    assert fired == []                                   # below ITWS_ALERT_SEVERITY: the ATIS products push
    r1 = rows("SELECT alert_type, value_kt FROM itws_runway_alerts WHERE region_id='R1'")[0]
    assert r1 == {"alert_type": "WSA", "value_kt": 25.0}


def test_runway_alerts_are_written_on_change_not_on_every_wind_tick():
    run(ca([("R1", "", 0)], wind=10))
    first = rows("SELECT wind_kt, changed_at FROM itws_runway_alerts")[0]
    run(ca([("R1", "", 0)], wind=14))                    # only the wind moved: no write inside the heartbeat
    assert rows("SELECT wind_kt FROM itws_runway_alerts")[0]["wind_kt"] == first["wind_kt"]
    run(ca([("R1", "MBA", 30)], wind=14))                # an alert appears: written at once
    got = rows("SELECT alert_type, wind_kt FROM itws_runway_alerts")[0]
    assert got == {"alert_type": "MBA", "wind_kt": 14.0}


# ── Precipitation 5nm ─────────────────────────────────────────────────────────

def test_rle_decode_counts_levels_and_excludes_bad_and_no_coverage():
    c = ip._decode_rle_counts("0,2 9,1 15,1", 2, 2, 250, 250)
    assert c["whole"] == {0: 2, 9: 1, 15: 1}


def test_rle_that_does_not_cover_the_grid_is_rejected():
    assert ip._decode_rle_counts("1,3", 2, 2, 250, 250) is None
    assert ip._decode_rle_counts("1,5", 2, 2, 250, 250) is None
    assert ip._decode_rle_counts("1;4", 2, 2, 250, 250) is None


def test_precip_summary_and_near_field():
    a = run(precip(rle_grid(75, 75, centre_level=5)))[0]
    assert a["severity"] == 3                            # level 5 within 2.5 nm of the centre
    assert "max NWS level 5 (within 2.5 nm: 5)" in a["detail"] and "1 without usable data" in a["detail"]
    h = rows("SELECT * FROM itws_wx_hourly")[0]
    assert h["hour_start"] == "2026-11-26T13:00:00Z" and h["max_level"] == 5 and h["near_max_level"] == 5
    assert h["max_heavy_cells"] == 1 and h["samples"] == 1


def test_light_precip_is_severity_0():
    a = run(precip(rle_grid(75, 75, background=1)))[0]
    assert a["severity"] == 0 and "max NWS level 1" in a["detail"]


def test_hourly_counts_a_generation_once_and_keeps_the_maximum():
    run(precip(rle_grid(75, 75, centre_level=4), packet=(1, 2)))
    run(precip(rle_grid(75, 75, centre_level=4), packet=(2, 2)))      # second packet, same generation
    run(precip(rle_grid(75, 75, centre_level=2), gen=GEN + 300))       # a later, weaker generation
    h = rows("SELECT max_level, samples, last_generation FROM itws_wx_hourly")
    assert h == [{"max_level": 4, "samples": 2, "last_generation": "2026-11-26T13:38:20Z"}]


def test_the_grid_is_never_stored():
    enc = rle_grid(75, 75, centre_level=3)
    run(precip(enc))
    with db.conn() as c:
        for t in ("itws_wx_hourly", "itws_alerts"):
            for r in c.execute(f"SELECT * FROM {t}").fetchall():
                assert enc not in json.dumps(dict(r))


def test_an_unknown_encoding_is_not_decoded_but_is_handled():
    a = run(precip("whatever", scheme="Fancy Encoding"))[0]
    assert a["severity"] == 0 and "unsupported encoding" in a["detail"]
    assert rows("SELECT count(*) AS n FROM itws_wx_hourly")[0]["n"] == 0


# ── Wind Profile ──────────────────────────────────────────────────────────────

def test_wind_profiles_latest_per_location_and_written_on_change():
    a = run(wind(20))[0]
    assert a["severity"] == 0 and "2 location(s)" in a["detail"] and "strongest 21 kt at 3000 ft" in a["detail"]
    got = rows("SELECT location, levels_json, changed_at FROM itws_wind_profiles ORDER BY location")
    assert [r["location"] for r in got] == ["L0", "L1"]
    assert json.loads(got[0]["levels_json"])[0] == {"alt_ft": 1000.0, "dir_deg": 250.0, "kt": 20.0, "quality": "GOOD"}
    run(wind(20, gen=GEN + 300))                         # same levels, new generation: heartbeat only
    assert rows("SELECT generation_time FROM itws_wind_profiles WHERE location='L0'")[0]["generation_time"] == GEN_ISO
    run(wind(35, gen=GEN + 600))                         # levels changed: written
    assert json.loads(rows("SELECT levels_json FROM itws_wind_profiles WHERE location='L0'")[0]["levels_json"])[0]["kt"] == 35.0


def test_epoch_conversion_is_utc_and_tolerates_junk():
    assert ip._epoch_iso(str(GEN)) == GEN_ISO
    assert ip._epoch_iso("nope") is None and ip._epoch_iso(None) is None
