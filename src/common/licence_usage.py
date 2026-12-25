"""common.licence_usage -- the hash-chained local usage log of the licence key (phase 1, operator 2026-12-24).

The log holds COUNTS ONLY: one entry for each day, usage type and capability. It never holds a position, an
identifier, a flight, a person, customer data or free text. Every field has a fixed form:

    {"seq": 0, "day": "YYYY-MM-DD", "type": <a USAGE_TYPES name>, "capability": <its capability>,
     "count": <whole number>, "prev": <64 hex>, "hash": <64 hex>}

hash = sha256 over the canonical JSON of the entry without "hash". "prev" is the hash of the entry before it
(64 zeros for the first). The open day is counted in usage-open.json and goes into the chain when the day closes.

Tamper checks between two heads (the developer side runs them at renewal):
- break: the chain does not verify, or the old head is not on the new chain;
- rewind: the new head has fewer entries than the old head;
- count_drop: a running total by type and capability is lower than before.
Each one is a sign that the log was changed, and grounds for revocation (design v0.2).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from common.licence import USAGE_TYPES, LicenceError, canonical

GENESIS = "0" * 64
ENTRY_KEYS = frozenset({"seq", "day", "type", "capability", "count", "prev", "hash"})
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_COUNT = 10 ** 9


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def entry_hash(e: dict) -> str:
    return hashlib.sha256(canonical({k: v for k, v in e.items() if k != "hash"})).hexdigest()


def check_entry(e) -> None:
    """Every field has a fixed form. Anything else (an extra field, free text, an identifier) is refused."""
    if not isinstance(e, dict) or set(e) != ENTRY_KEYS:
        raise LicenceError("a usage entry has exactly the fields seq, day, type, capability, count, prev, hash")
    if not _is_int(e["seq"]) or e["seq"] < 0:
        raise LicenceError("seq must be a whole number")
    if not isinstance(e["day"], str) or not _DAY_RE.match(e["day"]):
        raise LicenceError("day must be YYYY-MM-DD")
    if e["type"] not in USAGE_TYPES or USAGE_TYPES[e["type"]] != e["capability"]:
        raise LicenceError("type must be a registered usage type with its own capability")
    if not _is_int(e["count"]) or not 0 <= e["count"] <= MAX_COUNT:
        raise LicenceError("count must be a whole number")
    for k in ("prev", "hash"):
        if not isinstance(e[k], str) or not _HEX64_RE.match(e[k]):
            raise LicenceError(f"{k} must be 64 hex characters")


def make_entry(seq: int, day: str, usage_type: str, count: int, prev: str) -> dict:
    if usage_type not in USAGE_TYPES:
        raise LicenceError("unknown usage type")
    e = {"seq": seq, "day": day, "type": usage_type, "capability": USAGE_TYPES[usage_type], "count": count,
         "prev": prev, "hash": GENESIS}
    check_entry(e)
    e["hash"] = entry_hash(e)
    return e


def verify_chain(entries: list[dict], start_prev: str = GENESIS, start_seq: int = 0) -> tuple[bool, str]:
    """(True, "") when every entry is well formed and links to the one before it."""
    prev, seq = start_prev, start_seq
    for e in entries:
        try:
            check_entry(e)
        except LicenceError as err:
            return False, f"entry {seq}: {err}"
        if e["seq"] != seq:
            return False, f"entry {seq}: sequence gap"
        if e["prev"] != prev:
            return False, f"entry {seq}: prev does not match the entry before it"
        if e["hash"] != entry_hash(e):
            return False, f"entry {seq}: hash does not match its content"
        prev, seq = e["hash"], seq + 1
    return True, ""


def totals_of(entries: list[dict], base: dict | None = None) -> dict[str, int]:
    out = dict(base or {})
    for e in entries:
        k = f"{e['type']}|{e['capability']}"
        out[k] = out.get(k, 0) + e["count"]
    return out


def compare_heads(old: dict, new: dict, since: list[dict] | None = None, since_base: dict | None = None) -> list[str]:
    """Tamper findings between an accepted head `old` and a new head `new` ({"head", "count", "totals"}).

    since is the run of entries from since_base (an accepted head, default `old`) to `new`. With it, the chain is
    checked link by link, and `old` must lie on it. Return [] when nothing is wrong."""
    findings: list[str] = []
    if new["count"] < old["count"]:
        findings.append("rewind")
    if any(new.get("totals", {}).get(k, 0) < v for k, v in (old.get("totals") or {}).items()):
        findings.append("count_drop")
    if new["count"] == old["count"] and new["head"] != old["head"]:
        findings.append("break")
    if since is not None and "rewind" not in findings:
        base = since_base or old
        ok, _why = verify_chain(since, base["head"], base["count"])
        end = since[-1]["hash"] if since else base["head"]
        if not ok or end != new["head"] or base["count"] + len(since) != new["count"]:
            findings.append("break")
        elif old["count"] > base["count"]:
            i = old["count"] - base["count"] - 1
            if i >= len(since) or since[i]["hash"] != old["head"]:
                findings.append("break")
        if "break" not in findings and totals_of(since, base.get("totals")) != dict(new.get("totals") or {}):
            findings.append("break")
    return sorted(set(findings))


class UsageLog:
    """The log in one state dir. record() and close_days() take an exclusive lock (the host and the web container
    share the directory)."""

    def __init__(self, sd: Path):
        self.sd = Path(sd)
        self.path = self.sd / "usage.jsonl"
        self.open_path = self.sd / "usage-open.json"
        self.lock_path = self.sd / "usage.lock"

    @contextmanager
    def _locked(self):
        self.sd.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a+") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)

    def entries(self) -> list[dict]:
        try:
            lines = self.path.read_text().splitlines()
        except FileNotFoundError:
            return []
        return [json.loads(ln) for ln in lines if ln.strip()]

    def _load_open(self) -> dict:
        try:
            d = json.loads(self.open_path.read_text())
        except (OSError, ValueError):
            return {"day": None, "counts": {}}
        if not isinstance(d, dict) or set(d) != {"day", "counts"} or not isinstance(d["counts"], dict):
            return {"day": None, "counts": {}}
        counts = {k: v for k, v in d["counts"].items() if k in USAGE_TYPES and _is_int(v) and v >= 0}
        day = d["day"] if isinstance(d["day"], str) and _DAY_RE.match(d["day"]) else None
        return {"day": day, "counts": counts}

    def _save_open(self, d: dict) -> None:
        tmp = self.open_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, sort_keys=True))
        tmp.replace(self.open_path)

    def _flush(self, d: dict) -> None:
        if not d["day"] or not d["counts"]:
            return
        ents = self.entries()
        prev, seq = (ents[-1]["hash"], ents[-1]["seq"] + 1) if ents else (GENESIS, 0)
        new = []
        for t in sorted(d["counts"]):
            e = make_entry(seq, d["day"], t, d["counts"][t], prev)
            new.append(e)
            prev, seq = e["hash"], seq + 1
        with open(self.path, "a") as f:
            for e in new:
                f.write(json.dumps(e, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def record(self, usage_type: str, now: datetime | None = None, n: int = 1) -> None:
        """Count n uses of usage_type today (UTC). Only a registered type and a whole number are accepted."""
        if usage_type not in USAGE_TYPES:
            raise LicenceError("unknown usage type")
        if not _is_int(n) or not 1 <= n <= 1000:
            raise LicenceError("n must be a whole number from 1 to 1000")
        day = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d")
        with self._locked():
            d = self._load_open()
            if d["day"] and d["day"] != day:
                self._flush(d)
                d = {"day": None, "counts": {}}
            d["day"] = day
            d["counts"][usage_type] = min(MAX_COUNT, d["counts"].get(usage_type, 0) + n)
            self._save_open(d)

    def close_days(self, now: datetime | None = None) -> None:
        """Put every day before today (UTC) into the chain."""
        day = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d")
        with self._locked():
            d = self._load_open()
            if d["day"] and d["day"] < day:
                self._flush(d)
                self._save_open({"day": None, "counts": {}})

    def open_day(self) -> dict:
        return self._load_open()

    def head(self) -> dict:
        ents = self.entries()
        return {"head": ents[-1]["hash"] if ents else GENESIS, "count": len(ents), "totals": totals_of(ents)}

    def verify(self) -> tuple[bool, str]:
        try:
            return verify_chain(self.entries())
        except ValueError:
            return False, "a line is not JSON"
