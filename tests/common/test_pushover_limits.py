"""common.pushover (2026-12-12): emergency sends fit Pushover's title/message limits, and a refusal logs
Pushover's own error list instead of a bare 400 (every send on 12-11/12-12 failed with no reason logged)."""
from __future__ import annotations

import logging

from common import pushover


class _Resp:
    def __init__(self, code, payload):
        self.status_code = code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def _setup(monkeypatch, resp, cb=""):
    sent = {}

    def fake_post(url, data, timeout):
        sent.update(data)
        return resp
    monkeypatch.setattr(pushover, "_TOKEN", "test-token")
    monkeypatch.setattr(pushover, "_USER", "test-user")
    monkeypatch.setattr(pushover, "_CBNUM", cb)
    monkeypatch.setattr(pushover.requests, "post", fake_post)
    return sent


def test_long_title_and_message_are_trimmed_to_the_limits(monkeypatch):
    sent = _setup(monkeypatch, _Resp(200, {"status": 1, "receipt": "r"}), cb="callback-placeholder")
    assert pushover.send_emergency("T" * 400, "M" * 5000) is True
    assert len(sent["title"]) == pushover.TITLE_MAX and sent["title"].endswith("…")
    assert len(sent["message"]) <= pushover.MESSAGE_MAX
    assert sent["message"].endswith("Not acknowledged? Call: callback-placeholder")


def test_short_text_is_unchanged(monkeypatch):
    sent = _setup(monkeypatch, _Resp(200, {"status": 1, "receipt": "r"}))
    assert pushover.send_emergency("TFR", "short body") is True
    assert sent["title"] == "TFR" and sent["message"] == "short body"


def test_refusal_logs_pushovers_reason(monkeypatch, caplog):
    _setup(monkeypatch, _Resp(400, {"status": 0, "errors": ["message cannot be longer than 1024 characters"]}))
    with caplog.at_level(logging.ERROR, logger="common.pushover"):
        assert pushover.send_emergency("TFR", "body") is False
    assert "message cannot be longer than 1024 characters" in caplog.text
    assert "test-token" not in caplog.text and "test-user" not in caplog.text


def test_refusal_without_json_logs_the_status(monkeypatch, caplog):
    _setup(monkeypatch, _Resp(400, None))
    with caplog.at_level(logging.ERROR, logger="common.pushover"):
        assert pushover.send_emergency("TFR", "body") is False
    assert "HTTP 400" in caplog.text


def test_expire_never_exceeds_pushovers_cap():
    assert pushover._EXPIRE <= 10800
