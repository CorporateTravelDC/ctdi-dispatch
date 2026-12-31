"""2026-12-31 (operator): the SDK canary reports accidental blocks of app SDKs by ntfy and email, with a one-name
carve-out. Every SDK is covered by the deep-CNAME check; families add canary probes."""
from __future__ import annotations

import importlib.util
import json
import types
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def load_mod():
    spec = importlib.util.spec_from_file_location("sdk_canary", REPO / "scripts/sdk_canary.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


FAMILY = {"families": [{
    "name": "demo", "suffixes": ["app.example"],
    "canaries": ["m.app.example"], "cname_targets": ["edge.app.example"],
    "intended_blocks": ["tele.app.example"],
}]}


def setup(tmp_path, monkeypatch, rows=(), answered=(), dig=None):
    m = load_mod()
    fam = tmp_path / "families.json"
    fam.write_text(json.dumps(FAMILY))
    dig = dig or {}

    def fake_run(args, **k):
        name = args[-2]
        upstream = any(a.startswith("-p") for a in args)
        out = dig.get((name, "up" if upstream else "ph"), "")
        return types.SimpleNamespace(stdout=out, returncode=0, stderr="")

    monkeypatch.setattr(m.subprocess, "run", fake_run)

    def query(sql):
        if "status IN (2, 3" in sql:
            return list(answered)
        return list(rows)

    sent = []
    cfg = {"SDK_CANARY_FAMILIES": str(fam)}
    return m, cfg, query, (lambda msg, title, prio, email: sent.append((title, msg, prio, email))), sent


def test_cname_block_of_any_sdk_alerts_once_with_chain_and_exact_carve_out(tmp_path, monkeypatch):
    m, cfg, q, send, sent = setup(
        tmp_path, monkeypatch, rows=["gw.other.example|10|40|1"],
        dig={("gw.other.example", "up"): "dgw.cdn.example.\n192.0.2.10\n"})
    state = {}
    m.run(cfg, state, 1000.0, q, send)
    cname = [s for s in sent if "blocked by CNAME" in s[0]]
    assert len(cname) == 1
    title, msg, prio, email = cname[0]
    assert "gw.other.example -> dgw.cdn.example" in msg
    assert 'sudo pihole allow gw.other.example --comment "sdk canary carve out"' in msg
    assert "dgw.cdn.example --comment" not in msg          # never the shared target
    assert prio == 4 and email is True
    m.run(cfg, state, 2000.0, q, send)                      # same name, same day: no second alert
    assert len([s for s in sent if "blocked by CNAME" in s[0]]) == 1
    m.run(cfg, state, 1000.0 + 86400, q, send)              # next day: alert again
    assert len([s for s in sent if "blocked by CNAME" in s[0]]) == 2


def test_family_name_block_is_priority_5_but_deliberate_blocks_are_quiet(tmp_path, monkeypatch):
    m, cfg, q, send, sent = setup(tmp_path, monkeypatch, rows=["api.app.example|1|3|1", "tele.app.example|5|90|1"])
    m.run(cfg, {}, 1000.0, q, send)
    titles = [s[0] for s in sent]
    assert "SDK canary: demo name blocked" in titles
    assert not any("tele.app.example" in s[1] for s in sent)
    assert [s[2] for s in sent if s[0] == "SDK canary: demo name blocked"] == [5]


def test_probe_finds_a_blocked_shared_target_with_every_device_idle(tmp_path, monkeypatch):
    m, cfg, q, send, sent = setup(
        tmp_path, monkeypatch,
        dig={("edge.app.example", "ph"): "0.0.0.0\n", ("m.app.example", "ph"): "192.0.2.20\n"})
    state = {}
    m.run(cfg, state, 1000.0, q, send)
    probe = [s for s in sent if "shared target blocked" in s[0]]
    assert len(probe) == 1 and probe[0][2] == 5 and "every name behind it" in probe[0][1]
    assert not any("canary blocked" in s[0] for s in sent)
    m.run(cfg, state, 1100.0, q, send)                      # inside the probe interval: no new probe
    assert len([s for s in sent if "shared target blocked" in s[0]]) == 1


def test_no_answer_is_unknown_not_blocked(tmp_path, monkeypatch):
    m, cfg, q, send, sent = setup(tmp_path, monkeypatch)
    m.run(cfg, {}, 1000.0, q, send)
    assert sent == []


def test_new_family_names_digest_after_the_baseline_without_email(tmp_path, monkeypatch):
    m, cfg, q, send, sent = setup(tmp_path, monkeypatch, answered=["m.app.example"])
    state = {}
    m.run(cfg, state, 1000.0, q, send)
    assert sent == []                                       # first run: baseline only
    q2 = lambda sql: ["new.app.example", "m.app.example"] if "status IN (2, 3" in sql else []
    m.run(cfg, state, 1200.0, q2, send)
    assert len(sent) == 1 and "new.app.example" in sent[0][1] and sent[0][3] is False and sent[0][2] == 3


def test_flood_cap_holds_extra_findings_in_one_summary(tmp_path, monkeypatch):
    rows = [f"s{i}.other.example|9|1|1" for i in range(9)]
    m, cfg, q, send, sent = setup(tmp_path, monkeypatch, rows=rows)
    cfg["SDK_CANARY_MAX_ALERTS"] = "6"
    m.run(cfg, {}, 1000.0, q, send)
    assert len([s for s in sent if "blocked by CNAME" in s[0]]) == 6
    assert any(s[0] == "SDK canary: more findings held" for s in sent)


def test_untrusted_names_never_reach_a_command(tmp_path, monkeypatch):
    m, cfg, q, send, sent = setup(tmp_path, monkeypatch, rows=["bad;rm -rf.example|10|1|1", "UPPER.Other.Example|10|1|1"])
    m.run(cfg, {}, 1000.0, q, send)
    assert all(";" not in s[1] for s in sent)
    assert any("upper.other.example" in s[1] for s in sent)


def test_disabled_does_nothing(tmp_path, monkeypatch):
    m, cfg, q, send, sent = setup(tmp_path, monkeypatch, rows=["gw.other.example|10|1|1"])
    cfg["SDK_CANARY_ENABLED"] = "false"
    assert m.run(cfg, {}, 1000.0, q, send) == "disabled"
    assert sent == []


def test_watch_runs_the_canary_even_when_the_watch_fails(monkeypatch):
    spec = importlib.util.spec_from_file_location("daw", REPO / "scripts/dns-anomaly-watch.py")
    w = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(w)
    calls = []
    monkeypatch.setattr(w, "watch_main", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(w, "sdk_canary_pass", lambda: calls.append("canary"))
    try:
        w.main()
    except RuntimeError:
        pass
    else:
        raise AssertionError("the watch error must still surface")
    assert calls == ["canary"]


def test_email_uses_the_operator_address_header(monkeypatch):
    spec = importlib.util.spec_from_file_location("daw2", REPO / "scripts/dns-anomaly-watch.py")
    w = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(w)
    seen = {}
    monkeypatch.setattr(w.urllib.request, "urlopen", lambda req, timeout: seen.update(dict(req.header_items())))
    w.ntfy_alert({"OPERATOR_EMAIL": "ops@example.org"}, "m", "t", priority=5, email=True)
    assert seen.get("X-email") == "ops@example.org"
    seen.clear()
    w.ntfy_alert({"OPERATOR_EMAIL": "ops@example.org"}, "m", "t", priority=4)
    assert "X-email" not in seen


def test_families_file_ships_uber_as_the_first_family():
    data = json.loads((REPO / "config/sdk-canary/families.json").read_text())
    uber = [f for f in data["families"] if f["name"] == "uber"][0]
    assert "frontends-cloud.uber.com" in uber["cname_targets"]
    assert not set(uber["cname_targets"]) & set(uber["intended_blocks"])
    # 2026-12-31 (operator): vehicles.uber.com is a deliberate block again, so it is no longer a canary
    assert "vehicles.uber.com" in uber["intended_blocks"]
    assert "vehicles.uber.com" not in uber["canaries"]
    assert "tc2.uber.com" in uber["intended_blocks"]
    assert "cn-dc1.uber.com" in uber["intended_blocks"]
