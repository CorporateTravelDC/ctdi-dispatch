"""tests/ingest/test_itws_tracon_maps_20261226.py -- 2026-12-26 (operator: SWIM message types not parsed yet,
"including tornadoes, gust fronts, and a few others").

Tornado Detections, Gust Front TRACON Map, Microburst TRACON Map, Precipitation TRACON / Long Range / AP Indicated,
Forecast Image and Forecast Contour. Every message is SYNTHETIC: the element names follow the census samples of
12-25/26, every value is invented, and the site and radar codes are placeholders. Writes go to the per-test SQLite
file from tests/conftest.py.
"""
from __future__ import annotations

import json

import pytest

from common import db
from ingest import census
from ingest.parsers import itws_parser as ip

GEN = 1798322971
GEN_ISO = "2026-12-26T22:09:31Z"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch, tmp_path):
    monkeypatch.setattr(ip, "_DEBUG_SAMPLE_DIR", str(tmp_path / "itws"))
    monkeypatch.setattr(ip, "_PRODUCT_SAMPLE_DIR", str(tmp_path / "itws_prod"))
    monkeypatch.setattr(ip, "_PARSE_FAILURE_DIR", str(tmp_path / "itws_fail"))
    census._reset_for_tests()
    db.init_db_v6()
    with db.conn() as c:
        db._itws_products_ddl(c)
    yield
    census._reset_for_tests()


def msg(name: str, body: str, airports: str = "000", site: str = "XYZ", gen: int = GEN) -> bytes:
    return f"""<itws_msg>
<packet_header><packet_header_msgno>7</packet_header_msgno><packet_header_product>72</packet_header_product>
<packet_header_packet_index>1</packet_header_packet_index><packet_header_packets_in_msg>1</packet_header_packets_in_msg>
<packet_header_packetsize>1</packet_header_packetsize></packet_header>
<product_header><product_header_msg_id><product_msg_id>9</product_msg_id><product_msg_name>{name}</product_msg_name></product_header_msg_id>
<product_header_itws_sites>{site}</product_header_itws_sites><product_header_airports>{airports}</product_header_airports>
<product_header_generation_time_seconds gregorian="x">{gen}</product_header_generation_time_seconds>
<product_header_expiration_time_seconds gregorian="x">{gen + 900}</product_header_expiration_time_seconds>
</product_header>{body}</itws_msg>""".encode()


def one(xml: bytes) -> dict:
    out = ip.parse_itws_message(xml)
    assert len(out) == 1
    return out[0]


# ── site key ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_site_key_uses_the_itws_site_when_airports_is_zero():
    assert ip._site_key("000", "XYZ") == "KXYZ"
    assert ip._site_key("000", "XY9") == "XY9"          # a TRACON-shaped id is never given a K
    assert ip._site_key("XYZ", "ABC") == "KXYZ"         # the airports field wins when it names one
    assert ip._site_key("XY9", "ABC") == "XY9"
    assert ip._site_key("QXYZ", "") == "QXYZ"
    assert ip._site_key("000", "") is None
    assert ip._site_key(None, None) is None
    alpha_tracon = sorted(ip._ALPHA_TRACON_IDS)[0]
    assert ip._site_key("000", alpha_tracon) == alpha_tracon


def test_every_product_seen_in_the_census_is_now_handled():
    for name in ("Tornado Detections Product", "Gust Front TRACON Map Product", "Microburst TRACON Map Product",
                 "Precipitation TRACON Product", "Precipitation Long Range Product",
                 "AP Indicated Precipitation Product", "Forecast Image Product", "Forecast Contour Product"):
        assert name in ip._RECORDING_HANDLERS, name
        assert name not in ip._KNOWN_UNHANDLED_PRODUCTS
    assert not ip._KNOWN_UNHANDLED_PRODUCTS


# ── tornado detections ─────────────────────────────────────────────────────────────────────────────────────────

TORNADO_QUIET = """<tornado_det><trn_ntornadoes>0</trn_ntornadoes><trn_dets_present>0</trn_dets_present>
<trn_tvs_seconds unit="epoch_time">1798322855</trn_tvs_seconds></tornado_det>"""

TORNADO_ONE = """<tornado_det><trn_ntornadoes>1</trn_ntornadoes><trn_dets_present>1</trn_dets_present>
<trn_tvs_seconds unit="epoch_time">1798322855</trn_tvs_seconds>
<trn_detection count="1"><trn_x unit="meters">1000</trn_x><trn_y unit="meters">2000</trn_y></trn_detection>
</tornado_det>"""


def test_tornado_detections_quiet_is_a_summary_only():
    a = one(msg("Tornado Detections Product", TORNADO_QUIET))
    assert a["airport"] == "KXYZ"
    assert a["severity"] == 0
    assert "none" in a["detail"]
    assert not a.get("records")


def test_tornado_detection_is_recorded_as_sent_and_sampled(tmp_path):
    xml = msg("Tornado Detections Product", TORNADO_ONE, site="XY9")
    a = one(xml)
    assert a["airport"] == "XY9"
    assert a["severity"] == 3                             # recorded; the Tornado Alert product stays the push path
    rows = a["records"]["detections"]
    assert "keep_sample" not in a["records"]
    assert len(rows) == 1 and rows[0]["product"] == "tornado"
    assert json.loads(rows[0]["fields_json"]) == {"trn_x": "1000", "trn_y": "2000"}
    assert list((tmp_path / "itws_prod").glob("*with_detections*"))


# ── gust front map ─────────────────────────────────────────────────────────────────────────────────────────────

def gust(dets: list[tuple[int, float, float]]) -> str:
    d = "".join(f"""<gft_detection count="{i + 1}"><gft_det_id>{i}</gft_det_id>
<gft_det_ws_hazard unit="knots">{kt}</gft_det_ws_hazard><gft_det_num_segs>1</gft_det_num_segs>
<gft_det_num_seg_points>2</gft_det_num_seg_points><gft_det_num_forecasts>2</gft_det_num_forecasts>
<gft_segment_points count="1"><gft_seg_first_point_x unit="meters">{x}</gft_seg_first_point_x>
<gft_seg_first_point_y unit="meters">{y}</gft_seg_first_point_y>
<gft_seg_offset_point_x unit="meters">10</gft_seg_offset_point_x><gft_seg_offset_point_y unit="meters">-10</gft_seg_offset_point_y>
</gft_segment_points></gft_detection>""" for i, (kt, x, y) in enumerate(dets))
    return f"""<gft_map><gft_latitude unit="degrees">10000000</gft_latitude><gft_longitude unit="degrees">-20000000</gft_longitude>
<gft_rotation unit="degrees">6000</gft_rotation><gft_num_radars>1</gft_num_radars>
<gft_radar count="1"><gft_rdr_id>XYZ</gft_rdr_id><gft_rdr_base_seconds unit="epoch_time">{GEN}</gft_rdr_base_seconds>
<gft_rdr_num_detections>{len(dets)}</gft_rdr_num_detections>{d}</gft_radar></gft_map>"""


def test_gust_front_quiet_and_with_detections():
    q = one(msg("Gust Front TRACON Map Product", gust([])))
    assert q["severity"] == 0 and "none (XYZ)" in q["detail"]
    a = one(msg("Gust Front TRACON Map Product", gust([(25, 3000, 4000), (15, -18520, 0)])))
    assert a["severity"] == 3
    rows = a["records"]["detections"]
    assert [r["value_kt"] for r in rows] == [25, 15]
    assert [r["range_nm"] for r in rows] == [2.7, 10.0]   # 5,000 m and 18,520 m from the map origin
    assert "wind shift up to 25 kt" in a["detail"] and "nearest 2.7 nm" in a["detail"]
    f = json.loads(rows[0]["fields_json"])
    assert (f["origin_lat"], f["origin_lon"]) == (10.0, -20.0)


# ── microburst map ─────────────────────────────────────────────────────────────────────────────────────────────

def microburst(det: bool, second_down: bool = False) -> str:
    d = """<mbt_detection count="1"><mbt_det_x1 unit="meters">1852</mbt_det_x1><mbt_det_y1 unit="meters">0</mbt_det_y1>
<mbt_det_x2 unit="meters">1852</mbt_det_x2><mbt_det_y2 unit="meters">0</mbt_det_y2><mbt_det_radius unit="meters">1850</mbt_det_radius>
<mbt_det_max_velocity_loss unit="knots">30</mbt_det_max_velocity_loss></mbt_detection>""" if det else ""
    r2 = f"""<mbt_radar count="2"><mbt_radar_id>ABC</mbt_radar_id><mbt_radar_available>{0 if second_down else 1}</mbt_radar_available>
<mbt_num_detections>0</mbt_num_detections><mbt_num_predictions>0</mbt_num_predictions></mbt_radar>"""
    return f"""<mbt_map><mbt_latitude>10000000</mbt_latitude><mbt_longitude>-20000000</mbt_longitude><mbt_num_radars>2</mbt_num_radars>
<mbt_radar count="1"><mbt_radar_id>XYZ</mbt_radar_id><mbt_radar_available>1</mbt_radar_available>
<mbt_num_detections>{1 if det else 0}</mbt_num_detections>{d}<mbt_num_predictions>0</mbt_num_predictions></mbt_radar>{r2}</mbt_map>"""


def test_microburst_map_names_a_radar_that_is_down():
    a = one(msg("Microburst TRACON Map Product", microburst(False, second_down=True)))
    assert a["severity"] == 0
    assert "radar down: ABC" in a["detail"]


def test_microburst_detection_is_recorded():
    a = one(msg("Microburst TRACON Map Product", microburst(True)))
    assert a["severity"] == 3
    (r,) = a["records"]["detections"]
    assert (r["product"], r["radar"], r["value_kt"], r["radius_m"], r["range_nm"]) == ("microburst", "XYZ", 30, 1850, 1.0)
    assert "loss up to 30 kt" in a["detail"]


# ── precipitation and forecast summaries ───────────────────────────────────────────────────────────────────────

def precip(level: int) -> str:
    return f"""<precip><prcp_nrows>4</prcp_nrows><prcp_ncols>4</prcp_ncols><prcp_nlevels>1</prcp_nlevels>
<prcp_nws_levels><prcp_grid_compression_encoding_scheme>Simple Run-Length Encoding</prcp_grid_compression_encoding_scheme>
<prcp_grid_compressed>15,16</prcp_grid_compressed><prcp_grid_max_precip_level>{level}</prcp_grid_max_precip_level>
</prcp_nws_levels></precip>"""


@pytest.mark.parametrize("name", ["Precipitation TRACON Product", "Precipitation Long Range Product",
                                  "AP Indicated Precipitation Product"])
def test_precipitation_grids_use_the_stated_maximum(name):
    assert one(msg(name, precip(0)))["severity"] == 0
    a = one(msg(name, precip(5)))
    assert a["severity"] == 3 and a["detail"].endswith("max NWS level 5")
    assert not a.get("records")


def test_forecast_image_levels_by_step():
    imgs = "".join(f"<fci_image count=\"{i + 1}\"><fci_grid_max_precip_level>{lv}</fci_grid_max_precip_level></fci_image>"
                   for i, lv in enumerate([1, 2, 5]))
    a = one(msg("Forecast Image Product", f"<forecast_image><fci_num_images>3</fci_num_images>"
                                          f"<fci_spacing unit=\"seconds\">600</fci_spacing>{imgs}</forecast_image>"))
    assert a["detail"].endswith("+10m:1 +20m:2 +30m:5")
    assert a["severity"] == 3


def test_forecast_contour_counts():
    cons = "".join(f"<fc_con count=\"{i}\"><fccon_period unit=\"seconds\">{p}</fccon_period><fccon_type>2</fccon_type>"
                   f"<fccon_num_points>3</fccon_num_points><fccon_point_delta_list>1,0 0,1 -1,-1</fccon_point_delta_list></fc_con>"
                   for i, p in enumerate([1800, 1800, 3600]))
    a = one(msg("Forecast Contour Product", f"<forecast_contour><fcc_num_contours>3</fcc_num_contours>{cons}</forecast_contour>"))
    assert a["severity"] == 0
    assert a["detail"] == "Forecast contours: +30m type 2: 2 +60m type 2: 1"


# ── storage ────────────────────────────────────────────────────────────────────────────────────────────────────

def test_detections_are_stored_once():
    xml = msg("Gust Front TRACON Map Product", gust([(25, 3000, 4000)]))
    for _ in range(2):                                    # a re-delivered map
        ip.write_itws_alerts(ip.parse_itws_message(xml))
    with db.conn() as c:
        rows = [dict(r) for r in c.execute("SELECT site, product, generation_time, radar, value_kt FROM itws_detections")]
        summary = dict(c.execute("SELECT airport, severity FROM itws_alerts WHERE product_type = ?",
                                 ("Gust Front TRACON Map Product",)).fetchone())
    assert rows == [{"site": "KXYZ", "product": "gust_front", "generation_time": GEN_ISO, "radar": "XYZ", "value_kt": 25}]
    assert summary == {"airport": "KXYZ", "severity": 3}


def test_a_quiet_map_writes_no_detection_row():
    ip.write_itws_alerts(ip.parse_itws_message(msg("Microburst TRACON Map Product", microburst(False))))
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM itws_detections").fetchone()[0] == 0


def test_census_counts_them_as_handled():
    ip.parse_itws_message(msg("Tornado Detections Product", TORNADO_QUIET))
    with census._lock:
        keys = [k for k in census._counts if k[1] == "itws" and k[2] == "Tornado Detections Product"]
    assert keys and all(k[3] for k in keys)
