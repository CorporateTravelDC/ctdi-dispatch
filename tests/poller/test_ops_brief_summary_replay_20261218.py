"""2026-12-18 (operator): the ops brief is a short summary with the ATCSCC Operations Plan replayed below it exactly
as issued, on the model, input-unchanged and deterministic paths. Synthetic advisory text only."""
from __future__ import annotations

import os
import time
import types

import pytest

os.environ.setdefault("DISPATCH_DB_BACKEND", "sqlite")

from common.personas import PERSONAS  # noqa: E402
from poller.skills import ops_brief as ops  # noqa: E402

RAW = ("ATCSCC ADVZY 001 DCC 12/18/2026 OPERATIONS PLAN\n"
       "EVENT TIME: 18/1100 - 19/1059\n"
       "TERMINAL PLANNED:\n"
       "-SAMPLE AIRPORT POSSIBLE GROUND DELAY PROGRAM AFTER 2000Z\n"
       "EN ROUTE PLANNED:\n"
       "-NONE\n"
       "NEXT PLANNING WEBINAR: 1215Z\n")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("DISPATCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(time, "localtime", lambda *a: types.SimpleNamespace(tm_hour=1))
    sections = ops._split_opsplan_sections(RAW)
    sections["_raw"] = RAW
    monkeypatch.setattr(ops, "_fetch_atcscc_opsplan_sections", lambda: ("001", sections))
    monkeypatch.setattr(ops, "_next_webinar_utc", lambda s: None)
    monkeypatch.setattr(ops, "_metar_section", lambda: "METAR KDCA 181152Z 27010KT 10SM CLR")
    monkeypatch.setattr(ops, "_nas_section", lambda: "GDP SAMPLE avg 45 min")
    monkeypatch.setattr(ops, "_nws_alerts_section", lambda: "none")
    monkeypatch.setattr(ops, "_amtrak_section", lambda: "Train 1 (Sample) A → B +25min Active at C")
    monkeypatch.setattr(ops, "_tfr_section", lambda: "No VIP TFRs.")
    monkeypatch.setattr(ops, "_route_section", lambda: "")
    monkeypatch.setattr(ops, "_geometry_section", lambda: "")
    monkeypatch.setattr(ops, "get_aam_watch_summary", lambda k: "")
    monkeypatch.setattr(ops, "get_disruption_weather_capsule", lambda: "")
    monkeypatch.setattr(ops, "log_usage", lambda *a, **k: None)
    sent = []
    monkeypatch.setattr(ops, "_send_ntfy_dual", lambda full, concise, title: sent.append((full, concise)))
    monkeypatch.setattr(ops, "db", types.SimpleNamespace(get_latest_cps=lambda: {"score": 1, "label": "LOW",
                                                                                 "narrative": "n"},
                                                         archive_brief=lambda *a, **k: None))
    return sent


def test_model_summary_then_the_advisory_as_issued(env, monkeypatch):
    monkeypatch.setattr(ops, "_call_ollama", lambda c: ("OPS BRIEF x (Ollama/m)\n\nLEAD: s. BOTTOM LINE: b.", "b."))
    ops.main()
    full, _ = env[-1]
    assert full.index("LEAD: s.") < full.index("=== ATCSCC OPERATIONS PLAN, ADVZY 001 (as issued) ===")
    assert RAW.strip() in full                                   # every line, unchanged, in order


def test_fallback_is_a_summary_with_the_same_replay(env, monkeypatch):
    monkeypatch.setattr(ops, "_call_ollama", lambda c: None)
    ops.main()
    full, concise = env[-1]
    assert full.startswith("[SUMMARY — DETERMINISTIC]")
    assert "--- RAW DATA" not in full and "TRANSCON" not in full
    assert "AMTRAK NEC: Train 1" in full and "+25min" in full
    assert RAW.strip() in full and concise.startswith("[SUMMARY]")


def test_replay_says_so_when_no_advisory_is_posted(env, monkeypatch):
    monkeypatch.setattr(ops, "_fetch_atcscc_opsplan_sections", lambda: None)
    monkeypatch.setattr(ops, "_call_ollama", lambda c: None)
    ops.main()
    assert "=== ATCSCC OPERATIONS PLAN ===\nNot yet posted or unavailable for today." in env[-1][0]


def test_fallback_never_reads_an_unknown_amtrak_form_as_no_delays():
    content = "AMTRAK NEC:\nAmtrak feed unavailable (timeout).\n"
    full, _ = ops._build_fallback_brief(content)
    assert "AMTRAK NEC: Amtrak feed unavailable (timeout)." in full


def test_summary_budget_matches_in_both_persona_copies():
    p = PERSONAS["ops-brief"]
    assert p["num_predict"] == 350 and "under 200 words" in p["task"]
    from pathlib import Path
    f = (Path(__file__).resolve().parents[2] / "corporatetraveldc.ops-brief").read_text()
    assert "PARAMETER num_predict 350" in f and "Keep the total under 200 words." in f
