"""2026-12-27 (operator): one-week thinking A/B on the background jobs. Checks the day rule, the kill switch,
the request changes, the no-answer rerun and the ledger line."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os

import httpx
import pytest

from common import llama_pool, llm, thinking_trial as tt

DAY = dt.date(2026, 12, 29)


def test_window_and_personas():
    p = "transport-digest"
    assert tt.mode_for(p, dt.date(2026, 12, 27)) == "off"          # before the window
    assert tt.mode_for(p, tt.TRIAL_END) == "off"                    # end is exclusive
    assert tt.mode_for("ops-brief", DAY) == "off"                   # operational briefs never think
    assert tt.mode_for("ep-advance", DAY) == "off"
    assert tt.mode_for("route-impact", DAY) == "off"                # hot lane
    assert tt.mode_for(None, DAY) == "off"


def test_each_persona_alternates_and_the_days_are_split():
    days = [tt.TRIAL_START + dt.timedelta(days=i) for i in range(7)]
    for p in tt.TRIAL_PERSONAS:
        modes = [tt.mode_for(p, d) for d in days]
        assert all(a != b for a, b in zip(modes, modes[1:])), p   # strict day-by-day alternation
    for d in days:
        n = sum(tt.mode_for(p, d) == "think" for p in tt.TRIAL_PERSONAS)
        assert 0 < n < len(tt.TRIAL_PERSONAS)                     # never all jobs thinking on one day


def test_off_file_stops_thinking(tmp_path):
    p = next(x for x in sorted(tt.TRIAL_PERSONAS) if tt.mode_for(x, DAY) == "think")
    os.makedirs(tt.state_dir(), exist_ok=True)
    open(tt.off_file(), "w").close()
    assert tt.mode_for(p, DAY) == "off"


@pytest.fixture
def wired(monkeypatch):
    sent = []
    state = {"replies": []}
    monkeypatch.setattr(llm, "_verify_before_inference", lambda m: None)
    monkeypatch.setattr("common.personas.build_system_prompt", lambda k: "sys")
    monkeypatch.delenv("CTDC_LLM_LANE", raising=False)

    def post(url, json, timeout):
        sent.append((json, timeout))
        msg = state["replies"].pop(0) if state["replies"] else {"content": "ok"}
        return httpx.Response(200, json={"choices": [{"message": msg, "finish_reason": "stop"}],
                                         "timings": {"prompt_n": 10, "predicted_n": 5}},
                              request=httpx.Request("POST", url))
    monkeypatch.setattr(llm.httpx, "post", post)

    @contextlib.contextmanager
    def lock(persona_key):
        yield llama_pool.LLAMA_PORT
    monkeypatch.setattr(llama_pool, "long_runner_lock", lock)
    return sent, state


def _use(monkeypatch, persona, mode):
    monkeypatch.setattr("common.personas.persona_key_for", lambda m: persona)
    monkeypatch.setattr(tt, "mode_for", lambda k, today=None: mode)
    monkeypatch.setattr(tt, "in_trial", lambda k, today=None: True)


def _ledger():
    d = tt.ledger_dir()
    lines = []
    for f in sorted(os.listdir(d)):
        lines += [json.loads(x) for x in open(os.path.join(d, f))]
    return lines


def test_think_call_asks_for_thinking_with_more_tokens_and_time(wired, monkeypatch):
    sent, state = wired
    _use(monkeypatch, "transport-digest", "think")
    state["replies"] = [{"content": "answer", "reasoning_content": "working"}]
    r = llm.ollama_post_with_retry({"model": "m", "prompt": "p", "options": {"num_predict": 300}}, timeout=100)
    body, timeout = sent[0]
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert body["max_tokens"] == 300 + tt.THINK_EXTRA_TOKENS
    assert timeout == 100 + tt.THINK_EXTRA_TIMEOUT_S
    assert r.json()["response"] == "answer"
    e = _ledger()[-1]
    assert e["mode"] == "think" and e["final"]["think_chars"] == 7 and e["request"]["max_tokens"] == 300
    assert e["think_fallback"] is False


def test_off_call_asks_for_no_thinking(wired, monkeypatch):
    sent, _ = wired
    _use(monkeypatch, "transport-digest", "off")
    llm.ollama_post_with_retry({"model": "m", "prompt": "p", "options": {"num_predict": 300}}, timeout=100)
    body, timeout = sent[0]
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["max_tokens"] == 300 and timeout == 100
    assert _ledger()[-1]["mode"] == "off"


def test_thinking_with_no_answer_reruns_once_with_thinking_off(wired, monkeypatch):
    sent, state = wired
    _use(monkeypatch, "transport-digest", "think")
    state["replies"] = [{"content": "", "reasoning_content": "x" * 50}, {"content": "plain answer"}]
    r = llm.ollama_post_with_retry({"model": "m", "prompt": "p", "options": {"num_predict": 300}}, timeout=100)
    assert len(sent) == 2
    assert sent[1][0]["chat_template_kwargs"] == {"enable_thinking": False}
    assert sent[1][0]["max_tokens"] == 300 and sent[1][1] == 100
    assert r.json()["response"] == "plain answer"
    e = _ledger()[-1]
    assert e["think_fallback"] is True and e["first"]["answer_chars"] == 0 and e["final"]["answer_chars"] == 12


def test_non_trial_persona_writes_no_ledger(wired, monkeypatch):
    sent, _ = wired
    monkeypatch.setattr("common.personas.persona_key_for", lambda m: "ops-brief")
    llm.ollama_post_with_retry({"model": "m", "prompt": "p"}, timeout=100)
    assert sent[0][0]["chat_template_kwargs"] == {"enable_thinking": False}
    assert not os.path.isdir(tt.ledger_dir())


def test_ledger_failure_never_breaks_the_call(wired, monkeypatch):
    sent, _ = wired
    _use(monkeypatch, "transport-digest", "off")
    monkeypatch.setenv("CTDC_THINKING_TRIAL_DIR", "/proc/no-such-dir")
    r = llm.ollama_post_with_retry({"model": "m", "prompt": "p"}, timeout=100)
    assert r.json()["response"] == "ok"
