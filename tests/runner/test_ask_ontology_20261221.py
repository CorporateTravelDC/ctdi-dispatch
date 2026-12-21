"""tests/runner/test_ask_ontology_20261221.py -- the Ask bar and the one governed scheme (2026-12-21): glossary lines
reach the model context, "what changed in council X" is answered with fact lines from the pilot triples before the
model text, ASK_ONTOLOGY=0 turns both off, and a missing pilot file changes nothing else. Synthetic data only."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
from fastapi.testclient import TestClient  # noqa: E402

from common import council_changes as cc  # noqa: E402
from runner import main as rm  # noqa: E402

TRUSTED = {"x-test-trusted": "1"}
CID = "c00000000aa"
PILOT = f"""@prefix sb: <https://example.com/ns/second-brain/> .
@prefix dct: <http://purl.org/dc/terms/> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
sb:check_still_true skos:prefLabel "STILL TRUE"@en .
sb:check_changed skos:prefLabel "CHANGED"@en .
sb:account-x rdfs:label "ctdc-agent-example" .
sb:r1 sb:partOfCouncil sb:council-{CID} ; dct:creator sb:account-x ; dct:created "2026-01-02T10:00:00Z"^^xsd:dateTime .
sb:r2 sb:partOfCouncil sb:council-{CID} ; dct:creator sb:account-x ; dct:created "2026-01-03T10:00:00Z"^^xsd:dateTime .
sb:f1 sb:findingKey "A1#1" .
sb:f2 sb:findingKey "A1#1" .
sb:k1 a sb:Check ; sb:checkOf sb:f1 ; sb:reportedIn sb:r1 ; sb:checkStatus sb:check_still_true .
sb:k2 a sb:Check ; sb:checkOf sb:f2 ; sb:reportedIn sb:r2 ; sb:checkStatus sb:check_changed .
"""


def _events(text: str) -> list[dict]:
    return [json.loads(l[6:]) for l in text.splitlines() if l.startswith("data: ")]


@pytest.fixture
def env(monkeypatch, tmp_path):
    st = {}
    path = tmp_path / "councils.ttl"
    path.write_text(PILOT, encoding="utf-8")

    async def ctx(topics=None):
        return {}

    async def llm(system, messages, model=None):
        st["system"] = system
        yield f"data: {json.dumps({'type': 'text', 'text': 'phrased'})}\n\n"
        yield f"data: {json.dumps({'type': 'done'})}\n\n"

    monkeypatch.setattr(rm, "DEMO_MODE", False)
    monkeypatch.setattr(rm, "ASK_ONTOLOGY", True)
    monkeypatch.setattr(rm, "_build_context_rich", ctx)
    monkeypatch.setattr(rm, "_llm_stream", llm)
    monkeypatch.setattr(rm, "_chat_load_history", lambda limit=40, session="": [])
    monkeypatch.setattr(rm, "_chat_save_exchange", lambda u, a, session="": None)
    monkeypatch.setattr(rm, "_is_trusted", lambda request: request.headers.get("x-test-trusted") == "1")
    monkeypatch.setattr(cc, "PILOT_TTL", str(path))
    return st


def _ask(msg):
    return _events(TestClient(rm.app).post("/api/ask", json={"message": msg}, headers=TRUSTED).text)


def test_council_change_facts_come_before_the_model(env):
    ev = _ask(f"what changed in council {CID}?")
    kinds = [e["type"] for e in ev]
    facts = [e for e in ev if e["type"] == "fact" and e.get("group") == "council"]
    assert facts and kinds.index("fact") < kinds.index("text")
    assert any("A1#1: STILL TRUE -> CHANGED" in e["text"] for e in facts)
    assert "A1#1: STILL TRUE -> CHANGED" in env["system"]


def test_glossary_lines_reach_the_model_context_only(env):
    ev = _ask("what is Jarvis?")
    assert not [e for e in ev if e["type"] == "fact"]
    assert "Glossary: Jarvis = second brain:" in env["system"]


def test_flag_off_adds_nothing(env, monkeypatch):
    monkeypatch.setattr(rm, "ASK_ONTOLOGY", False)
    ev = _ask(f"what changed in council {CID}? and Jarvis")
    assert not [e for e in ev if e["type"] == "fact"]
    assert "Glossary:" not in env["system"] and "Council " not in env["system"]


def test_missing_pilot_file_gives_one_plain_line(env, monkeypatch, tmp_path):
    monkeypatch.setattr(cc, "PILOT_TTL", str(tmp_path / "absent.ttl"))
    council, _terms = rm._ask_ontology(f"what changed in council {CID}")
    assert council == [f"Council {CID}: the council pilot data is not available on this box yet."]
