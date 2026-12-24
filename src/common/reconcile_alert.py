"""common.reconcile_alert -- one alert per mismatch per day, a resolved notice when it clears, push AND email, held
through the quiet windows (operator 2026-12-23).

Used by the end-of-run reconciler (scripts/run-reconcile.py) and the box timer registry (scripts/box-timer-registry.py).
- alert(key, ...): the first time a key mismatches on a UTC day, it pushes (registered kind) and emails through the
  same ntfy X-Email relay agent_lapse uses (ntfy_push.send(email=True)). Repeats on the same day are counted, not sent.
- resolve(key, ...): a key that alerted and now passes sends one "resolved" notice (push and email) and is forgotten.
- Quiet windows: 21:00-22:00 and 05:00-06:00 America/New_York (the backup-sync push's windows, reused). A notice that
  falls due inside one is HELD in the state file and sent by the first flush() after the window. It is never dropped.
State: ~/.local/state/ctdc/reconcile-alerts.json (RECONCILE_ALERT_STATE overrides; tests use a tmp file).
"""
from __future__ import annotations

import importlib.util
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KIND_MISMATCH = "run_reconcile_mismatch"
KIND_RESOLVED = "run_reconcile_resolved"


def _state_path() -> Path:
    return Path(os.environ.get("RECONCILE_ALERT_STATE",
                               str(Path.home() / ".local/state/ctdc/reconcile-alerts.json")))


def _load() -> dict:
    try:
        return json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return {}


def _save(st: dict) -> None:
    p = _state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, sort_keys=True))
    tmp.replace(p)


_QUIET = None


def in_quiet_window(now: float) -> bool:
    global _QUIET
    if _QUIET is None:
        spec = importlib.util.spec_from_file_location("sync_gate_qw", ROOT / "scripts/backup/sync_gate.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _QUIET = mod.in_quiet_window
    return _QUIET(now)


def _day(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def _send(n: dict) -> bool:
    """Push and email one notice. Returns True if handed to ntfy (False is retried by the next flush)."""
    sender = globals().get("SENDER")
    if sender:
        return bool(sender(n))
    from common import ntfy_push
    return bool(ntfy_push.send(topic=n.get("topic") or "ops-health", title=n["title"][:80], message=n["message"][:200],
                               priority=n.get("priority", 3), email=True, kind=n["kind"],
                               vertical=n.get("vertical") or "platform_ops",
                               detail={"state": n["kind"], "key": n["key"], "day": n["day"]}))


def _deliver(st: dict, n: dict, now: float) -> None:
    if in_quiet_window(now) or not _send(n):
        st.setdefault("held", []).append(n)


def alert(key: str, title: str, message: str, now: float | None = None, priority: int = 3,
          kind: str = KIND_MISMATCH, topic: str | None = None, vertical: str | None = None,
          resolved_kind: str | None = None) -> str:
    """Returns 'sent', 'held' or 'repeat'. topic/vertical (default ops-health / platform_ops) and resolved_kind
    (default run_reconcile_resolved) are kept with the key, so its resolved notice goes the same way (2026-12-24: the
    GDP blanket goes to the TFMS flow alerts)."""
    now = time.time() if now is None else now
    st = _load()
    flush(now, st)
    day = _day(now)
    rec = st.setdefault("open", {}).get(key)
    if rec and rec.get("day") == day:
        rec["repeats"] = rec.get("repeats", 0) + 1
        _save(st)
        return "repeat"
    route = {k: v for k, v in (("topic", topic), ("vertical", vertical)) if v}
    n = {"key": key, "title": title, "message": message, "priority": priority, "kind": kind, "day": day, **route}
    st["open"][key] = {"day": day, "since": (rec or {}).get("since", now), "title": title, "repeats": 0, **route}
    if resolved_kind:
        st["open"][key]["resolved_kind"] = resolved_kind
    before = len(st.get("held", []))
    _deliver(st, n, now)
    _save(st)
    return "held" if len(st.get("held", [])) > before else "sent"


def resolve(key: str, message: str = "", now: float | None = None) -> str:
    """Returns 'resolved' (a notice went out or is held) or 'none' (the key had no open alert)."""
    now = time.time() if now is None else now
    st = _load()
    rec = st.get("open", {}).pop(key, None)
    if not rec:
        return "none"
    done = rec.get("resolved_kind") or KIND_RESOLVED
    st["held"] = [h for h in st.get("held", []) if not (h["key"] == key and h["kind"] != done)]
    n = {"key": key, "title": f"Resolved: {rec.get('title', key)}"[:80],
         "message": (message or f"{key} passes again.")[:200], "priority": 2,
         "kind": rec.get("resolved_kind") or KIND_RESOLVED, "day": _day(now),
         **{k: rec[k] for k in ("topic", "vertical") if rec.get(k)}}
    _deliver(st, n, now)
    _save(st)
    return "resolved"


def flush(now: float | None = None, st: dict | None = None) -> int:
    """Send every held notice if outside a quiet window. Returns how many went out."""
    now = time.time() if now is None else now
    own = st is None
    st = _load() if own else st
    held = st.get("held", [])
    if not held or in_quiet_window(now):
        return 0
    keep, sent = [], 0
    for n in held:
        if _send(n):
            sent += 1
        else:
            keep.append(n)
    st["held"] = keep
    if own:
        _save(st)
    return sent
