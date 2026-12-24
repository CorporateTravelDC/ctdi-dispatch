"""common.wayback_save -- an outside public record of a flow event (operator 2026-12-24, approved).

When a flow event starts or changes materially, this module asks the Wayback Machine ("Save Page Now") to save the
PUBLIC FAA pages that show the event. Then an independent third party holds a public record of the page as it was.
The events are the ones that common.flow_alerts and common.tmi_adjust already detect:
  * a new ground stop (GS) or a new ground delay program (GDP),
  * a GS or GDP change (end time, average delay, cause, a new program id),
  * a GDP blanket onset ("CDM DELAY ADJUSTMENT", common.tmi_adjust).

What goes out:
  * Only a URL from ALLOWED (below), and only through the Save Page Now endpoint SAVE_BASE. The URL is a public FAA
    page. No data of ours, no identifier, no token and no LADD or withheld information goes in the request.
  * The request uses the governed outbound path (shared.ssrf_guard.safe_get): one DNS answer, every address checked
    public, the connection pinned to the checked address. This module never follows a redirect. It reads the
    snapshot address from the response headers.
  * The User-Agent is the one the NAS status fetcher already sends (poller/fetchers/nas.py).

Switches and limits (environment, read at each pass):
  * WAYBACK_SAVE_ENABLED: "1" turns the step on. Any other value, or no value, sends nothing. The code default is
    "0", so the public tree is off. This deployment turns it on in /etc/corporatetraveldc/dispatch.env.
  * WAYBACK_MAX_PER_HOUR (default 6): the maximum number of save requests in a rolling hour, for all URLs.
  * WAYBACK_BUDGET_S (default 20): the total time for one pass. The rest waits for the next pass.
  * WAYBACK_TIMEOUT_S (default 10): the timeout of one request (never more than the time left in the budget).
  * One save for each URL for each event. If the same URL had a snapshot in the last WAYBACK_REUSE_MIN (default 10)
    minutes, the new event cites that snapshot and sends no request.
  * A 429 or 5xx answer, or a network error, stops the pass and starts a back-off of WAYBACK_BACKOFF_S (default
    3600). There is no retry loop. The event stays queued for a later pass.
  * Load: the pass sends nothing while load1 is at or above the relay bar (common.load_baseline.relay_bar, with the
    old relay number 24 as the fallback), or while the load guard is in LOCKDOWN (its tier 2, or load1 at or above
    the absolute LOCKDOWN line). The quiet windows do not apply, because this step sends no push.
  * A queued event older than WAYBACK_PENDING_MAX_H (default 3) hours is dropped and recorded as "expired". A later
    page no longer shows the event.
  * Optional authenticated Save Page Now 2: when WAYBACK_S3_ACCESS and WAYBACK_S3_SECRET are both in the
    environment (the operator adds them to /etc/corporatetraveldc/dispatch-secrets.env), the request carries the
    "LOW access:secret" header. The values are read inside this process only and are never logged or recorded.

Records: each result is one JSON line in the ledger (WAYBACK_LEDGER, default ~/.local/state/ctdc/wayback-saves.jsonl):
event key, entity, URL, requested time (UTC), status, HTTP code and the snapshot URL when the answer gives one.
The queue and the back-off are in WAYBACK_STATE (default ~/.local/state/ctdc/wayback-state.json).
outside_refs_for(event_key) returns the snapshot URLs of one event. refs_for_entity(entity) returns the snapshot URLs
of the newest events of one program or blanket, so that the NEXT notice for it can cite them. The first push is
never held for a save.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

SAVE_BASE = "https://web.archive.org/save/"
SNAPSHOT_RX = re.compile(r"^https://web\.archive\.org/web/\d{14}[^\s<>\"']*$")
USER_AGENT = "corporatetraveldc/1.0"          # the NAS status fetcher's own (poller/fetchers/nas.py)

# The public FAA pages that the platform already fetches. Exact host, https only, exact path. Nothing else goes out.
#   nasstatus.faa.gov /api/airport-status-information  poller/fetchers/nas.py NAS_URL, poller/skills/ops_brief.py
#   www.fly.faa.gov   /adv/adv_list                     poller/skills/ops_brief.py ATCSCC_ADV_LIST_URL
#   www.fly.faa.gov   /adv/adv_otherdis                 poller/skills/ops_brief.py ATCSCC_ADV_DETAIL_URL (one
#                                                       advisory: adv_date=MMDDYYYY&advn=N, digits only)
NAS_STATUS_URL = "https://nasstatus.faa.gov/api/airport-status-information"
ADV_LIST_URL = "https://www.fly.faa.gov/adv/adv_list"
ADV_DETAIL_URL = "https://www.fly.faa.gov/adv/adv_otherdis"
ALLOWED: dict[str, dict[str, re.Pattern | None]] = {
    "nasstatus.faa.gov": {"/api/airport-status-information": None},
    "www.fly.faa.gov": {"/adv/adv_list": None,
                        "/adv/adv_otherdis": re.compile(r"^adv_date=\d{8}&advn=\d{1,4}$")},
}

LOCKDOWN_LINE = 40.0                          # absolute (docs/LOAD_BUDGET.md). The baseline never moves it.
RELAY_BAR_FALLBACK = 24.0                     # the old fixed relay number, the fallback of relay_bar()
GUARD_STATE = Path("/var/lib/corporatetraveldc/thermal_ingest_guard_state.json")

HTTP_GET = None       # tests: a callable(url, headers, timeout) -> response with .status_code and .headers
LOAD1 = None          # tests: a callable() -> float | None


class Refused(ValueError):
    """The URL is not on the allowlist."""


# ------------------------------------------------------------------------------------------------ settings

def enabled() -> bool:
    return (os.environ.get("WAYBACK_SAVE_ENABLED") or "0").strip() == "1"


def _num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _ledger_path() -> Path:
    return Path(os.environ.get("WAYBACK_LEDGER", str(Path.home() / ".local/state/ctdc/wayback-saves.jsonl")))


def _state_path() -> Path:
    return Path(os.environ.get("WAYBACK_STATE", str(Path.home() / ".local/state/ctdc/wayback-state.json")))


# ------------------------------------------------------------------------------------------------ the allowlist

def check_url(url: str) -> str:
    """Return the URL when it is on ALLOWED, else raise Refused. https only, exact host, exact path, no user, no port,
    no fragment, and a query only where ALLOWED gives its exact form."""
    try:
        p = urlsplit(str(url))
        port = p.port
    except ValueError:
        raise Refused("not a URL") from None
    if p.scheme != "https":
        raise Refused("https only")
    if p.username or p.password or port is not None or p.fragment:
        raise Refused("no user, port or fragment")
    paths = ALLOWED.get((p.hostname or "").lower())
    if paths is None or p.netloc.lower() != p.hostname:
        raise Refused("host not on the allowlist")
    if p.path not in paths:
        raise Refused("path not on the allowlist")
    rx = paths[p.path]
    if (rx is None and p.query) or (rx is not None and not rx.match(p.query)):
        raise Refused("query not on the allowlist")
    return url


def advisory_detail_url(advn, received_at: float) -> str | None:
    """The public ATCSCC page of one advisory: its number and its UTC date. None when the number is not 1-4 digits."""
    n = str(advn or "").strip()
    if not re.fullmatch(r"\d{1,4}", n):
        return None
    try:
        day = datetime.fromtimestamp(float(received_at), timezone.utc).strftime("%m%d%Y")
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return f"{ADV_DETAIL_URL}?adv_date={day}&advn={n}"


def urls_for_program() -> list[str]:
    return [NAS_STATUS_URL, ADV_LIST_URL]


def urls_for_blanket(advn, received_at: float) -> list[str]:
    d = advisory_detail_url(advn, received_at)
    return ([d] if d else []) + [ADV_LIST_URL]


# ------------------------------------------------------------------------------------------------ state, ledger

def _load_state() -> dict:
    try:
        v = json.loads(_state_path().read_text())
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(st: dict) -> None:
    p = _state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, sort_keys=True))
    tmp.replace(p)


def _ledger() -> list[dict]:
    try:
        lines = _ledger_path().read_text().splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


def _record(rec: dict) -> None:
    p = _ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, sort_keys=True) + "\n")


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def outside_refs_for(event_key: str) -> list[str]:
    """The snapshot URLs recorded for one event, in the order they were recorded. Never raises."""
    try:
        out: list[str] = []
        for r in _ledger():
            s = r.get("snapshot")
            if r.get("event_key") == event_key and s and s not in out:
                out.append(s)
        return out
    except Exception:   # noqa: BLE001
        return []


def refs_for_entity(entity: str, since: float | None = None) -> list[str]:
    """The snapshot URLs of every event of one entity (a program "flow:GS:QAA" or a blanket "tmi:<key>") that were
    requested at or after `since` (epoch). Never raises."""
    try:
        out: list[str] = []
        for r in _ledger():
            s = r.get("snapshot")
            if r.get("entity") != entity or not s or s in out:
                continue
            if since is not None and float(r.get("requested_epoch") or 0) < since:
                continue
            out.append(s)
        return out
    except Exception:   # noqa: BLE001
        return []


# ------------------------------------------------------------------------------------------------ the gates

def _load1() -> float | None:
    if LOAD1:
        return LOAD1()
    try:
        return os.getloadavg()[0]
    except OSError:
        return None


def _guard_tier() -> int:
    try:
        return int(json.loads(GUARD_STATE.read_text()).get("tier") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def load_block() -> str | None:
    """Why a pass must wait now ("lockdown" or "load"), or None. Never raises."""
    load = _load1()
    if _guard_tier() >= 2 or (load is not None and load >= LOCKDOWN_LINE):
        return "lockdown"
    try:
        from common.load_baseline import relay_bar
        bar = relay_bar(RELAY_BAR_FALLBACK)
    except Exception:   # noqa: BLE001
        bar = RELAY_BAR_FALLBACK
    if load is not None and load >= bar:
        return "load"
    return None


# ------------------------------------------------------------------------------------------------ one request

def _http_get(url: str, headers: dict, timeout: float):
    if HTTP_GET:
        return HTTP_GET(url, headers, timeout)
    from shared.ssrf_guard import safe_get
    return safe_get(url, headers=headers, timeout=timeout, follow_redirects=False)


def _snapshot(resp) -> str | None:
    """The snapshot address from Content-Location, Location (a redirect) or the memento Link header."""
    h = getattr(resp, "headers", None) or {}
    cands = []
    for name in ("content-location", "location"):
        v = (h.get(name) or "").strip()
        if v.startswith("/web/"):
            v = "https://web.archive.org" + v
        if v:
            cands.append(v)
    for part in (h.get("link") or "").split(","):
        m = re.match(r'\s*<([^>]+)>\s*;(.*)', part)
        if m and re.search(r'rel="?[^";]*\bmemento\b', m.group(2)):
            cands.append(m.group(1).strip())
    return next((c for c in cands if SNAPSHOT_RX.match(c)), None)


def _headers() -> dict:
    h = {"User-Agent": USER_AGENT}
    a, s = os.environ.get("WAYBACK_S3_ACCESS"), os.environ.get("WAYBACK_S3_SECRET")
    if a and s:
        h["Authorization"] = f"LOW {a}:{s}"
        h["Accept"] = "application/json"
    return h


def _save_one(url: str, timeout: float) -> dict:
    """One Save Page Now request for one allowlisted URL. Returns {status, code, snapshot, job}. Never raises."""
    try:
        resp = _http_get(SAVE_BASE + check_url(url), _headers(), timeout)
    except Refused:
        return {"status": "refused", "code": None, "snapshot": None, "job": None}
    except Exception as e:   # noqa: BLE001 -- the name of the error only: never a header or a URL with a secret
        return {"status": f"error:{type(e).__name__}", "code": None, "snapshot": None, "job": None}
    code = int(getattr(resp, "status_code", 0) or 0)
    snap = _snapshot(resp)
    job = None
    if "Authorization" in _headers() and code == 200:
        try:
            j = resp.json()
            if isinstance(j, dict) and j.get("job_id"):
                job = str(j["job_id"])[:64]
        except Exception:   # noqa: BLE001
            job = None
    if code == 429:
        status = "rate_limited"
    elif code >= 500 or code == 0:
        status = "server_error"
    elif snap:
        status = "saved"
    elif job:
        status = "queued"
    elif 200 <= code < 400:
        status = "accepted"
    else:
        status = "rejected"
    return {"status": status, "code": code or None, "snapshot": snap, "job": job}


# ------------------------------------------------------------------------------------------------ one pass

def queue(st: dict, event_key: str, entity: str, urls: list[str], now: float) -> bool:
    """Add one event to the queue (once per event key). Returns True when it was added."""
    pend = st.setdefault("pending", [])
    seen = set(st.setdefault("seen", {}))
    if event_key in seen or any(p["event_key"] == event_key for p in pend):
        return False
    good = []
    for u in urls:
        try:
            good.append(check_url(u))
        except Refused:
            _record({"event_key": event_key, "entity": entity, "url": str(u)[:200], "requested": _utc(now),
                     "requested_epoch": now, "status": "refused", "code": None, "snapshot": None, "sent": False})
    if not good:
        return False
    pend.append({"event_key": event_key, "entity": entity, "urls": list(dict.fromkeys(good)), "queued_at": now})
    st["seen"][event_key] = now
    return True


def run_pass(events: list[dict] | None, now: float | None = None) -> dict:
    """Queue this pass's events and send what the gates allow. events: [{event_key, entity, urls}]. Returns a short
    report. Sends nothing (and queues nothing) unless WAYBACK_SAVE_ENABLED=1. Never raises."""
    if not enabled():
        return {"enabled": False}
    try:
        return _run(events or [], time.time() if now is None else now)
    except Exception as e:   # noqa: BLE001 -- the tripwire pass never stops for this step
        log.warning("wayback_save: pass skipped (%s)", type(e).__name__)
        return {"enabled": True, "error": type(e).__name__}


def _run(events: list[dict], now: float) -> dict:
    st = _load_state()
    added = sum(1 for ev in events if queue(st, str(ev["event_key"]), str(ev.get("entity") or ev["event_key"]),
                                            list(ev.get("urls") or []), now))
    keep_seen = now - 7 * 86400
    st["seen"] = {k: v for k, v in st.get("seen", {}).items() if v >= keep_seen}
    rep = {"enabled": True, "queued": added, "sent": 0, "reused": 0, "deferred": None}
    max_age = _num("WAYBACK_PENDING_MAX_H", 3.0) * 3600
    live = []
    for p in st.get("pending", []):
        if now - float(p.get("queued_at", now)) > max_age:
            for u in p["urls"]:
                _record({"event_key": p["event_key"], "entity": p["entity"], "url": u, "requested": _utc(now),
                         "requested_epoch": now, "status": "expired", "code": None, "snapshot": None, "sent": False})
        else:
            live.append(p)
    st["pending"] = live
    if not live:
        _save_state(st)
        return rep
    why = load_block()
    if why is None and now < float(st.get("backoff_until") or 0):
        why = "backoff"
    if why:
        rep["deferred"] = why
        _save_state(st)
        return rep
    led = _ledger()
    done = {(r.get("event_key"), r.get("url")) for r in led if r.get("status") not in ("rate_limited", "server_error")
            and not str(r.get("status", "")).startswith("error:")}
    sent_times = [float(r.get("requested_epoch") or 0) for r in led if r.get("sent")]
    cap = int(_num("WAYBACK_MAX_PER_HOUR", 6))
    reuse_s = _num("WAYBACK_REUSE_MIN", 10.0) * 60
    budget_end = time.monotonic() + _num("WAYBACK_BUDGET_S", 20.0)
    per_req = _num("WAYBACK_TIMEOUT_S", 10.0)
    recent = {}
    for r in led:
        if r.get("snapshot") and now - float(r.get("requested_epoch") or 0) <= reuse_s:
            recent[r.get("url")] = r["snapshot"]
    stop = None
    for p in st["pending"]:
        if stop:
            break
        left = []
        for u in p["urls"]:
            if stop:
                left.append(u)
                continue
            if (p["event_key"], u) in done:
                continue
            base = {"event_key": p["event_key"], "entity": p["entity"], "url": u, "requested": _utc(now),
                    "requested_epoch": now}
            if u in recent:
                _record({**base, "status": "reused", "code": None, "snapshot": recent[u], "sent": False})
                rep["reused"] += 1
                continue
            if sum(1 for t in sent_times if now - t < 3600) >= cap:
                stop = "hourly_cap"
                left.append(u)
                continue
            remaining = budget_end - time.monotonic()
            if remaining <= 1:
                stop = "budget"
                left.append(u)
                continue
            res = _save_one(u, min(per_req, remaining))
            sent = res["status"] != "refused"
            _record({**base, **res, "sent": sent})
            if sent:
                sent_times.append(now)
                rep["sent"] += 1
            if res["snapshot"]:
                recent[u] = res["snapshot"]
            if res["status"] in ("rate_limited", "server_error") or res["status"].startswith("error:"):
                st["backoff_until"] = now + _num("WAYBACK_BACKOFF_S", 3600.0)
                stop = "backoff"
                left.append(u)
        p["urls"] = left
    st["pending"] = [p for p in st["pending"] if p["urls"]]
    rep["deferred"] = stop
    rep["pending"] = len(st["pending"])
    _save_state(st)
    log.info("wayback_save: %s", rep)
    return rep
