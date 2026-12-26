"""ITWS episode gate (operator 2026-12-26): a countdown tick is not an escalation.

One push for each episode. A second push only for a countdown that resets to its peak
or higher, a higher severity, a closer range, a new ATIS status or a higher count."""
from __future__ import annotations

import json

import pytest

from common import airport_priority as ap
from ingest.parsers import itws_parser as ip

WS = "Wind Shear ATIS Product"
MB = "Microburst ATIS Product"
GF = "Gust Front ETI Product"
SM_LR, SM_TR, SM_5 = "SM SEP Long Range Product", "SM SEP TRACON Product", "SM SEP 5nm Product"
HZ_TR = "Hazard Text TRACON Product"


def atis(product, mins, status="WS ALERT", label="Wind Shear ATIS"):
    return {"airport": "KQCC", "product_type": product, "severity": 5, "detail": f"{label}: {status} ({mins} min)"}


def off(product, label="Wind Shear ATIS"):
    return {"airport": "KQCC", "product_type": product, "severity": 0, "detail": f"{label}: OFF"}


def cells(product, n, lat="10.5", lon="-20.5"):
    return {"airport": "KQCC", "product_type": product, "severity": 4,
            "detail": f"Storm cells: {n} tracked near {lat},{lon}"}


@pytest.fixture()
def pushes(monkeypatch, tmp_path):
    p = tmp_path / "tiers.json"
    p.write_text(json.dumps({"stamp": {"generated": "2026-12-26T00:00:00Z", "source": "test",
                                       "sha256": ap.stamp((), ["QCC"])},
                             "learned": [], "top_into_dc": ["QCC"]}))
    monkeypatch.setenv("AIRPORT_PRIORITY_FILE", str(p))
    from shared import sector_coalesce as sc
    out = {"wx": [], "family": []}
    out["direct"] = []
    monkeypatch.setattr(ip, "_fire_ntfy_dual", lambda *a, **k: out["direct"].append(a))
    def fam(*a, **k):
        assert k.get("escalating_only") is False
        out["family"].append(a[5]); out["wx"].append(a[5])
        return {}
    monkeypatch.setattr(sc, "fire_family_alert", fam)
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(ip.time, "time", lambda: clock["t"])
    out["clock"] = clock
    return out


def feed(pushes, alerts, step=60):
    for a in alerts:
        ip.check_itws_alerts([a])
        pushes["clock"]["t"] += step


def test_a_countdown_from_20_to_1_pushes_once_and_only_on_the_itws_topics(pushes):
    feed(pushes, [atis(WS, m) for m in range(20, 0, -1)])
    assert len(pushes["family"]) == 1 and pushes["direct"] == []    # nothing to wx-alerts


def test_a_reset_below_the_peak_does_not_push_and_a_reset_to_the_peak_does(pushes):
    feed(pushes, [atis(WS, m) for m in (20, 19, 18, 17)])
    feed(pushes, [atis(WS, m) for m in (15, 14)])          # reset, but under the 20-min peak
    assert len(pushes["wx"]) == 1
    feed(pushes, [atis(WS, 20)])                            # the peak is given again: a new wave
    assert len(pushes["wx"]) == 2 and "countdown reset to 20" in pushes["wx"][-1]
    feed(pushes, [atis(WS, 25)])                            # longer than the peak
    assert len(pushes["wx"]) == 3


def test_a_repeated_identical_timer_is_not_a_reset(pushes):
    feed(pushes, [atis(WS, 20)] * 5)
    assert len(pushes["wx"]) == 1


def test_off_held_for_three_minutes_ends_the_episode_and_a_flicker_does_not(pushes):
    feed(pushes, [atis(WS, 20), atis(WS, 19)])
    feed(pushes, [off(WS)], step=60)                        # one quiet scan
    feed(pushes, [atis(WS, 12)])                            # same episode: no push
    assert len(pushes["wx"]) == 1
    feed(pushes, [off(WS)], step=ip.ITWS_EPISODE_OFF_HOLD_SECS)
    feed(pushes, [atis(WS, 8)])                             # after a held clear: new episode
    assert len(pushes["wx"]) == 2


def test_a_long_silence_ends_the_episode(pushes):
    feed(pushes, [atis(WS, 20)], step=ip.ITWS_EPISODE_IDLE_SECS)
    feed(pushes, [atis(WS, 10)])
    assert len(pushes["wx"]) == 2


def test_microburst_after_wind_shear_is_one_escalation_then_quiet(pushes):
    feed(pushes, [atis(WS, m) for m in (20, 19)])
    mb = [atis(MB, m, status="MB ALERT", label="Microburst ATIS") for m in (15, 14, 13)]
    feed(pushes, mb)
    assert len(pushes["wx"]) == 2
    feed(pushes, [off(WS)] * 5)                             # wind shear clears, microburst still active
    feed(pushes, [atis(MB, 12, status="MB ALERT", label="Microburst ATIS")])
    assert len(pushes["wx"]) == 2


def test_moving_storm_cells_push_once_and_again_only_for_more_cells_or_a_closer_range(pushes):
    feed(pushes, [cells(SM_LR, 2, lat=str(10 + i / 10)) for i in range(6)])   # the position moves each scan
    assert len(pushes["wx"]) == 1
    feed(pushes, [cells(SM_LR, 2), cells(SM_LR, 1)])
    assert len(pushes["wx"]) == 1
    feed(pushes, [cells(SM_LR, 3)])                         # more cells than the peak
    assert len(pushes["wx"]) == 2
    feed(pushes, [cells(SM_TR, 1)])                         # closer range
    feed(pushes, [cells(SM_5, 1)])                          # closer again
    assert len(pushes["wx"]) == 4
    feed(pushes, [{"airport": "KQCC", "product_type": HZ_TR, "severity": 4,
                   "detail": "Hazard text: 1 active hazard cell(s)"}])        # same storms, same range
    assert len(pushes["wx"]) == 4


def test_a_quiet_long_range_scan_does_not_end_a_tracon_storm(pushes):
    feed(pushes, [cells(SM_TR, 2)])
    for _ in range(6):
        feed(pushes, [{"airport": "KQCC", "product_type": SM_LR, "severity": 0, "detail": "Storm cells: none tracked"},
                      cells(SM_TR, 2)])
    assert len(pushes["wx"]) == 1


def test_gust_front_eti_counts_down_quietly(pushes):
    feed(pushes, [{"airport": "KQCC", "product_type": GF, "severity": 4, "detail": f"Gust front: ETI {m} min"}
                  for m in range(18, 0, -2)])
    assert len(pushes["wx"]) == 1


def test_the_episode_key_never_holds_the_minutes_or_the_position():
    fam, rank, kind, status, mag = ip._itws_episode_fields(WS, "Wind Shear ATIS: WS ALERT (17 min)")
    assert (fam, kind, status, mag) == ("atis", "countdown", "WS ALERT", 17)
    fam, rank, kind, status, mag = ip._itws_episode_fields(SM_5, "Storm cells: 3 tracked near 10.5,-20.5")
    assert (fam, rank, kind, mag) == ("storms", 3, "count", 3) and "10.5" not in status


def test_a_national_site_still_never_pushes(pushes):
    feed(pushes, [{**atis(WS, 20), "airport": "KQDD"}])
    assert pushes["wx"] == [] and pushes["family"] == []


def test_a_same_episode_tick_writes_the_state_file_at_most_once_per_touch_interval(pushes, monkeypatch):
    writes = []
    real = ip._itws_dedup.set_raw
    monkeypatch.setattr(ip._itws_dedup, "set_raw", lambda k, d: writes.append(k) or real(k, d))
    feed(pushes, [cells(SM_TR, 2)] * 10, step=20)           # 200 s of identical scans
    assert len(writes) == 1
