"""
faa_nasr_pull -- daily check of the FAA NASR 28-day subscription for the NAS infrastructure map's placement data
(spec v4 section 8; cadence operator decision 10.3: "more frequently than monthly, but definitely monthly";
2026-12-13).

Every day: one read of the subscription index page (light; nothing downloaded). Only when the cycle in force differs
from the stored one is that cycle's CSV zip downloaded, parsed and loaded in one transaction (common/nasr.py). A
failure keeps the previous cycle and sends one info alert. Every 28-day AIRAC cycle has a new effective date, so a
full refresh happens at least once a cycle.

Then the unplaced check (section 10.3): the map's items that no placement rule could place over the last 24 h; when
that count is higher than the last run's, one non-escalating nasinfra-alerts item (kind nasinfra_unplaced, once a
UTC day).

--dry-run: report the cycle decision and the unplaced count without downloading, writing or pushing (relay check).
SR-2: exempt -- deterministic, no LLM call.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import time

import requests

from common import nasr
from common.sr1_log import log_usage

log = logging.getLogger(__name__)

SKILL_NAME = "faa-nasr-pull"
_STATE_FILE = "/var/lib/corporatetraveldc/skill-state/faa-nasr-pull.json"
_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"}
_MAX_ZIP_BYTES = 400 * 1024 * 1024


def _get_text(url: str) -> str:
    r = requests.get(url, headers=_HEADERS, timeout=30)
    r.raise_for_status()
    return r.text


def _get_bytes(url: str) -> bytes:
    r = requests.get(url, headers=_HEADERS, timeout=300, stream=True)
    r.raise_for_status()
    buf = bytearray()
    for chunk in r.iter_content(1 << 20):
        buf.extend(chunk)
        if len(buf) > _MAX_ZIP_BYTES:
            raise nasr.NasrError("cycle zip larger than the cap; refusing")
    return bytes(buf)


def _state() -> dict:
    try:
        with open(_STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(st: dict) -> None:
    os.makedirs(os.path.dirname(_STATE_FILE), exist_ok=True)
    tmp = _STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, _STATE_FILE)


def unplaced_alert(count: int, previous: int | None, now: float, push: bool = True) -> bool:
    """One info item on nasinfra-alerts when the unplaced count grew since the last run."""
    if previous is None or count <= previous or count == 0:
        return False
    if not push:
        return True
    from common import nas_infra as ni
    day = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%d")
    return ni._send("nasinfra-alerts", "NAS map: unplaced items growing",
                    f"{count} infrastructure items in the last 24 h could not be placed on the map (was {previous}). "
                    "The NASR reference data may be stale or missing a facility.",
                    "nasinfra_unplaced", 2, "nasr", {"day": day, "count": count})


def run(dry_run: bool = False, push: bool = True) -> dict:
    now = time.time()
    st = _state()
    out: dict = {"ok": True}
    try:
        out["nasr"] = nasr.check_and_refresh(_get_text, _get_bytes, dry_run=dry_run)
        if out["nasr"].get("changed"):
            nasr.load_reference(force=True)
    except (nasr.NasrError, requests.exceptions.RequestException) as e:
        out.update(ok=False, error=f"{type(e).__name__}: {e}"[:300])
        log.error("faa-nasr-pull: cycle not loaded (%s); previous cycle kept", out["error"])
        if push and not dry_run:
            from common import ntfy_push
            ntfy_push.send("ops-health", out["error"], title="FAA NASR: cycle NOT loaded (previous kept)",
                           priority=3, tags="warning")
    try:
        from common import nas_map
        count = nas_map.unplaced_count(24, now)
        out["unplaced_24h"] = count
        out["unplaced_alert"] = unplaced_alert(count, st.get("unplaced_24h"), now, push=push and not dry_run)
        if not dry_run:
            st.update(unplaced_24h=count, last_run=now, last_result=out.get("nasr"))
            _save(st)
    except Exception as e:   # noqa: BLE001 -- the unplaced check never hides the cycle result
        out["unplaced_error"] = type(e).__name__
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    status = "error"
    try:
        out = run(dry_run=a.dry_run, push=not a.dry_run)
        status = "success" if out.get("ok") else "error"
        n = out.get("nasr") or {}
        print(f"faa-nasr-pull: cycle {n.get('cycle')} changed={n.get('changed')} airports={n.get('airports', '-')} "
              f"tracons={n.get('tracons', '-')} boundaries={n.get('boundaries', '-')} "
              f"unplaced_24h={out.get('unplaced_24h')} ok={out.get('ok')}"
              + (f" error={out['error']}" if out.get("error") else ""))
    finally:
        if not a.dry_run:
            log_usage(SKILL_NAME, "deterministic", 0, 0, status, "new")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
