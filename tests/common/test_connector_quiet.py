"""common.connector_quiet (2026-12-13): every enabled connector's newest session; unlinked / revoked / dormant / quiet
pushed once per connector, state and UTC day; disabled and "off" connectors ignored; the link keeper's own states left
to it; per-connector quiet hours from config."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from common import connector_quiet as cq
from common import gateway_hold as gh
from common import platform_sentinels as ps
from common import push_policy_registry as reg

NOW = 1_795_000_000.0
H = 3600.0
REPO = Path(__file__).resolve().parents[2]


class FakeGW:
    def __init__(self, connectors, sessions):
        self.c, self.s = connectors, sessions

    def connector_list(self):
        return [dict(c) for c in self.c]

    def status(self, slug=None):
        return [dict(r) for r in self.s if r["slug"] == slug]     # newest first, like agent_gateway.status


def conn(slug, account=None, vendor="anthropic", disabled=None):
    return {"slug": slug, "account": account or f"ctdc-agent-test-{slug}", "vendor": vendor, "disabled_at": disabled}


def sess(slug, status="active", last=NOW - H):
    return {"id": f"cx_{slug}", "slug": slug, "account": f"ctdc-agent-test-{slug}", "status": status,
            "created_at": NOW - 90 * 24 * H, "last_call_at": last, "last_renewal_at": last, "hold_until": None}


@pytest.fixture
def env(tmp_path, monkeypatch):
    pushes = []
    monkeypatch.setattr(cq, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(ps, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(ps, "push", lambda kind, msg, **kw: pushes.append({"kind": kind, "msg": msg, **kw}) or True)
    monkeypatch.setattr(gh, "WATCH", [])
    monkeypatch.setattr(gh, "QUIET_H", {})
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"quiet_hours": {}, "off": []}))
    monkeypatch.setattr(cq, "CONFIG", cfg)
    return {"pushes": pushes, "cfg": cfg}


def states(gw, now=NOW):
    return {r["slug"]: r["state"] for r in cq.assess(gw, now)}


def test_every_state_is_classified_from_the_newest_session(env):
    gw = FakeGW([conn("a"), conn("b"), conn("c"), conn("d"), conn("e"), conn("f")],
                [sess("a"), sess("b", "revoked"), sess("c", "dormant"), sess("d", last=NOW - 30 * H),
                 sess("e", "held", last=NOW - 30 * H)])
    assert states(gw) == {"a": "ok", "b": "revoked", "c": "dormant", "d": "quiet", "e": "quiet", "f": "unlinked"}


def test_newest_session_wins_over_an_older_live_one(env):
    gw = FakeGW([conn("a")], [sess("a", "revoked"), sess("a", "active")])
    assert states(gw) == {"a": "revoked"}


def test_disabled_and_off_connectors_are_ignored(env):
    env["cfg"].write_text(json.dumps({"quiet_hours": {}, "off": ["b"]}))
    gw = FakeGW([conn("a", disabled=NOW - H), conn("b")], [sess("a", "revoked"), sess("b", "dormant")])
    assert cq.assess(gw, NOW) == []


def test_per_connector_quiet_hours_and_zero_means_no_quiet_check(env):
    env["cfg"].write_text(json.dumps({"quiet_hours": {"a": 48, "b": 0}, "off": []}))
    gw = FakeGW([conn("a"), conn("b"), conn("c")],
                [sess("a", last=NOW - 30 * H), sess("b", last=NOW - 300 * H), sess("c", last=NOW - 27 * H)])
    assert states(gw) == {"a": "ok", "b": "ok", "c": "quiet"}


def test_each_state_pushes_once_per_utc_day_and_again_the_next_day(env):
    gw = FakeGW([conn("a")], [sess("a", "dormant")])
    cq.run(NOW, gw); cq.run(NOW + H, gw)
    assert [p["kind"] for p in env["pushes"]] == ["connector_quiet"]
    assert env["pushes"][0]["priority"] == 4 and env["pushes"][0]["detail"]["slug"] == "a"
    cq.run(NOW + 26 * H, gw)
    assert len(env["pushes"]) == 2


def test_push_says_what_to_run_and_never_carries_ids(env):
    gw = FakeGW([conn("claude-ea", account="ctdc-agent-anthropic-claude-ea"), conn("cloudy", vendor="anthropic")],
                [sess("claude-ea", "revoked"), sess("cloudy", "dormant")])
    cq.run(NOW, gw)
    msgs = {p["detail"]["slug"]: p["msg"] for p in env["pushes"]}
    assert "agent-gateway.sh status claude-ea" in msgs["claude-ea"]
    assert "scripts/relink/ctdc-agent-anthropic-claude-ea.sh" in msgs["claude-ea"]
    assert "reconnect connector cloudy" in msgs["cloudy"] and "hold cloudy --days 90" in msgs["cloudy"]
    assert not any("cx_" in m for m in msgs.values())


def test_states_the_link_keeper_reports_are_left_to_it(env, monkeypatch):
    monkeypatch.setattr(gh, "WATCH", ["kept"])
    monkeypatch.setattr(gh, "QUIET_H", {"kept": 30})
    gw = FakeGW([conn("kept"), conn("other")], [sess("kept", "revoked"), sess("other", "revoked")])
    cq.run(NOW, gw)
    assert [p["detail"]["slug"] for p in env["pushes"]] == ["other"]
    gw = FakeGW([conn("kept")], [sess("kept", "dormant")])          # dormant is not a keeper state: reported here
    cq.run(NOW, gw)
    assert env["pushes"][-1]["detail"]["slug"] == "kept"


def test_dry_run_pushes_nothing_and_keeps_no_state(env):
    gw = FakeGW([conn("a")], [sess("a", "dormant")])
    assert [d["slug"] for d in cq.run(NOW, gw, push=False)] == ["a"]
    assert env["pushes"] == [] and not cq.STATE.exists()


def test_registered_kind_units_and_config():
    assert reg.resolve("platform_ops", "connector_quiet") is not None
    svc = (REPO / ".config/systemd/user/corporatetraveldc-connector-quiet-sentinel.service").read_text()
    tim = (REPO / ".config/systemd/user/corporatetraveldc-connector-quiet-sentinel.timer").read_text()
    assert "platform-sentinel.py connector-quiet run" in svc and "OnCalendar=*-*-* *:35:00" in tim
    assert "Requires=" not in tim.split("[Timer]")[0].replace("# no Requires=", "")
    cfg = json.loads((REPO / "config/agent-gateway/connector-quiet.json").read_text())
    assert cfg["quiet_hours"]["chatgpt"] == 0
