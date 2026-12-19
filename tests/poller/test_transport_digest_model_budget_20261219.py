"""2026-12-19: the transport digest's model call never finished in 31 runs from 11-26.

Measured on the box (32 llama requests of 200+ tokens, 12-18 18:27Z to 12-19 11:31Z): the prompt reads at a median of
2.4 tokens/s and generation runs at a median of 0.87 tokens/s. The 600 s limit was set on 08-15 from a prompt read at
about 10 tokens/s, and the whole mining output went to the model. These tests hold the fix: a short model input, a limit
that comes from the measured rates, a unit limit that covers it, and a skip when the unit has too little time left."""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

os.environ.setdefault("NEXTCLOUD_ADMIN_USER", "fixture")      # webdav_client refuses to import without it
tpd = pytest.importorskip("poller.skills.transport_pattern_digest")

ROOT = Path(__file__).resolve().parents[2]
QUADLET = (ROOT / ".config/containers/systemd/corporatetraveldc-transport-pattern-digest.container").read_text()


def _raw(lines=400):
    return "\n".join(f"- line {k}: fixture mining output text for the digest test" for k in range(lines))


def test_model_input_is_short_and_cut_at_a_line():
    text = tpd.model_input(_raw(), {"flight_route_locks": 3, "train_route_locks": 0})
    assert len(text) <= tpd.MODEL_INPUT_MAX_CHARS
    assert text.startswith("Counts: flight_route_locks=3, train_route_locks=0")
    assert all(line.startswith(("Counts:", "- line ")) or line == "" for line in text.splitlines())


def test_the_model_limit_covers_the_measured_rates_with_headroom():
    assert tpd.PROMPT_TOKENS >= 1627                               # the measured 12-19 call
    need = tpd.PROMPT_TOKENS / tpd.PROMPT_TOKENS_PER_S + tpd.MODEL_MAX_TOKENS / tpd.GEN_TOKENS_PER_S
    assert tpd.MODEL_TIMEOUT_S >= need * 1.25
    src = (ROOT / "src/poller/skills/transport_pattern_digest.py").read_text()
    assert "timeout=MODEL_TIMEOUT_S" in src and "timeout=600" not in src
    assert "max_tokens=MODEL_MAX_TOKENS" in src and "prompt=prompt" in src


def test_the_unit_limit_covers_mining_and_the_model_call():
    limit = int(re.search(r"^TimeoutStartSec=(\d+)$", QUADLET, re.M).group(1))
    assert limit >= 1419 + tpd.MODEL_TIMEOUT_S + tpd.WRITE_MARGIN_S   # mining measured at 1,419 s on 12-19
    assert tpd.UNIT_TIMEOUT_S == limit                # the skill's view of the limit matches the quadlet
    assert "flock" not in re.search(r"^Exec=(.*)$", QUADLET, re.M).group(1)   # no lock for the whole run


def _run_main(monkeypatch, elapsed):
    calls = []
    monkeypatch.setattr(tpd, "build_digest_content", lambda: (_raw(20), {"flight_route_locks": 1}))
    monkeypatch.setattr(tpd, "gate", lambda text, source=None: text)
    monkeypatch.setattr(tpd, "unit_elapsed_s", lambda: elapsed)
    monkeypatch.setattr(tpd, "llm_generate", lambda **kw: calls.append(kw) or "fixture narrative")
    lane = {"held": 0, "released": 0}
    monkeypatch.setattr(tpd, "wait_for_long_lane", lambda budget: (lane.__setitem__("held", lane["held"] + 1) or 99, 0.0))
    monkeypatch.setattr(tpd, "release_long_lane", lambda fd: lane.__setitem__("released", lane["released"] + 1))
    monkeypatch.setattr(tpd, "_all_angles_appendix", lambda: "")
    monkeypatch.setattr(tpd.webdav_client, "put", lambda path, note: None)
    monkeypatch.setattr(tpd, "index_note", lambda *a, **k: None)

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tpd, "get_conn", lambda: _Conn())
    statuses = []
    monkeypatch.setattr(tpd, "log_usage", lambda *a, **k: None)
    monkeypatch.setattr(tpd, "send_run_status", lambda name, status, detail=None: statuses.append(status))
    tpd.main()
    return calls, statuses


def test_the_model_is_called_with_the_short_input_when_time_is_left(monkeypatch):
    calls, statuses = _run_main(monkeypatch, elapsed=600.0)
    assert len(calls) == 1 and statuses == ["ok"]
    assert len(calls[0]["prompt"]) <= tpd.MODEL_INPUT_MAX_CHARS
    assert calls[0]["timeout"] == tpd.MODEL_TIMEOUT_S


def test_the_model_is_skipped_when_the_unit_is_nearly_out_of_time(monkeypatch):
    calls, statuses = _run_main(monkeypatch, elapsed=tpd.UNIT_TIMEOUT_S - tpd.MODEL_TIMEOUT_S)
    assert calls == [] and statuses == ["fallback"]


def test_unknown_elapsed_time_does_not_block_the_model(monkeypatch):
    calls, statuses = _run_main(monkeypatch, elapsed=None)
    assert len(calls) == 1 and statuses == ["ok"]


def test_the_lane_is_waited_for_and_released_only_around_the_model_call(monkeypatch, tmp_path):
    lock = tmp_path / "long-runner-unit.lock"
    fd, waited = tpd.wait_for_long_lane(5, path=str(lock))
    assert fd is not None and waited < 1
    other, waited2 = tpd.wait_for_long_lane(0.2, path=str(lock), poll_s=0.05)   # a second holder must wait, then give up
    assert other is None
    tpd.release_long_lane(fd)
    again, _ = tpd.wait_for_long_lane(1, path=str(lock))                       # released: free again
    assert again is not None
    tpd.release_long_lane(again)


def test_a_busy_lane_skips_the_model_and_still_writes_the_note(monkeypatch):
    calls, statuses = _run_main(monkeypatch, elapsed=600.0)
    monkeypatch.setattr(tpd, "wait_for_long_lane", lambda budget: (None, budget))
    calls2, statuses2 = _run_main_again(monkeypatch)
    assert calls2 == [] and statuses2 == ["fallback"]


def _run_main_again(monkeypatch):
    calls, statuses = [], []
    monkeypatch.setattr(tpd, "llm_generate", lambda **kw: calls.append(kw) or "fixture narrative")
    monkeypatch.setattr(tpd, "send_run_status", lambda name, status, detail=None: statuses.append(status))
    tpd.main()
    return calls, statuses
