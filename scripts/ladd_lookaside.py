#!/usr/bin/env python3
"""scripts/ladd_lookaside.py -- 2026-12-01 (operator): the LADD list is ONE master (faa_ladd_aircraft) and an import
only adds and removes, never rebuilds. Everything listed before an import was already validated as protected, so each
import keeps a LOOK-ASIDE version of itself as hashes only, and checks two things after the fact:

  1. by hash, through the real lookup path (db.faa_is_ladd, the same path the public search uses):
     - every aircraft on the master BEFORE the import still shows protected (unless this import's removals name it);
     - every new addition from the import's filter files shows protected;
     - every removal no longer does (a PIA-form call sign is withheld by its shape, so it is counted apart).
  2. the resulting master equals (before + additions) - removals, by hash set, and every entry on it shows protected
     while every recorded removal shows removed.

Look-aside rows: faa_ladd_lookaside (pg_schema/0095) = (import_seq, role, h), role in
master_before / filter / remove / master_after / relist. 2026-12-03: an aircraft removed and then listed again in a
LATER week is re-added by the import (faa_ladd_relists, pg_schema/0096); both checks treat it as listed, and every one
of them must show protected, whatever its status (pending / confirmed / cautionary). h = HMAC-SHA-256 under LADD_LOOKASIDE_KEY (the operator's
~/.config/ctdc/ladd-lookaside.key, made by scripts/import-ladd.sh, passed by name only, never printed) of the canonical
form of the identifier (the N form of a US registration, so N01AB and 01AB hash the same). Keyed, because a plain hash
of a registration is reversed by trying every N-number. Nothing here prints an identifier: counts only.

Self-contained on purpose: it runs in the poller container with whatever common.db that image has (it uses only
db.conn, db.ladd_lookup_keys, db.faa_is_ladd, db.is_pia_callsign and import_ledger.entries).

  ladd_lookaside.py check              (scripts/import-ladd.sh step 3: reads $LADD_T before.lst, filter-*, remove-*)
  ladd_lookaside.py restore            ($LADD_T base.lst = the 11-04 baseline backup, night.lst = last night's)
  ladd_lookaside.py validate [--seq N] (any time, no files needed: the master now against import N, default latest)
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
from pathlib import Path

_RESTORE_KIND, _RESTORE_FALLBACK = "ladd-restore", "baseline"   # import_ledger kinds (see restore_from_backups)
ROLES = ("master_before", "filter", "remove", "master_after", "baseline", "backup", "relist")
DDL = """CREATE TABLE IF NOT EXISTS faa_ladd_lookaside (
    import_seq  INTEGER NOT NULL,
    role        TEXT NOT NULL,
    h           TEXT NOT NULL,
    PRIMARY KEY (import_seq, role, h)
)"""


def _db():
    from common import db
    return db


def _ensure(c) -> None:
    from common import db_backend
    if db_backend.backend() != "postgres":   # postgres: pg_schema/0095
        c.execute(DDL)


def key() -> bytes:
    v = os.environ.get("LADD_LOOKASIDE_KEY", "").strip()
    try:
        k = bytes.fromhex(v)
    except ValueError:
        k = b""
    if len(k) < 32:
        raise SystemExit("[ladd-lookaside] LADD_LOOKASIDE_KEY is missing (scripts/import-ladd.sh supplies it)")
    return k


def canonical(identifier: str) -> str:
    keys = _db().ladd_lookup_keys(identifier)
    if not keys:
        return ""
    n_form = [x for x in keys if len(x) > 1 and x[0] == "N" and x[1].isdigit()]
    return n_form[0] if n_form else keys[0]


def h(identifier: str, k: bytes) -> str:
    c = canonical(identifier)
    return hmac.new(k, c.encode(), hashlib.sha256).hexdigest() if c else ""


def hash_map(identifiers, k: bytes) -> dict[str, str]:
    """hash -> one identifier in that form (kept in memory only, for the lookup path)."""
    out: dict[str, str] = {}
    for i in identifiers:
        x = h(i, k)
        if x:
            out.setdefault(x, i)
    return out


def _protected(ident: str) -> bool:
    return bool(_db().faa_is_ladd(ident))


def _pia(ident: str) -> bool:
    return bool(_db().is_pia_callsign(ident.strip().upper()))


def record(import_seq: int, role: str, hashes, conn=None) -> int:
    assert role in ROLES
    rows = [(int(import_seq), role, x) for x in sorted(set(hashes))]
    def _put(c):
        _ensure(c)
        c.executemany("INSERT OR IGNORE INTO faa_ladd_lookaside (import_seq, role, h) VALUES (?, ?, ?)", rows)
    if conn is not None:
        _put(conn)
    else:
        with _db().conn() as c:
            _put(c)
    return len(rows)


def _master_and_removals():
    with _db().conn() as c:
        master = [r["n_number"] for r in c.execute("SELECT n_number FROM faa_ladd_aircraft").fetchall()]
        removals = [r["n_number"] for r in c.execute("SELECT n_number FROM faa_ladd_removals").fetchall()]
    return master, removals


def _relisted() -> dict[str, str]:
    """2026-12-03 (operator): removed, then listed again in a later week (faa_ladd_relists, pg_schema/0096).
    identifier -> status (pending / confirmed / cautionary). Every one of them must show protected. Empty when the
    table does not exist yet (a container or database from before 0096)."""
    try:
        with _db().conn() as c:
            return {r["n_number"]: r["status"] for r in c.execute("SELECT n_number, status FROM faa_ladd_relists").fetchall()}
    except Exception:
        return {}


def evaluate(before, listed, supplied_rm, k: bytes) -> tuple[dict, dict[str, set]]:
    """Both checks for one import. Returns (counts, the look-aside hash sets to record)."""
    master, recorded_rm = _master_and_removals()
    REL = hash_map(_relisted(), k)
    B, L = hash_map(before, k), hash_map(listed, k)
    RM = hash_map(list(recorded_rm) + list(supplied_rm), k)
    M = hash_map(master, k)
    rm = set(RM) - set(REL)          # a removal lifted by a later week's listing is no longer a removal
    adds = set(L) - set(B) - rm
    expected = (set(B) | set(L)) - rm
    # 1. per hash, through the lookup path
    before_kept = set(B) - rm
    before_unprotected = sum(1 for x in before_kept if not _protected(B[x]))
    adds_unprotected = sum(1 for x in adds if not _protected(L[x]))
    pia_rm = sum(1 for x in rm if _pia(RM[x]))
    rm_still_protected = sum(1 for x in rm if not _pia(RM[x]) and _protected(RM[x]))
    # 2. the resulting master, by hash set, and every entry on it
    missing, extra = len(expected - set(M)), len(set(M) - expected)
    master_unprotected = sum(1 for x, i in M.items() if not _protected(i))
    rel_unprotected = sum(1 for i in REL.values() if not _protected(i))
    counts = {
        "before": len(B), "before_still_protected": len(before_kept) - before_unprotected,
        "before_not_protected": before_unprotected, "before_removed_by_this_import": len(set(B) & rm),
        "file_entries": len(L), "additions": len(adds), "additions_protected": len(adds) - adds_unprotected,
        "additions_not_protected": adds_unprotected,
        "removals": len(rm), "removals_pia_form": pia_rm, "removals_still_protected": rm_still_protected,
        "master_after": len(M), "expected": len(expected), "missing": missing, "extra": extra,
        "master_not_protected": master_unprotected,
        "relisted": len(REL), "relisted_not_protected": rel_unprotected,
        **{f"relisted_{st}": sum(1 for v in _relisted().values() if v == st) for st in ("pending", "confirmed", "cautionary")},
    }
    counts["check1_ok"] = (before_unprotected == 0 and adds_unprotected == 0 and rm_still_protected == 0
                           and rel_unprotected == 0)
    counts["check2_ok"] = missing == 0 and extra == 0 and master_unprotected == 0
    counts["ok"] = counts["check1_ok"] and counts["check2_ok"] and len(M) > 0
    sets = {"master_before": set(B), "filter": set(L), "remove": rm, "master_after": set(M), "relist": set(REL)}
    return counts, sets


def _latest_import_seq():
    from common import import_ledger
    seqs = [e["seq"] for e in import_ledger.entries() if e.get("kind") == "ladd-import"]
    return max(seqs) if seqs else None


def _load_idents(p: Path) -> set[str]:   # exactly import-ladd-filter.py's _load_idents
    return {l.strip().upper() for l in p.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()}


def check_import(t: Path, k: bytes) -> dict:
    before = {l.strip() for l in (t / "before.lst").read_text().splitlines() if l.strip()}
    listed = set().union(set(), *[_load_idents(p) for p in sorted(t.glob("filter-*.txt"))])
    supplied_rm = set().union(set(), *[_load_idents(p) for p in sorted(t.glob("remove-*.txt"))])
    counts, sets = evaluate(before, listed, supplied_rm, k)
    counts.update(relisted_after_removal(t, k))
    seq = _latest_import_seq()
    counts["import_seq"] = seq
    if seq is not None:
        with _db().conn() as c:
            # 2026-12-03: only the roles an import produces (the restore roles 'baseline'/'backup' are not among them;
            # iterating ROLES here raised KeyError 'baseline' and stopped the 12-03 00:50Z run after its import)
            for role, hs in sets.items():
                record(seq, role, hs, conn=c)
    return counts


def relisted_after_removal(t: Path, k: bytes) -> dict:
    """Counts only: how many removals a filter file dated after them lists again (by date, not by week; the import
    lifts those in a later week, pg_schema/0096). Needs $LADD_T/files.tsv (container file name -> the FAA file's date, written by import-ladd.sh)."""
    f = t / "files.tsv"
    if not f.exists():
        return {}
    dates = {l.split("\t")[0]: l.split("\t")[1] for l in f.read_text().splitlines() if "\t" in l}
    last_rm, last_listed = {}, {}
    for name, d in dates.items():
        p = t / name
        if not p.exists() or not d.strip():
            continue
        target = last_rm if name.startswith("remove-") else last_listed
        for x in (h(i, k) for i in _load_idents(p)):
            if x and d > target.get(x, ""):
                target[x] = d
    relisted = sum(1 for x, d in last_rm.items() if last_listed.get(x, "") > d)
    # 2026-12-03: these are now LIFTED by the import (faa_ladd_relists), unless they fall in the removal's own week
    return {"removals_relisted_by_a_later_filter": relisted}


def validate(k: bytes, seq: int | None = None) -> dict:
    """Re-run both checks later with no files: the master NOW against import `seq`'s look-aside version."""
    with _db().conn() as c:
        _ensure(c)
        if seq is None:
            r = c.execute("SELECT max(import_seq) AS s FROM faa_ladd_lookaside WHERE role = 'master_after'").fetchone()
            seq = r["s"] if r else None
        if seq is None:
            return {"ok": False, "why": "no look-aside version recorded yet (the next import records one)"}
        got = {role: {r["h"] for r in c.execute(
            "SELECT h FROM faa_ladd_lookaside WHERE import_seq = ? AND role = ?", (seq, role)).fetchall()}
            for role in ROLES}
        later_rm = {r["h"] for r in c.execute(
            "SELECT h FROM faa_ladd_lookaside WHERE import_seq > ? AND role = 'remove'", (seq,)).fetchall()}
    master, removals = _master_and_removals()
    REL = hash_map(_relisted(), k)
    M, RM = hash_map(master, k), hash_map(removals, k)
    rm = (set(RM) | got["remove"] | later_rm) - set(REL)   # lifted removals (relisted in a later week) are listed again
    # entries added after `seq` are fine; anything listed at `seq` and not removed since must still be here
    kept = got["master_after"] - rm
    counts = {
        "import_seq": seq, "master_now": len(M), "master_at_import": len(got["master_after"]),
        "still_listed": len(kept & set(M)), "dropped_without_removal": len(kept - set(M)),
        "additions_at_import": len(got["filter"] - got["master_before"]),
        "removals": len(rm), "removals_on_master": len(rm & set(M)),
        "master_not_protected": sum(1 for i in M.values() if not _protected(i)),
        "removals_still_protected": sum(1 for x, i in RM.items() if not _pia(i) and _protected(i)),
        "relisted": len(REL), "relisted_missing_from_master": len(set(REL) - set(M)),
        "relisted_not_protected": sum(1 for i in REL.values() if not _protected(i)),
    }
    counts["ok"] = (counts["dropped_without_removal"] == 0 and counts["removals_on_master"] == 0
                    and counts["relisted_missing_from_master"] == 0 and counts["relisted_not_protected"] == 0
                    and counts["master_not_protected"] == 0 and counts["removals_still_protected"] == 0)
    return counts


def restore_from_backups(t: Path, k: bytes, sources: list[dict]) -> dict:
    """Operator 2026-12-01: the 11-04 backup is the baseline (valid before the replace imports); last night's backup
    holds what today's replace dropped. Each is a list of identifiers in $LADD_T (base.lst, night.lst; RAM only).
    Both are compared by hash, anything on either that is not on the master and not covered by a recorded removal is
    ADDED back (never a delete), then checked through the lookup path, and both are kept as look-aside versions."""
    from common import import_ledger
    lists = {name: {l.strip().upper() for l in (t / f"{name}.lst").read_text().splitlines() if l.strip()}
             for name in ("base", "night") if (t / f"{name}.lst").exists()}
    master, removals = _master_and_removals()
    M, RMm = hash_map(master, k), hash_map(removals, k)
    rm = set(RMm) - set(hash_map(_relisted(), k))
    H = {name: hash_map(ids, k) for name, ids in lists.items()}
    b, n = set(H.get("base", {})), set(H.get("night", {}))
    counts = {"baseline_present": "base" in H, "baseline_entries": len(b), "backup_entries": len(n),
              "in_both": len(b & n), "baseline_only": len(b - n), "backup_only": len(n - b),
              "baseline_only_removed_since": len((b - n) & rm), "baseline_only_not_removed": len((b - n) - rm),
              "master_before": len(M), "removals": len(rm)}
    want = {**H.get("base", {}), **H.get("night", {})}
    to_add = {x: i for x, i in want.items() if x not in M and x not in rm}
    if to_add:
        import time
        now = time.time()
        with _db().conn() as c:
            c.executemany("INSERT OR IGNORE INTO faa_ladd_aircraft (n_number, updated_at) VALUES (?, ?)",
                          [(i, now) for i in sorted(to_add.values())])
    counts["added_back"] = len(to_add)
    counts["added_back_from_baseline_only"] = len(set(to_add) & (b - n))
    # the check, by hash through the lookup path
    master2, _ = _master_and_removals()
    M2 = hash_map(master2, k)
    kept = (b | n) - rm
    counts["master_after"] = len(M2)
    counts["backups_missing_from_master"] = len(kept - set(M2))
    counts["backups_not_protected"] = sum(1 for x in kept if not _protected(want[x]))
    counts["master_not_protected"] = sum(1 for i in M2.values() if not _protected(i))
    counts["removals_still_protected"] = sum(1 for x, i in RMm.items() if not _pia(i) and _protected(i))
    counts["removals_pia_form"] = sum(1 for i in RMm.values() if _pia(i))
    counts["added_since_backups"] = len(set(M2) - b - n)
    counts["ok"] = (counts["backups_missing_from_master"] == 0 and counts["backups_not_protected"] == 0
                    and counts["master_not_protected"] == 0 and counts["removals_still_protected"] == 0)
    body = {a: v for a, v in counts.items()}
    # 2026-12-02: this script runs in the poller container, whose image can predate 'ladd-restore' joining
    # import_ledger.KINDS (it stopped twice at this line); fall back to 'baseline', marked in the note.
    kind = _RESTORE_KIND if _RESTORE_KIND in import_ledger.KINDS else _RESTORE_FALLBACK
    e = import_ledger.stamp(kind, sources, body,
                            note=("" if kind == _RESTORE_KIND else "ladd-restore: ") + "operator 2026-12-01: 11-04 backup = baseline, plus last night's; add only, by hash")
    counts["ledger_seq"] = e["seq"]
    with _db().conn() as c:
        if b:
            record(e["seq"], "baseline", b, conn=c)
        if n:
            record(e["seq"], "backup", n, conn=c)
        record(e["seq"], "remove", rm, conn=c)
        record(e["seq"], "master_after", set(M2), conn=c)
    return counts


def _say(r: dict, what: str) -> None:
    print("[ladd-lookaside] " + ", ".join(f"{a} {b}" for a, b in r.items() if not a.endswith("ok")))
    if "check1_ok" in r:
        print(f"[ladd-lookaside] check 1 (before still protected, additions protected, removals not): "
              f"{'PASSED' if r['check1_ok'] else 'FAILED'}")
        print(f"[ladd-lookaside] check 2 (final list = before + additions - removals, each shows right): "
              f"{'PASSED' if r['check2_ok'] else 'FAILED'}")
    print(f"[ladd-lookaside] {what} " + ("PASSED" if r.get("ok") else "FAILED"))


def main(argv=None) -> int:
    a = list(sys.argv[1:] if argv is None else argv)
    if a[:1] == ["check"]:
        r = check_import(Path(os.environ["LADD_T"]), key())
        _say(r, "LOOK-ASIDE CHECK")
        print("[ladd-lookaside] look-aside version recorded for import seq " + json.dumps(r.get("import_seq")))
    elif a[:1] == ["restore"]:
        r = restore_from_backups(Path(os.environ["LADD_T"]), key(), json.loads(os.environ.get("LADD_SOURCES", "[]")))
        _say(r, "RESTORE CHECK")
    elif a[:1] == ["validate"]:
        seq = int(a[a.index("--seq") + 1]) if "--seq" in a else None
        r = validate(key(), seq)
        _say(r, "VALIDATE")
    else:
        print("usage: ladd_lookaside.py check | restore | validate [--seq N]", file=sys.stderr)
        return 64
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
