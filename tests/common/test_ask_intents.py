"""tests/common/test_ask_intents.py -- Ask rebuild P1 + P2 + P4 (2026-11-29): the router, the flight
facts (never a tail or hex; a withheld flight reads exactly like a miss), the watch proposal and the
history redaction. Synthetic flights and data only."""
from __future__ import annotations

import pytest

from common import ask_intents as ai

NOW = 1_764_400_000.0  # 2025-11-29 07:06:40Z


def test_router_picks_only_the_named_topics():
    r = ai.route("any TFRs or NOTAMs right now?")
    assert r.topics == ["tfr", "notam"] and r.flight is None and not r.general


def test_general_question_fetches_everything():
    r = ai.route("anything I should know?")
    assert r.general and r.as_meta()["intents"] == ["general"]


def test_flight_number_iata_and_icao_forms():
    assert ai.route("where is UA 1234").flight == "UAL1234"
    assert ai.route("status of UAL1234?").flight == "UAL1234"
    assert ai.route("B6 123 gate").flight == "JBU123"


def test_words_that_look_like_flight_numbers_are_not_flights():
    for q in ("runway RWY 19 wind", "climbing to FL 350", "I95 traffic", "is WAS 12 on time"):
        assert ai.route(q).flight is None, q


def test_flight_status_does_not_pull_the_brief():
    r = ai.route("status of AA 100")
    assert r.flight == "AAL100" and "brief" not in r.topics and "feeds" not in r.topics


def test_flight_flags():
    r = ai.route("what's the ETA and baggage belt for DL 45, and watch it")
    assert (r.flight, r.eta, r.gate, r.watch) == ("DAL45", True, True, True)
    assert ai.route("DL45 gate").eta is False


def test_history_redaction_hides_every_flight_number():
    assert ai.redact_for_history("ETA for UA 1234 and DL45?") == "ETA for [flight] and [flight]?"
    assert ai.redact_for_history("weather at DCA") == "weather at DCA"


PLAN = {"callsign": "UAL1234", "confirmed": True, "origin": "KORD", "destination": "KDCA",
        "aircraft_type": "B738", "status": "active", "departure_time": NOW - 3600,
        "arrival_time": NOW + 1800, "occurrence_date": "2025-11-29", "current_occurrence": True}
LEG = {"callsign": "UAL1234", "hex": "a1b2c3", "registration": "N00000", "lat": 39.0, "lon": -77.5,
       "altitude_ft": 24000, "ground_speed_kt": 410, "updated_at": NOW - 120, "origin": "KORD",
       "destination": "KDCA", "source": "tfms"}


def _all(lines):
    return "\n".join(lines)


def test_flight_facts_never_carry_tail_or_hex():
    lines, known = ai.flight_facts("UAL1234", PLAN, LEG, None, None, want_eta=False, now=NOW)
    text = _all(lines)
    assert "KORD to KDCA" in text and "24,000 ft" in text and "410 kt" in text
    assert "a1b2c3" not in text.lower() and "N00000" not in text
    assert known["available"] and known["origin"] == "KORD"


def test_times_are_utc_with_et_beside():
    lines, _ = ai.flight_facts("UAL1234", PLAN, None, None, None, want_eta=False, now=NOW)
    assert "06:06Z (01:06 ET)" in _all(lines)


def test_withheld_and_unknown_read_the_same():
    # dispatch-web answers a withheld flight exactly like a miss: no plan, 404 leg, unknown fields
    miss_plan = {"callsign": "UAL1234", "confirmed": False, "source": "fdps",
                 "reason": "No FDPS flight plan on file for this callsign"}
    unknown = {"fields": {"arrival_gate": {"status": "unknown", "value": None}}}
    a, ka = ai.flight_facts("UAL1234", miss_plan, None, unknown, None, want_eta=True, now=NOW)
    b, kb = ai.flight_facts("UAL1234", None, None, None, None, want_eta=True, now=NOW)
    assert a == b == ["UAL1234: No aircraft available"]
    assert ka == kb and ai.watch_proposal(ka) is None


def test_eta_only_when_asked():
    wl = {"entries": [{"entry_type": "flight", "identifier": "UAL1234",
                       "eta": {"label": "07:36Z (02:36 ET)", "source": "TBFM"}}]}
    without, _ = ai.flight_facts("UAL1234", PLAN, None, None, wl, want_eta=False, now=NOW)
    with_eta, _ = ai.flight_facts("UAL1234", PLAN, None, None, wl, want_eta=True, now=NOW)
    assert "07:36Z" not in _all(without) and "07:36Z (02:36 ET)" in _all(with_eta)


def test_fix_time_is_never_called_an_arrival():
    wl = {"entries": [{"entry_type": "flight", "identifier": "UA1234",
                       "eta": {"label": "07:20Z (02:20 ET)", "source": "TBFM", "fix": "FRDMM"}}]}
    lines, _ = ai.flight_facts("UAL1234", PLAN, None, None, wl, want_eta=True, now=NOW)
    assert "watch fix time at FRDMM: 07:20Z" in _all(lines) and "watch ETA" not in _all(lines)


def test_a_withheld_watch_is_not_even_acknowledged():
    wl = {"entries": [{"entry_type": "flight", "identifier": "UAL1234", "eta": None,
                       "availability": "No aircraft available"}]}
    lines, known = ai.flight_facts("UAL1234", PLAN, None, None, wl, want_eta=True, now=NOW)
    assert known["watched"] is False and "not on the watchlist" in _all(lines)


def test_assignments_show_known_fields_with_status_and_source():
    asg = {"fields": {"arrival_gate": {"value": "35", "status": "observed", "source": "SWIM TDES"},
                      "arrival_baggage": {"value": "5", "status": "provisional", "source": "FIDS"},
                      "departure_gate": {"value": None, "status": "unknown"}}}
    lines, _ = ai.flight_facts("UAL1234", None, None, asg, None, want_eta=False, now=NOW)
    t = _all(lines)
    assert "arrival gate 35 (observed, SWIM TDES)" in t and "baggage belt 5 (provisional, FIDS)" in t
    assert "departure gate" not in t


def test_watch_proposal_for_an_unwatched_flight_only():
    _, known = ai.flight_facts("UAL1234", PLAN, None, None, {"entries": []}, want_eta=False, now=NOW)
    p = ai.watch_proposal(known)
    assert p == {"action": "watch.flight.add", "identifier": "UAL1234", "origin": "KORD",
                 "destination": "KDCA", "scheduled_departure": "2025-11-29T06:06:40Z"}
    wl = {"entries": [{"entry_type": "flight", "identifier": "UAL1234"}]}
    _, known = ai.flight_facts("UAL1234", PLAN, None, None, wl, want_eta=False, now=NOW)
    assert ai.watch_proposal(known) is None


def test_no_proposal_without_a_route():
    _, known = ai.flight_facts("UAL1234", None, {"updated_at": NOW, "lat": 1.0}, None, None,
                               want_eta=False, now=NOW)
    assert known["available"] and ai.watch_proposal(known) is None


# ── Ask P3 (2026-12-03): the flight card ────────────────────────────────────────

def test_flight_card_rows_carry_what_the_lines_carry_and_nothing_more():
    asg = {"fields": {"arrival_gate": {"value": "35", "status": "observed", "source": "SWIM TDES"}}}
    lines, known = ai.flight_facts("UAL1234", PLAN, LEG, asg, None, want_eta=False, now=NOW)
    card = known["card"]
    assert card["kind"] == "flight" and card["title"] == "UAL1234" and card["available"]
    blob = repr(card)
    assert "a1b2c3" not in blob.lower() and "N00000" not in blob          # never a tail or hex
    labels = [r["label"] for r in card["rows"]]
    assert labels[:2] == ["Route", "Type"] and "Last position" in labels and "Arrival gate" in labels
    assert "Arrival (FDPS)" not in labels                                   # no arrival time unless asked
    gate = next(r for r in card["rows"] if r["label"] == "Arrival gate")
    assert gate == {"label": "Arrival gate", "value": "35", "source": "SWIM TDES", "status": "observed"}
    for r in card["rows"]:                                                  # every value is in the lines
        assert r["value"].split(" (")[0].split(",")[0] in _all(lines) or r["label"] == "Route"


def test_flight_card_eta_only_when_asked_and_a_fix_time_keeps_its_name():
    wl = {"entries": [{"entry_type": "flight", "identifier": "UAL1234",
                       "eta": {"label": "07:20Z (02:20 ET)", "source": "TBFM", "fix": "FRDMM"}}]}
    _, without = ai.flight_facts("UAL1234", PLAN, None, None, wl, want_eta=False, now=NOW)
    _, with_eta = ai.flight_facts("UAL1234", PLAN, None, None, wl, want_eta=True, now=NOW)
    assert not any("Watch" in r["label"] or r["label"] == "ETA" for r in without["card"]["rows"])
    fix = [r for r in with_eta["card"]["rows"] if r["label"].startswith("Watch")]
    assert fix == [{"label": "Watch fix time at FRDMM", "value": "07:20Z (02:20 ET)", "source": "TBFM"}]


def test_flight_card_withheld_and_unknown_are_identical():
    miss_plan = {"callsign": "UAL1234", "confirmed": False, "source": "fdps"}
    _, ka = ai.flight_facts("UAL1234", miss_plan, None, None, None, want_eta=True, now=NOW)
    _, kb = ai.flight_facts("UAL1234", None, None, None, None, want_eta=True, now=NOW)
    assert ka["card"] == kb["card"] == {"kind": "flight", "title": "UAL1234", "available": False, "rows": [],
                                        "empty": "No aircraft available"}


# 2026-12-08 (operator): "What is the status of United 2163?" went to the daily brief, because Ask only knew codes.
@pytest.mark.parametrize("q,cs", [
    ("What is the status of United 2163?", "UAL2163"),
    ("Delta flight 405 eta", "DAL405"),
    ("american airlines #12 gate", "AAL12"),
    ("watch Southwest 1234", "SWA1234"),
    ("Where is United Airlines 1623 landing", "UAL1623"),
    ("is jet blue 7 late", "JBU7"),
])
def test_carrier_name_is_a_flight(q, cs):
    r = ai.route(q)
    assert r.flight == cs
    assert "brief" not in r.topics


@pytest.mark.parametrize("q", ["delta in the winds 40kt", "the brief status", "FL 350 RWY 19", "united we stand"])
def test_carrier_word_without_number_is_not_a_flight(q):
    assert ai.route(q).flight is None


def test_carrier_name_flight_is_redacted_from_history():
    assert ai.redact_for_history("is United 2163 late?") == "is [flight] late?"


# 2026-12-08 (operator): status only pulls the brief when it is about the brief or the current picture.
@pytest.mark.parametrize("q,brief", [
    ("what's the status?", False),
    ("status", False),
    ("status of the Acela", False),
    ("give me the brief", True),
    ("sitrep", True),
    ("what's the sight picture", True),
    ("overall status", True),
    ("ops status please", True),
    ("status of the board", True),
    ("current situation at DCA", True),
])
def test_status_pulls_the_brief_only_in_context(q, brief):
    assert ("brief" in ai.route(q).topics) is brief


# 2026-12-08 (operator): the airspace's status is a sight-picture question: the brief and the data behind it.
@pytest.mark.parametrize("q", ["What's the status of the airspace today?",
                               "What's the status of the airspace in the Northeast?",
                               "any ground stops right now", "NAS status"])
def test_airspace_status_pulls_the_brief_and_its_data(q):
    r = ai.route(q)
    assert r.flight is None
    assert {"brief", "weather", "tfr", "notam"} <= set(r.topics)


def test_airspace_word_does_not_override_a_flight():
    r = ai.route("is the airspace holding United 2163")
    assert r.flight == "UAL2163" and "brief" not in r.topics
