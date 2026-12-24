"""The outside public record of a flow event (common.wayback_save, operator 2026-12-24). No network: every request
goes to a fake. Airports QAA/QBB and centre QZZ are placeholders. Advisory numbers, times and snapshots are made up."""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
from pathlib import Path

import httpx
import pytest

from common import flow_alerts as fa
from common import nas_disruption as nd
from common import nas_infra
from common import push_policy
from common import push_policy_registry as reg
from common import wayback_save as wb
from shared import ssrf_guard

ROOT = Path(__file__).resolve().parents[2]
T = dt.datetime(2026, 11, 17, 18, 25, tzinfo=dt.timezone.utc).timestamp()
SNAP = "https://web.archive.org/web/20261117182500/https://www.fly.faa.gov/adv/adv_list"


class Resp:
    def __init__(self, code=200, headers=None, body=None):
        self.status_code = code
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._body = body

    def json(self):
        return self._body


@pytest.fixture
def net(monkeypatch):
    """A fake Save Page Now. Each call is recorded. `answers` is a list of Resp (the last one repeats)."""
    calls = []
    answers = [Resp(200, {"Content-Location": "/web/20261117182500/https://www.fly.faa.gov/adv/adv_list"})]

    def get(url, headers, timeout):
        calls.append({"url": url, "headers": dict(headers), "timeout": timeout})
        return answers[min(len(calls) - 1, len(answers) - 1)]

    monkeypatch.setattr(wb, "HTTP_GET", get)
    monkeypatch.setattr(wb, "LOAD1", lambda: 5.0)
    monkeypatch.setattr(wb, "GUARD_STATE", Path("/nonexistent/guard.json"))
    monkeypatch.setenv("LOAD_BASELINE_DISABLE", "1")
    monkeypatch.setenv("WAYBACK_SAVE_ENABLED", "1")
    return calls, answers


def ev(key="flow:GS:QAA:new:p1", entity="flow:GS:QAA", urls=None):
    return {"event_key": key, "entity": entity, "urls": urls or [wb.NAS_STATUS_URL, wb.ADV_LIST_URL]}


def ledger():
    p = Path(__import__("os").environ["WAYBACK_LEDGER"])
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_off_by_default_sends_and_queues_nothing(monkeypatch):
    called = []
    monkeypatch.setattr(wb, "HTTP_GET", lambda *a: called.append(a))
    assert wb.enabled() is False
    assert wb.run_pass([ev()], T) == {"enabled": False}
    for v in ("0", "true", "yes", ""):
        monkeypatch.setenv("WAYBACK_SAVE_ENABLED", v)
        assert wb.run_pass([ev()], T) == {"enabled": False}
    assert called == [] and ledger() == []
    assert not Path(__import__("os").environ["WAYBACK_STATE"]).exists()
    assert nas_infra._try_wayback([], T) == {"enabled": False}


@pytest.mark.parametrize("url", [wb.NAS_STATUS_URL, wb.ADV_LIST_URL,
                                 "https://www.fly.faa.gov/adv/adv_otherdis?adv_date=11172026&advn=2"])
def test_allowlisted_urls_pass(url):
    assert wb.check_url(url) == url


@pytest.mark.parametrize("url", [
    "http://nasstatus.faa.gov/api/airport-status-information",          # not https
    "https://nasstatus.faa.gov.example.org/api/airport-status-information",
    "https://example.org/api/airport-status-information",
    "https://www.faa.gov/rss.xml",                                        # an FAA host, but not on the list
    "https://nasstatus.faa.gov/api/other",
    "https://nasstatus.faa.gov/api/airport-status-information?x=1",
    "https://nasstatus.faa.gov:8443/api/airport-status-information",
    "https://u:p" + "@" + "nasstatus.faa.gov/api/airport-status-information",   # split: not an address shape
    "https://www.fly.faa.gov/adv/adv_list#top",
    "https://www.fly.faa.gov/adv/adv_otherdis?adv_date=11172026&advn=2&x=QAA",
    "https://www.fly.faa.gov/adv/adv_otherdis?adv_date=2026-11-17&advn=2",
    "not a url",
])
def test_a_url_off_the_allowlist_is_refused_and_never_sent(net, url):
    calls, _ = net
    with pytest.raises(wb.Refused):
        wb.check_url(url)
    rep = wb.run_pass([ev(urls=[url])], T)
    assert calls == [] and rep["queued"] == 0
    assert [r["status"] for r in ledger()] == ["refused"]


def test_one_save_per_url_per_event(net, monkeypatch):
    calls, _ = net
    monkeypatch.setenv("WAYBACK_REUSE_MIN", "0")
    wb.run_pass([ev()], T)
    wb.run_pass([ev()], T + 600)                  # the same event again: nothing new
    wb.run_pass([], T + 1200)
    assert [c["url"] for c in calls] == [wb.SAVE_BASE + wb.NAS_STATUS_URL, wb.SAVE_BASE + wb.ADV_LIST_URL]


def test_a_second_event_reuses_a_fresh_snapshot_of_the_same_url(net):
    calls, _ = net
    wb.run_pass([ev()], T)
    rep = wb.run_pass([ev("flow:GDP:QBB:new:p2", "flow:GDP:QBB")], T + 120)
    assert len(calls) == 2 and rep["sent"] == 0 and rep["reused"] == 2
    assert wb.outside_refs_for("flow:GDP:QBB:new:p2") == [SNAP]


def test_hourly_cap(net, monkeypatch):
    calls, _ = net
    monkeypatch.setenv("WAYBACK_MAX_PER_HOUR", "2")
    evs = [ev(f"tmi:adj:QAA:{n}:onset", f"tmi:adj:QAA:{n}", wb.urls_for_blanket(n, T)[:1]) for n in (1, 2, 3)]
    rep = wb.run_pass(evs, T)
    assert len(calls) == 2 and rep["deferred"] == "hourly_cap" and rep["pending"] == 1
    wb.run_pass([], T + 1800)
    assert len(calls) == 2                        # still inside the hour
    wb.run_pass([], T + 3601)
    assert len(calls) == 3 and calls[-1]["url"].endswith("advn=3")


@pytest.mark.parametrize("code", [429, 503])
def test_429_or_5xx_backs_off_for_an_hour_without_a_retry_loop(net, code):
    calls, answers = net
    answers[:] = [Resp(code), Resp(200, {"Content-Location": "/web/20261117192600/" + wb.NAS_STATUS_URL})]
    rep = wb.run_pass([ev()], T)
    assert len(calls) == 1 and rep["deferred"] == "backoff"   # one request, then stop: the second URL waits
    assert wb.run_pass([], T + 1800)["deferred"] == "backoff" and len(calls) == 1
    wb.run_pass([], T + 3601)
    assert len(calls) == 3                        # once more for each URL after the back-off, never a loop
    assert [r["status"] for r in ledger()][0] == ("rate_limited" if code == 429 else "server_error")


def test_a_network_error_backs_off_and_logs_no_detail(net, monkeypatch, caplog):
    calls, _ = net

    def boom(url, headers, timeout):
        calls.append(url)
        raise httpx.ConnectError("secret-looking text " + url)

    monkeypatch.setattr(wb, "HTTP_GET", boom)
    rep = wb.run_pass([ev()], T)
    assert rep["deferred"] == "backoff" and len(calls) == 1
    assert ledger()[0]["status"] == "error:ConnectError"
    assert "secret-looking" not in caplog.text and "secret-looking" not in json.dumps(ledger())


def test_load_gate_and_lockdown_defer(net, monkeypatch, tmp_path):
    calls, _ = net
    monkeypatch.setattr(wb, "LOAD1", lambda: 24.0)               # at the relay bar (fallback 24, baseline off)
    assert wb.run_pass([ev()], T)["deferred"] == "load"
    monkeypatch.setattr(wb, "LOAD1", lambda: 41.0)
    assert wb.run_pass([], T + 600)["deferred"] == "lockdown"
    g = tmp_path / "guard.json"
    g.write_text(json.dumps({"tier": 2}))
    monkeypatch.setattr(wb, "GUARD_STATE", g)
    monkeypatch.setattr(wb, "LOAD1", lambda: 5.0)               # load fell, but the guard still holds LOCKDOWN
    assert wb.run_pass([], T + 1200)["deferred"] == "lockdown"
    assert calls == []
    g.write_text(json.dumps({"tier": 0}))
    assert wb.run_pass([], T + 1800)["sent"] == 2              # the queued event goes once the gate clears


def test_load_gate_follows_the_baseline(net, monkeypatch, tmp_path):
    calls, _ = net
    base = tmp_path / "baseline.json"
    base.write_text(json.dumps({"median_24h": 27.0, "updated_at": T, "count": 288}))
    monkeypatch.delenv("LOAD_BASELINE_DISABLE")
    monkeypatch.setenv("LOAD_BASELINE_STATE", str(base))
    monkeypatch.setenv("LOAD_BASELINE_NOW", str(T))
    monkeypatch.setattr(wb, "LOAD1", lambda: 30.0)               # above the old 24, below 27 + 6
    assert wb.run_pass([ev()], T)["sent"] == 2
    monkeypatch.setattr(wb, "LOAD1", lambda: 33.0)
    assert wb.run_pass([ev("flow:GS:QBB:new:p3", "flow:GS:QBB")], T + 900)["deferred"] == "load"


def test_the_time_budget_defers_the_rest(net, monkeypatch):
    calls, _ = net
    monkeypatch.setenv("WAYBACK_BUDGET_S", "0")
    rep = wb.run_pass([ev()], T)
    assert calls == [] and rep["deferred"] == "budget" and rep["pending"] == 1


def test_each_request_timeout_is_bounded(net):
    calls, _ = net
    wb.run_pass([ev()], T)
    assert all(0 < c["timeout"] <= 10 for c in calls)


@pytest.mark.parametrize("headers", [
    {"Content-Location": "/web/20261117182500/https://www.fly.faa.gov/adv/adv_list"},
    {"Location": SNAP},
    {"Link": '<https://www.fly.faa.gov/adv/adv_list>; rel="original", <' + SNAP + '>; rel="memento"; '
             'datetime="Tue, 17 Nov 2026 18:25:00 GMT"'},
])
def test_snapshot_url_is_recorded_and_returned(net, headers, monkeypatch):
    calls, answers = net
    answers[:] = [Resp(302 if "Location" in headers else 200, headers)]
    monkeypatch.setenv("WAYBACK_REUSE_MIN", "0")
    wb.run_pass([ev(urls=[wb.ADV_LIST_URL])], T)
    assert wb.outside_refs_for("flow:GS:QAA:new:p1") == [SNAP]
    assert wb.refs_for_entity("flow:GS:QAA") == [SNAP]
    r = ledger()[0]
    assert r["status"] == "saved" and r["requested"] == "2026-11-17T18:25:00Z" and r["url"] == wb.ADV_LIST_URL


def test_a_snapshot_off_the_archive_is_not_recorded(net):
    _, answers = net
    answers[:] = [Resp(302, {"Location": "https://example.org/web/20261117182500/x"})]
    wb.run_pass([ev(urls=[wb.ADV_LIST_URL])], T)
    assert wb.outside_refs_for("flow:GS:QAA:new:p1") == [] and ledger()[0]["status"] == "accepted"


def test_the_request_carries_only_the_allowlisted_url(net):
    calls, _ = net
    wb.run_pass([ev()], T)
    for c in calls:
        assert c["url"] in {wb.SAVE_BASE + wb.NAS_STATUS_URL, wb.SAVE_BASE + wb.ADV_LIST_URL}
        assert c["headers"] == {"User-Agent": wb.USER_AGENT}
        assert "QAA" not in c["url"]                              # the event key and the entity never go out


def test_optional_keys_go_in_the_header_only_and_are_never_recorded(net, monkeypatch, caplog):
    calls, answers = net
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("WAYBACK_S3_ACCESS", "testaccess")
    monkeypatch.setenv("WAYBACK_S3_SECRET", "testsecretvalue")
    answers[:] = [Resp(200, {}, {"url": wb.NAS_STATUS_URL, "job_id": "spn2-test-job"})]
    wb.run_pass([ev(urls=[wb.NAS_STATUS_URL])], T)
    assert calls[0]["headers"]["Authorization"] == "LOW testaccess:testsecretvalue"
    assert ledger()[0]["status"] == "queued" and ledger()[0]["job"] == "spn2-test-job"
    state = Path(__import__("os").environ["WAYBACK_STATE"]).read_text()
    for text in (json.dumps(ledger()), state, caplog.text):
        assert "testsecretvalue" not in text and "testaccess" not in text


def test_default_path_uses_the_governed_fetch_without_redirects(monkeypatch):
    seen = {}

    def fake_safe_get(url, **kw):
        seen.update(url=url, **kw)
        return Resp(200)

    monkeypatch.setattr(ssrf_guard, "safe_get", fake_safe_get)
    monkeypatch.setattr(wb, "HTTP_GET", None)
    wb._http_get(wb.SAVE_BASE + wb.ADV_LIST_URL, {"User-Agent": wb.USER_AGENT}, 5)
    assert seen["follow_redirects"] is False and seen["timeout"] == 5


def test_safe_get_can_return_a_redirect_without_following_it():
    seen = []

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(302, headers={"location": SNAP})

    def res(host, _port):
        return [(None, None, None, None, ("1.1.1.1", 0))]          # never contacted: MockTransport

    c = httpx.Client(transport=httpx.MockTransport(handler))
    r = ssrf_guard.safe_get("https://feed.example/save/x", client=c, resolver=res, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == SNAP and len(seen) == 1


def test_an_old_queued_event_expires(net, monkeypatch):
    calls, _ = net
    monkeypatch.setattr(wb, "LOAD1", lambda: 30.0)
    wb.run_pass([ev()], T)
    monkeypatch.setattr(wb, "LOAD1", lambda: 5.0)
    rep = wb.run_pass([], T + 4 * 3600)
    assert calls == [] and rep["sent"] == 0 and {r["status"] for r in ledger()} == {"expired"}


def test_blanket_urls_and_tripwire_hook(net, monkeypatch):
    calls, _ = net
    assert wb.urls_for_blanket("002", T) == [
        "https://www.fly.faa.gov/adv/adv_otherdis?adv_date=11172026&advn=002", wb.ADV_LIST_URL]
    assert wb.urls_for_blanket("QAA", T) == [wb.ADV_LIST_URL]
    monkeypatch.setattr(fa, "LAST_EVENTS", [])
    s = nd.Signal("gdp_delay_adjustment", "adj:QAA:k1", None, T, "tfms", {"element": "QAA", "advisory": "002"})
    rep = nas_infra._try_wayback([s], T)
    assert rep["sent"] == 2 and calls[0]["url"].endswith("adv_otherdis?adv_date=11172026&advn=002")
    assert wb.refs_for_entity("tmi:adj:QAA:k1")
    assert nas_infra._outside_ref("tmi:adj:QAA:k1").startswith(" Public record: https://web.archive.org/web/")


def _prog(typ, fac, pid, end, avg=None):
    raw = {"type": typ, "facility": fac, "start_time": T - 600, "end_time": end, "reason": "WEATHER", "status": "ACTIVE",
           "center": "QZZ", "avg_delay_minutes": avg, "max_delay_minutes": None}
    return {"program_id": pid, "type": typ, "facility": fac, "source": "tfms", "raw_json": json.dumps(raw),
            "fetched_at": T}


def test_flow_events_and_the_next_notice_cites_the_record(net, monkeypatch):
    sent = []
    monkeypatch.setattr(fa, "SENDER", lambda n: sent.append(n) or True)
    monkeypatch.setattr(fa, "_quiet", lambda now: False)
    fa.run([], [], T, set())                                       # the seed pass
    assert fa.LAST_EVENTS == []
    fa.run([_prog("GS", "QAA", "gs-1", T + 3600)], [], T + 600, {"QAA"})
    assert [e["event_key"] for e in fa.LAST_EVENTS] == ["flow:GS:QAA:new:gs-1"]
    first = sent[-1]
    assert "outside_refs" not in first["detail"] and "Public record" not in first["message"]
    wb.run_pass(list(fa.LAST_EVENTS), T + 600)
    fa.run([_prog("GS", "QAA", "gs-1", T + 7200)], [], T + 1200, {"QAA"})   # end time moved
    nxt = sent[-1]
    assert fa.LAST_EVENTS[0]["event_key"].startswith("flow:GS:QAA:changed:gs-1:")
    assert nxt["detail"]["outside_refs"] and nxt["detail"]["outside_refs"][-1].startswith("https://web.archive.org/web/")
    assert "Public record: https://web.archive.org/web/" in nxt["message"]


def test_outside_refs_never_change_a_notice_identity():
    rule = reg.resolve("nas", "program_status_high")
    d = {"program_id": "gs-1", "state": "changed", "sig": "abc"}
    assert push_policy._identity(rule, d) == push_policy._identity(rule, {**d, "outside_refs": [SNAP]})


def test_the_public_default_is_off():
    src = (ROOT / "src/common/wayback_save.py").read_text()
    assert 'os.environ.get("WAYBACK_SAVE_ENABLED") or "0"' in src
    ex = (ROOT / "config/dispatch.env.example").read_text()
    assert re.findall(r"^WAYBACK_SAVE_ENABLED=(.*)$", ex, re.M) == ["0"]
    # config/dispatch.env is tracked and published by the public mirror: it must never turn the step on.
    # This deployment turns it on in the live /etc/corporatetraveldc/dispatch.env only (the relay sets it).
    tracked = (ROOT / "config/dispatch.env").read_text()
    assert re.findall(r"^WAYBACK_SAVE_ENABLED=(.*)$", tracked, re.M) in ([], ["0"])
    assert not re.search(r"^WAYBACK_S3_(ACCESS|SECRET)=", ex + tracked, re.M)
