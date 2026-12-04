"""tests/runner/test_ask_routed.py -- Ask rebuild P1 + P2 + P4 (2026-11-29) through POST /api/ask:
facts before the model, only the routed topics fetched, the first-token fallback, the model allowlist,
per-session history with flight redaction, the server-side flight reads (no admin token, the pass
forwarded) and the watch proposal. Synthetic data only."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from fastapi.testclient import TestClient  # noqa: E402

from runner import main as rm  # noqa: E402

SESSION = "00000000-0000-0000-0000-00000000000a"   # the public scrub's placeholder form (ALLOWED_UUID_RE)
TRUSTED = {"x-test-trusted": "1"}


def _events(text: str) -> list[dict]:
    return [json.loads(l[6:]) for l in text.splitlines() if l.startswith("data: ")]


@pytest.fixture
def env(monkeypatch):
    st = {"topics": [], "saved": [], "llm": 0, "flight_calls": 0}

    async def ctx(topics=None):
        st["topics"].append(topics)
        return {"tfr": {"tfrs": [{"tfr_id": "5/1", "is_vip": True}], "count": 1}}

    async def llm(system, messages, model=None):
        st["llm"] += 1
        st["model"], st["system"], st["messages"] = model, system, messages
        yield f"data: {json.dumps({'type': 'model_info', 'model': model})}\n\n"
        yield f"data: {json.dumps({'type': 'text', 'text': 'phrased'})}\n\n"
        yield f"data: {json.dumps({'type': 'done'})}\n\n"

    async def flight(request, rt):
        st["flight_calls"] += 1
        return (["UAL1234 flight plan (FDPS): KORD to KDCA"],
                {"callsign": "UAL1234", "available": True, "origin": "KORD", "destination": "KDCA",
                 "watched": False,
                 "card": rm.ask_intents.flight_card("UAL1234", True, [
                     {"label": "Route", "value": "KORD → KDCA", "source": "FDPS"}])})

    monkeypatch.setattr(rm, "DEMO_MODE", False)
    monkeypatch.setattr(rm, "_build_context_rich", ctx)
    monkeypatch.setattr(rm, "_llm_stream", llm)
    monkeypatch.setattr(rm, "_ask_flight", flight)
    monkeypatch.setattr(rm, "_chat_load_history", lambda limit=40, session="": (st.__setitem__("load", session), [])[1])
    monkeypatch.setattr(rm, "_chat_save_exchange", lambda u, a, session="": st["saved"].append((u, a, session)))
    monkeypatch.setattr(rm, "_is_trusted", lambda request: request.headers.get("x-test-trusted") == "1")
    return st


def _ask(body):
    return TestClient(rm.app).post("/api/ask", json=body, headers=TRUSTED)


def test_facts_come_before_the_model_text(env):
    ev = _events(_ask({"message": "any TFRs?"}).text)
    kinds = [e["type"] for e in ev]
    assert kinds[0] == "meta" and ev[0]["intents"] == ["tfr"]
    assert kinds.index("fact") < kinds.index("text") and kinds[-1] == "done"
    assert env["topics"] == [["tfr"]]


def test_general_question_fetches_all_topics(env):
    _ask({"message": "anything new?"})
    assert env["topics"] == [None]


def test_flight_question_fetches_no_dispatch_topic(env):
    ev = _events(_ask({"message": "where is UA1234?"}).text)
    assert env["flight_calls"] == 1 and env["topics"] == [[]]
    assert any(e["type"] == "fact" and "KORD to KDCA" in e["text"] for e in ev)
    assert "KORD to KDCA" in env["system"]


def test_flight_card_comes_first_and_the_flight_lines_are_grouped(env):
    # 2026-12-03 (Ask P3): the drawer shows the card in place of the grouped lines
    ev = _events(_ask({"message": "where is UA1234?"}).text)
    kinds = [e["type"] for e in ev]
    card = next(e for e in ev if e["type"] == "card")
    assert kinds.index("card") < kinds.index("fact")
    assert card["kind"] == "flight" and card["available"] and any(r["label"] == "Route" for r in card["rows"])
    assert all(e.get("group") == "flight" for e in ev if e["type"] == "fact")


def test_flight_history_is_redacted_and_answer_not_stored(env):
    _ask({"message": "where is UA1234?", "session": SESSION})
    assert env["saved"] == [("where is [flight]?", rm._FLIGHT_NOT_STORED, SESSION)]


def test_session_is_validated(env):
    _ask({"message": "tfr?", "session": "../../etc"})
    assert env["saved"][-1][2] == ""
    _ask({"message": "tfr?", "session": SESSION.upper()})
    assert env["saved"][-1][2] == SESSION


def test_watch_request_ends_with_a_proposal(env):
    ev = _events(_ask({"message": "watch UA1234"}).text)
    prop = [e for e in ev if e["type"] == "proposal"]
    assert prop and prop[0]["action"] == "watch.flight.add" and prop[0]["identifier"] == "UAL1234"
    assert [e["type"] for e in ev][-1] == "done"


def test_no_proposal_without_watch_words(env):
    ev = _events(_ask({"message": "where is UA1234"}).text)
    assert not [e for e in ev if e["type"] == "proposal"]


@pytest.mark.parametrize("name,used,notice", [
    ("corporatetraveldc-pi5-route-impact", "corporatetraveldc-pi5-route-impact", False),
    ("corporatetraveldc-pi5-ops-brief", None, True),
    ("gemma3:4b", None, True),
])
def test_model_allowlist(env, name, used, notice):
    ev = _events(_ask({"message": "tfr?", "model": name}).text)
    assert env["model"] == (used or rm.OLLAMA_CHAT_MODEL)
    assert bool([e for e in ev if e["type"] == "notice"]) is notice


def test_first_token_deadline_falls_back_to_the_facts(env, monkeypatch):
    async def slow(system, messages, model=None):
        yield f"data: {json.dumps({'type': 'model_info', 'model': model})}\n\n"
        await asyncio.sleep(5)
        yield f"data: {json.dumps({'type': 'text', 'text': 'late'})}\n\n"

    monkeypatch.setattr(rm, "_llm_stream", slow)
    monkeypatch.setattr(rm, "ASK_FIRST_TOKEN_S", 0.2)
    ev = _events(_ask({"message": "tfr?"}).text)
    kinds = [e["type"] for e in ev]
    assert "fallback" in kinds and "text" not in kinds and kinds[-1] == "done"
    assert "TFRs active: 1" in env["saved"][-1][1]


def test_no_llm_without_facts_sends_the_data(env, monkeypatch):
    async def none(system, messages, model=None):
        yield f"data: {json.dumps({'type': 'no_llm'})}\n\n"

    monkeypatch.setattr(rm, "_llm_stream", none)
    ev = _events(_ask({"message": "anything new?"}).text)
    fb = [e for e in ev if e["type"] == "fallback"][0]
    assert "TFRS: 1 active" in fb["text"]


def test_capabilities_trusted_only(env):
    c = TestClient(rm.app)
    assert c.get("/api/ask/capabilities").status_code == 404
    cap = c.get("/api/ask/capabilities", headers=TRUSTED).json()
    assert "corporatetraveldc-pi5-chat" in cap["models"]
    assert "corporatetraveldc-pi5-ops-brief" not in cap["models"]
    assert cap["history"] == "session" and cap["watch_add"] == "propose"


def test_history_endpoints_are_per_session(monkeypatch):
    seen = {}
    monkeypatch.setattr(rm, "_is_trusted", lambda request: True)
    monkeypatch.setattr(rm, "_chat_load_history", lambda limit, session: (seen.__setitem__("get", session), [])[1])
    monkeypatch.setattr(rm, "_chat_clear", lambda session: seen.__setitem__("del", session))
    c = TestClient(rm.app)
    c.get(f"/api/chat/history?session={SESSION}")
    c.delete(f"/api/chat/history?session={SESSION}")
    assert seen == {"get": SESSION, "del": SESSION}


def test_flight_reads_use_the_service_token_and_pass_never_the_client_auth(monkeypatch):
    seen = []

    class FakeResp:
        status_code = 200

        def json(self):
            return {}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None, headers=None):
            seen.append((url, dict(params or {}), dict(headers or {})))
            return FakeResp()

    monkeypatch.setattr(rm, "RUNNER_ENRICHED_TOKEN", "svc-token")
    monkeypatch.setattr(rm, "_withheld_pass", lambda request: "ctdc_aircraft_" + "A" * 32)
    monkeypatch.setattr(rm.httpx, "AsyncClient", FakeClient)

    class Req:
        headers = {"Authorization": "Bearer admin-token"}

    rt = rm.ask_intents.route("ETA for UA1234")
    asyncio.run(rm._ask_flight(Req(), rt))
    paths = sorted(u.rsplit("/api/", 1)[1] for u, _, _ in seen)
    assert paths == ["v1/flightplan/UAL1234", "v1/flights/UAL1234/assignments",
                     "v1/swim/last-leg", "v1/watchlist"]
    for url, params, headers in seen:
        assert headers["Authorization"] == "Bearer svc-token"
        assert headers[rm.WITHHELD_HEADER].startswith("ctdc_aircraft_")
        if url.endswith("/watchlist"):
            assert params == {"include": "eta"}


def test_no_watchlist_read_unless_eta_or_watch(monkeypatch):
    seen = []

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None, headers=None):
            seen.append(url)
            raise RuntimeError("offline")

    monkeypatch.setattr(rm.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(rm, "_withheld_pass", lambda request: "")

    class Req:
        headers = {}

    lines, known = asyncio.run(rm._ask_flight(Req(), rm.ask_intents.route("where is UA1234")))
    assert not any(u.endswith("/watchlist") for u in seen)
    assert lines == ["UAL1234: No aircraft available"] and not known["available"]
