"""Runner nasinfra map layer (spec v4 section 8; 2026-12-13).

The pure logic (src/runner/frontend/src/components/nasinfra/model.js) runs under node: severity / strength mapping,
GeoJSON -> Leaflet, UTC-with-ET times (DST from the zone database), escaped tooltips, the vs-normal rows, the open
event and the counts (unplaced always counted). The wiring is checked as text: the layer is off by default, has a
sidebar toggle, fetches the infra-map API only while on, and the box always lists the unplaced items.
Synthetic facility codes only (Q9A / KQ9A / Q9T / ZQ9, as the API's own tests use).
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

FRONT = Path(__file__).resolve().parents[2] / "src" / "runner" / "frontend" / "src"
NASI = FRONT / "components" / "nasinfra"

FIXTURE = {
    "window": {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z", "hours": 24},
    "reference_cycle": None,
    "summary": "2 STDDS links failed in the last 30 min (Q9A, Q9T); no 28-day baseline yet.",
    "places": [
        {"kind": "airport", "id": "Q9A", "name": "Synthetic Field", "severity": "red", "unusual": "unusual",
         "geometry": {"type": "Point", "coordinates": [-77.0, 38.9]},
         "lines": [{"category": "stdds_link", "title": "KQ9A_RVR <b>", "text": "FAILED", "severity": "red",
                    "times": ["2026-01-01T12:00:00Z", "2026-07-01T12:00:00Z"], "reports": 3}]},
        {"kind": "tracon", "id": "Q9T", "severity": "amber", "unusual": "usual",
         "geometry": {"type": "Polygon", "coordinates": [[[-77.0, 38.0], [-76.0, 38.0], [-76.5, 39.0], [-77.0, 38.0]]]},
         "lines": []},
        {"kind": "centre", "id": "ZQ9", "severity": "grey", "unusual": "no_baseline",
         "geometry": {"type": "Polygon", "coordinates": [[[-78.0, 37.0], [-75.0, 37.0], [-76.0, 40.0], [-78.0, 37.0]]]},
         "lines": []},
    ],
    "unplaced": [{"source": "stdds_link", "facility": "Q8Z", "system": "Q8Z_TDLS", "state": "FAILED",
                  "first": "2026-01-01T10:00:00Z", "last": "2026-01-01T10:05:00Z"}],
    "national": {"signals": [{"trigger": "stdds_links_failed", "key": "k1", "level": "watch", "at": "2026-01-01T12:01:00Z"}],
                 "events": [{"id": 1, "level": "watch", "opened_at": "2026-01-01T12:02:00Z", "closed_at": None,
                             "summary": "links"}]},
    "vs_normal": {"baseline": "no_baseline", "transitions_3h": [], "kinds": {
        "link": {"sites": 2, "site_list": ["Q9A", "Q9T"], "level": "no_baseline", "baseline": None},
        "tbfm": {"sites": 1, "site_list": ["ZQ9"], "level": "high",
                 "baseline": {"p50": 1, "p95": 3, "p99": 4, "max": 8, "n": 900}},
    }},
}

JS = r"""
import * as m from %(mod)s;
const data = %(fx)s;
const out = {};
out.styles = data.places.map(p => { const s = m.placeStyle(p); return [p.kind, s.color, s.halo, s.opacity] });
out.badStyle = m.placeStyle({severity: 'weird', unusual: 'weird'});
out.geo = data.places.map(p => m.toLeaflet(p.geometry));
out.badGeo = [m.toLeaflet(null), m.toLeaflet({type: 'Polygon', coordinates: [[[0, 0]]]}), m.toLeaflet({type: 'LineString', coordinates: []})];
out.winter = m.fmtUtcEt('2026-01-01T12:00:00Z');
out.summer = m.fmtUtcEt('2026-07-01T12:00:00Z');
out.badTime = m.fmtUtcEt('nope');
out.tip = m.tooltipHtml(data.places[0]);
out.rows = m.kindRows(data.vs_normal);
out.event = m.openEvent(data.national);
out.noEvent = m.openEvent({events: [{level: 'watch', closed_at: '2026-01-01T13:00:00Z'}]});
out.counts = m.counts(data);
out.emptyCounts = m.counts({});
const win = {innerWidth: 400, innerHeight: 700};
out.clampFar = m.clampPos({x: 900, y: -50}, {offsetWidth: 300, offsetHeight: 120}, win);
out.clampIn = m.clampPos({x: 50, y: 60}, {offsetWidth: 300, offsetHeight: 120}, win);
out.clampDocked = m.clampPos({x: null, y: null}, null, win);
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    d = tmp_path_factory.mktemp("nasi")
    mod = d / "model.mjs"                       # the frontend package is not "type": "module"
    mod.write_text((NASI / "model.js").read_text())
    script = d / "t.mjs"
    script.write_text(JS % {"mod": json.dumps(str(mod)), "fx": json.dumps(FIXTURE)})
    r = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_severity_and_strength_mapping(run):
    assert run["styles"][0] == ["airport", "#ff3b3b", True, 1.0]      # down, unusual -> red with a halo
    assert run["styles"][1][1] == "#ffb020" and run["styles"][1][2] is False and run["styles"][1][3] == 0.4   # usual: faded
    assert run["styles"][2][1] == "#8a94a6" and run["styles"][2][2] is False          # info grey, no baseline: neutral
    assert run["badStyle"]["color"] == "#8a94a6" and run["badStyle"]["label"] == "no baseline yet"


def test_each_place_type_converts_and_bad_geometry_is_skipped(run):
    pt, hull, boundary = run["geo"]
    assert pt == {"type": "point", "latlng": [38.9, -77.0]}
    assert hull["type"] == "polygon" and hull["latlngs"][0] == [38.0, -77.0]
    assert boundary["type"] == "polygon" and len(boundary["latlngs"]) == 4
    assert run["badGeo"] == [None, None, None]


def test_times_are_utc_with_et_from_the_zone_database(run):
    assert run["winter"] == "12:00Z (07:00 ET)"
    assert run["summer"] == "12:00Z (08:00 ET)"                       # DST, not a fixed offset
    assert run["badTime"] == ""


def test_tooltip_is_escaped_and_carries_the_label_and_times(run):
    tip = run["tip"]
    assert "&lt;b&gt;" in tip and "<b>KQ9A" not in tip
    assert "unusual for this place" in tip and "12:00Z (07:00 ET)" in tip and "×3" in tip


def test_vs_normal_rows_scale_and_mark_p99(run):
    rows = {r["kind"]: r for r in run["rows"]}
    assert set(rows) == {"link", "tbfm"}
    assert rows["link"]["hasBaseline"] is False and rows["link"]["levelLabel"] == "no baseline yet"
    t = rows["tbfm"]
    assert t["hasBaseline"] and t["max"] == 100 and t["p99"] == 50 and t["now"] == 12.5
    assert t["levelLabel"] == "above p99"


def test_open_event_and_counts_including_unplaced(run):
    assert run["event"]["level"] == "watch" and run["noEvent"] is None
    assert run["counts"] == {"airport": 1, "tracon": 1, "centre": 1, "places": 3, "unplaced": 1, "signals": 1, "red": 1}
    assert run["emptyCounts"]["unplaced"] == 0 and run["emptyCounts"]["places"] == 0


def test_wiring_off_by_default_toggle_fetch_only_while_on():
    cfg = (FRONT / "hooks" / "useLayerConfig.js").read_text()
    assert "nasinfra: false" in cfg
    side = (FRONT / "components" / "LayerSidebar.jsx").read_text()
    assert "key: 'nasinfra'" in side
    amap = (FRONT / "components" / "aircraftMap" / "AircraftMap.jsx").read_text()
    assert "fetch('/api/dispatch/api/v1/nas/infra-map?hours=24')" in amap
    assert "useVisibilityAwareInterval(refreshNasInfra, 120_000, nasInfraOn)" in amap
    assert "show(g.nasinfra, layers.nasinfra === true)" in amap
    assert "{nasInfraOn && <NasInfraBox" in amap


def test_box_always_lists_unplaced_and_layer_shows_no_aircraft_identity():
    box = (NASI / "NasInfraBox.jsx").read_text()
    assert "Unplaced ({c.unplaced})" in box and "unplaced</span>" in box
    for f in ("model.js", "draw.js", "NasInfraBox.jsx"):
        text = (NASI / f).read_text().lower()
        for ident in ("callsign", "registration", ".hex", "icao24", "tail"):
            assert ident not in text, (f, ident)
    draw = (NASI / "draw.js").read_text()
    assert "permanent:" not in draw and "permanent :" not in draw        # tooltips on hover / tap only


def test_runner_proxy_injects_its_token_for_the_infra_map():
    import runner.main as rm
    assert "api/v1/nas/infra-map" in rm._TIER1_PATHS


def test_dragged_box_stays_on_screen_and_docked_stays_docked(run):
    assert run["clampFar"] == {"x": 96, "y": 4}            # 400 - 300 - 4 = 96; top margin 4
    assert run["clampIn"] == {"x": 50, "y": 60}
    assert run["clampDocked"] == {"x": None, "y": None}


def test_box_is_draggable_persists_and_starts_collapsed_on_phones():
    box = (NASI / "NasInfraBox.jsx").read_text()
    assert "onMouseDown={onMouseDown} onTouchStart={onTouchStart}" in box
    assert "nasinfra_box_pos" in box and "loadBool('nasinfra_box_open', !narrow)" in box
    assert "if (moved.current) { moved.current = false; return }" in box     # a drag never toggles
    css = (FRONT / "styles" / "main.css").read_text()
    assert "@media (max-width: 640px)" in css and ".nasi-body { max-height: 40vh; }" in css
