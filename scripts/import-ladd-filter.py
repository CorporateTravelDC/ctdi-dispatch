#!/usr/bin/env python3
"""scripts/import-ladd-filter.py

Manual weekly import for the FAA LADD (Limiting Aircraft Data Displayed)
privacy filter lists. The automated path (faa_registry.py's
_FAA_LADD_URL, https://registry.faa.gov/database/LADD_Aircraft.zip) has
redirected to an FAA office page since June 2026 and no longer produces
data -- the FAA now distributes current LADD data as two CUI (SP-PRVCY)
marked filter files instead: an "FAA Source" list and a broader
"Industry" list. Confirmed live 2026-08-31: the Industry file is a
strict superset of the FAA Source file (every FAA Source entry is also
in Industry), so importing the union is defensive, not redundant.

Both files are one-identifier-per-line, no header. Entries are NOT
exclusively N-numbers -- the real, current LADD dataset mixes US
N-numbers, foreign registration marks (A6-, A7-, C6-, CF-, D2-, etc.
prefixes), and flight-ID/callsign strings assigned to operations that
don't broadcast a tail-derived ident (confirmed live in the 2026-08-25
files: short operator-style callsign strings; examples withheld because the entries are CUI). faa_ladd_aircraft's
`n_number` column is a same-shape membership check regardless of which
of those three kinds a given value is -- see db.faa_is_ladd()'s callers
for the two consumers: the per-tail registry-lookup badge (checks a
resolved N-number) and demo/public-mirror scrubbing (checks raw
broadcast idents/callsigns too, see demo/scrub_rules.py).

This script contains no CUI content itself -- only parsing/import logic.
The actual filter files are supplied at runtime and never committed to
the repo (see docs/LADD_CUI_HANDLING.md).

Usage:
    PYTHONPATH=src python3 scripts/import-ladd-filter.py \\
        <faa_source_filter.txt> <industry_filter.txt>

    (a single file also works, e.g. for weeks the operator only has one)

    --stamp-only  hash the files and compare them with what is loaded, write a
                  ledger entry, change NOTHING in the tables. Used to record the
                  source of a load that predates the ledger (re-supply the same
                  files; "adds nothing new: yes" proves nothing would be added).

    --same-week fail|protect
                  2026-12-03 (operator): an aircraft named by a removal file AND
                  listed by a filter file dated in the same ISO week stops the
                  import before anything is written (exit 3, the default "fail").
                  "protect" keeps it listed under the cautionary protocol instead.

Removed, then listed again (2026-12-03, operator; replaces the permanent-removal
rule of pg_schema/0063). A filter file dated in a LATER week than an aircraft's
latest removal lifts that removal: the aircraft is listed again and tracked in
faa_ladd_relists (pg_schema/0096). It must then hold for two separate import
weeks -- still listed in the next import week's filter files. If it does, its
status is "confirmed"; if not, it stays protected anyway, status "cautionary",
note "Current status unknown. Protected on cautionary protocol." Only a removal
file dated after the relist takes it off again. Each file needs its FAA date
(from its name, or $dir/files.tsv written by scripts/import-ladd.sh), and the
re-addition must come from a different file: one file used as both a filter and
a remove file, or the same file under two dates, stops the import (exit 3).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from common import db  # noqa: E402


def _load_idents(path: Path) -> set[str]:
    idents: set[str] = set()
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            ident = line.strip().upper()
            if ident:
                idents.add(ident)
    return idents


CAUTION_NOTE = "Current status unknown. Protected on cautionary protocol."
REFUSE = 3   # preflight refusal: nothing written (import-ladd.sh puts the files back in the RAM intake)
RELIST_DDL = """CREATE TABLE IF NOT EXISTS faa_ladd_relists (
    n_number      TEXT PRIMARY KEY,
    removed_on    TEXT NOT NULL,
    removal_file  TEXT,
    relisted_on   TEXT NOT NULL,
    confirmed_on  TEXT,
    status        TEXT NOT NULL,
    note          TEXT,
    updated_at    DOUBLE PRECISION NOT NULL
)"""


def _date_in(name: str) -> str:
    import re
    m = re.search(r"20[0-9]{6}", name or "")
    return m.group(0) if m else ""


def _week(d: str) -> tuple[int, int]:
    import datetime
    return tuple(datetime.date(int(d[:4]), int(d[4:6]), int(d[6:8])).isocalendar()[:2])


def _canon(ident: str) -> str:
    """One key per aircraft: the N form of a US registration (N01AB and 01AB are one aircraft)."""
    keys = db.ladd_lookup_keys(ident)
    n_form = [x for x in keys if len(x) > 1 and x[0] == "N" and x[1].isdigit()]
    return n_form[0] if n_form else (keys[0] if keys else "")


def _file_info(paths: list[Path]) -> dict[Path, tuple[str, str]]:
    """path -> (FAA date YYYYMMDD, FAA file name). From files.tsv beside the files (container name, date, FAA name;
    written by scripts/import-ladd.sh) or else from the file's own name."""
    out = {}
    for p in paths:
        tsv = p.parent / "files.tsv"
        row = None
        if tsv.exists():
            for line in tsv.read_text().splitlines():
                f = line.split("\t")
                if f and f[0] == p.name:
                    row = f
                    break
        if row:
            out[p] = ((row[1] if len(row) > 1 else "").strip(), (row[2] if len(row) > 2 else p.name).strip())
        else:
            out[p] = (_date_in(p.name), p.name)
    return out


def _sources(paths: list[Path], remove_paths: list[Path]) -> list[dict]:
    """Ledger sources: basename, size, sha256, role, and (2026-12-03) the FAA date and file name, so a later import
    can tell a re-dated copy of an already-imported file from a new list."""
    from common import import_ledger
    info = _file_info(paths + remove_paths)
    return [{**import_ledger.file_meta(p), "role": ("remove" if p in remove_paths else "filter"),
             "date": info[p][0], "faa_name": info[p][1]} for p in paths + remove_paths]


def _ensure_relists(conn) -> None:
    from common import db_backend
    if db_backend.backend() != "postgres":   # postgres: pg_schema/0096 (scripts/pg-migrate.sh)
        conn.execute(RELIST_DDL)


def preflight(conn, paths: list[Path], remove_paths: list[Path], same_week: str) -> tuple[list[str], dict]:
    """The checks that must pass before anything is written. Returns (refusals, plan); counts and dates only."""
    from common import import_ledger
    refusals: list[str] = []
    info = _file_info(paths + remove_paths)
    meta = {p: import_ledger.file_meta(p)["sha256"] for p in paths + remove_paths}
    roles = {p: ("remove" if p in remove_paths else "filter") for p in paths + remove_paths}
    by_sha: dict[str, set] = {}
    for p, sh in meta.items():
        by_sha.setdefault(sh, set()).add(roles[p])
    both = sum(1 for v in by_sha.values() if len(v) > 1)
    if both:
        refusals.append(f"{both} file(s) supplied as both a filter file and a remove file")
    earlier = {}
    ledgered_weeks = []                          # (week, sha256) of filter files imported earlier, where dated
    for e in import_ledger.entries():
        if e.get("kind") != "ladd-import":
            continue
        import json as _json
        body = _json.loads(e["body"]) if isinstance(e["body"], str) else e["body"]
        for s in body.get("sources", []):
            if s.get("sha256") and s.get("role"):
                earlier.setdefault(s["sha256"], set()).add(s["role"])
                if s["role"] == "filter" and _date_in(s.get("date", "")):
                    ledgered_weeks.append((_week(s["date"]), s["sha256"]))
    crossed = sum(1 for p, sh in meta.items() if earlier.get(sh, set()) - {roles[p]})
    if crossed:
        refusals.append(f"{crossed} file(s) were imported earlier in the other role (filter vs remove)")

    listed: dict[str, set] = {}                    # canon -> {(FAA date, file sha256)}
    form: dict[str, str] = {}
    for p in paths:
        for i in _load_idents(p):
            k = _canon(i)
            if k:
                listed.setdefault(k, set()).add((info[p][0], meta[p]))
                form.setdefault(k, i)
    rm_dates: dict[str, set] = {}
    for p in remove_paths:
        for i in _load_idents(p):
            k = _canon(i)
            if k:
                rm_dates.setdefault(k, set()).add(info[p][0])
    import datetime
    db_rm: dict[str, tuple[str, bool, str]] = {}   # canon -> (date, is a file date, source file)
    for r in conn.execute("SELECT n_number, removed_at, source_file FROM faa_ladd_removals").fetchall():
        k = _canon(r["n_number"])
        fd = _date_in(r["source_file"] or "")
        d = fd or datetime.datetime.fromtimestamp(float(r["removed_at"] or 0), datetime.timezone.utc).strftime("%Y%m%d")
        if k and (k not in db_rm or d > db_rm[k][0]):
            db_rm[k] = (d, bool(fd), r["source_file"] or "")
    rel = {_canon(r["n_number"]): dict(r) for r in conn.execute(
        "SELECT n_number, removed_on, removal_file, relisted_on, confirmed_on, status, note FROM faa_ladd_relists").fetchall()}
    rm_file = {}
    for p in remove_paths:
        for i in _load_idents(p):
            k = _canon(i)
            if k and info[p][0] == max(rm_dates.get(k, {""})):
                rm_file[k] = info[p][1]
    rel_keys = set(rel)
    undated = [p for p in paths + remove_paths if not info[p][0]]
    if undated and (remove_paths or any(k in db_rm or k in rel_keys for k in listed)):
        refusals.append(f"{len(undated)} file(s) carry no FAA date (YYYYMMDD in the name), and removals are involved: "
                        f"the same-week rule cannot be checked")
        return refusals, {}
    filter_weeks = sorted({_week(info[p][0]) for p in paths if info[p][0]})
    file_weeks = [(_week(info[p][0]), meta[p]) for p in paths if info[p][0]] + ledgered_weeks

    plan = {"lift": {}, "drop_relist": set(), "same_week": 0, "same_week_dates": set(), "redated_copy": 0}
    for k in set(rm_dates) | set(db_rm) | set(rel):
        file_dated = set(rm_dates.get(k, set()))
        if k in db_rm and db_rm[k][1]:
            file_dated.add(db_rm[k][0])
        rd_all = file_dated or ({db_rm[k][0]} if k in db_rm else set())
        r = rel.get(k)
        if not rd_all and r:
            rd_all = {r["removed_on"]}         # lifted earlier (its removal row is gone): still decide its status
        rd = max(rd_all) if rd_all else ""
        if r and rd and _week(rd) > _week(r["relisted_on"]):
            plan["drop_relist"].add(k)          # removed again after the relist: the newer removal stands
            r = None
        if not rd:
            continue                            # a relist row with no removal on record: nothing to lift
        ls = listed.get(k, set())
        clash = sorted({d for d, _ in ls for x in file_dated if _week(d) == _week(x)})
        # the re-addition must come from a different file: a later-dated copy of a file from the removal's week or
        # before (same bytes) is the old list again, not a new listing
        old = {sh for w, sh in file_weeks if w <= _week(rd)}
        later_any = sorted(d for d, sh in ls if _week(d) > _week(rd))
        later = sorted(d for d, sh in ls if _week(d) > _week(rd) and sh not in old)
        if later_any and not later and not r:
            plan["redated_copy"] += 1
        status = None
        if clash:
            plan["same_week"] += 1
            plan["same_week_dates"].update(clash)
            if same_week != "protect":
                continue
            relisted_on, status = (r["relisted_on"] if r else clash[0]), "cautionary"
        elif r:
            relisted_on = r["relisted_on"]
        elif later:
            relisted_on = later[0]
        else:
            continue                            # removal stands: never listed in a later week
        confirmed_on = r.get("confirmed_on") if r else None
        if status is None:
            if r and r["status"] in ("confirmed", "cautionary"):
                status = r["status"]            # settled earlier; a cautionary entry stays cautionary
            else:
                nxt = [w for w in filter_weeks if w > _week(relisted_on)]
                if not nxt:
                    status = "pending"          # the next import week decides
                else:
                    # held = listed by a DIFFERENT file in the next import week (a repeat of the relisting file proves
                    # nothing about the second week)
                    first = {sh for d, sh in ls if _week(d) == _week(relisted_on)}
                    held = sorted(d for d, sh in ls if _week(d) == nxt[0] and sh not in first)
                    status, confirmed_on = ("confirmed", held[0]) if held else ("cautionary", None)
        plan["lift"][k] = {
            "n_number": (r["n_number"] if r else form.get(k, k)), "removed_on": rd,
            "removal_file": rm_file.get(k) or (db_rm[k][2] if k in db_rm else (r or {}).get("removal_file")),
            "relisted_on": relisted_on, "confirmed_on": confirmed_on, "status": status,
            "note": CAUTION_NOTE if status == "cautionary" else None}
    if plan["same_week"] and same_week != "protect":
        refusals.append(f"{plan['same_week']} aircraft named by a removal file AND listed by a filter file in the same "
                        f"week (file dates {', '.join(sorted(plan['same_week_dates']))}); hard fail by default. "
                        f"To keep them protected under the cautionary protocol instead, rerun with --same-week protect")
    return refusals, plan


def apply_relists(conn, plan: dict) -> dict:
    """Lift each relisted removal (every stored form), list the aircraft, and record its status. Counts only."""
    import time
    now = time.time()
    for k in plan.get("drop_relist", ()):
        conn.execute("DELETE FROM faa_ladd_relists WHERE n_number IN ("
                     + ",".join("?" * len(db.ladd_lookup_keys(k))) + ")", tuple(db.ladd_lookup_keys(k)))
    counts = {"relisted": 0, "pending": 0, "confirmed": 0, "cautionary": 0,
              "removed_again_after_relist": len(plan.get("drop_relist", ()))}
    for k, v in plan.get("lift", {}).items():
        forms = sorted(set(db.ladd_lookup_keys(k)) | set(db.ladd_lookup_keys(v["n_number"])))
        conn.execute("DELETE FROM faa_ladd_removals WHERE n_number IN (" + ",".join("?" * len(forms)) + ")", tuple(forms))
        conn.execute("DELETE FROM faa_ladd_relists WHERE n_number IN (" + ",".join("?" * len(forms)) + ")", tuple(forms))
        conn.execute("INSERT INTO faa_ladd_relists (n_number, removed_on, removal_file, relisted_on, confirmed_on, "
                     "status, note, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (v["n_number"], v["removed_on"], v["removal_file"], v["relisted_on"], v["confirmed_on"],
                      v["status"], v["note"], now))
        conn.execute("INSERT OR IGNORE INTO faa_ladd_aircraft (n_number, updated_at) VALUES (?, ?)", (v["n_number"], now))
        counts["relisted"] += 1
        counts[v["status"]] += 1
    return counts


def _apply_removals(conn) -> tuple[int, int]:
    """Delete every recorded removal from faa_ladd_aircraft.

    Runs after EVERY import, not just when --remove is passed. The filter
    files are re-read in full each week and routinely still contain entries
    the FAA's own remove file withdrew (verified 2026-09-22: 2 of the 29
    entries in the 0915 remove file were still in the 0922 Industry file), so
    a removal only stays applied if it is re-applied every time.
    """
    rows = conn.execute("SELECT n_number FROM faa_ladd_removals").fetchall()
    removals = [r["n_number"] for r in rows]
    if not removals:
        return 0, 0
    # 2026-11-04: delete EVERY stored form of each removal (db.ladd_lookup_keys: "N01AB" and "01AB").
    # An exact-string delete left 2 removed aircraft withheld when the remove file and the filter file
    # listed them in different forms; the exhaustive check through db.faa_is_ladd() caught it.
    keys = sorted({k for r in removals for k in db.ladd_lookup_keys(r)})
    deleted = 0
    for i in range(0, len(keys), 500):
        chunk = keys[i:i + 500]
        cur = conn.execute("DELETE FROM faa_ladd_aircraft WHERE n_number IN ("
                           + ",".join("?" * len(chunk)) + ")", tuple(chunk))
        deleted += cur.rowcount
    return len(removals), deleted


def _record_removals(conn, path: Path, source_name: str | None = None) -> tuple[int, int]:
    """Record a remove-file's identifiers. Idempotent. source_file = the FAA file name (2026-12-03: it carries the
    removal's date, which the relist rule compares; a later-dated file replaces an earlier one's name)."""
    import time
    idents = _load_idents(path)
    name = source_name or path.name
    before = conn.execute(
        "SELECT count(*) AS n FROM faa_ladd_removals").fetchone()["n"]
    now = time.time()
    old = {r["n_number"]: r["source_file"] or "" for r in conn.execute(
        "SELECT n_number, source_file FROM faa_ladd_removals").fetchall()}
    for ident in sorted(idents):
        conn.execute(
            "INSERT INTO faa_ladd_removals (n_number, removed_at, source_file) "
            "VALUES (?, ?, ?) ON CONFLICT (n_number) DO NOTHING",
            (ident, now, name))
        if ident in old and _date_in(name) > _date_in(old[ident]):
            conn.execute("UPDATE faa_ladd_removals SET source_file = ? WHERE n_number = ?", (name, ident))
    after = conn.execute(
        "SELECT count(*) AS n FROM faa_ladd_removals").fetchone()["n"]
    return len(idents), after - before


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)

    # --remove FILE may be given any number of times; everything else is a
    # filter file. Kept as a flag rather than positional so an operator cannot
    # accidentally pass a remove file as a filter file and ADD all 29 entries
    # they meant to delete.
    args = sys.argv[1:]
    remove_paths: list[Path] = []
    filter_args: list[str] = []
    stamp_only = False
    same_week = "fail"
    i = 0
    while i < len(args):
        if args[i] == "--same-week":
            if i + 1 >= len(args) or args[i + 1] not in ("fail", "protect"):
                print("XX --same-week needs fail or protect", file=sys.stderr)
                sys.exit(2)
            same_week = args[i + 1]
            i += 2
        elif args[i] == "--stamp-only":
            stamp_only = True
            i += 1
        elif args[i] == "--remove":
            if i + 1 >= len(args):
                print("XX --remove needs a file argument", file=sys.stderr)
                sys.exit(2)
            remove_paths.append(Path(args[i + 1]))
            i += 2
        else:
            filter_args.append(args[i])
            i += 1

    paths = [Path(p) for p in filter_args]
    for p in paths + remove_paths:
        if not p.is_file():
            print(f"XX not a file: {p}", file=sys.stderr)
            sys.exit(1)

    db.init_db_v11()
    before = db.faa_ladd_count()

    # 2026-12-03 (operator): same-week removal + listing = hard fail; the re-addition must be a different file.
    # Checked before anything is written, in --stamp-only too; exit 3 = refused, nothing changed.
    try:
        with db.conn() as c:
            _ensure_relists(c)
            c.execute("SELECT count(*) AS n FROM faa_ladd_relists").fetchone()
    except Exception:
        print("[import-ladd-filter] REFUSED: table faa_ladd_relists is missing: run scripts/pg-migrate.sh "
              "(pg_schema/0096) first; nothing was written", file=sys.stderr)
        sys.exit(REFUSE)
    with db.conn() as c:
        refusals, plan = preflight(c, paths, remove_paths, same_week)
    for r in refusals:
        print(f"[import-ladd-filter] REFUSED: {r}", file=sys.stderr)
    if refusals:
        print("[import-ladd-filter] nothing was written", file=sys.stderr)
        sys.exit(REFUSE)
    st = {}
    for v in plan["lift"].values():
        st[v["status"]] = st.get(v["status"], 0) + 1
    print(f"[import-ladd-filter] removed, then listed again in a later week: {len(plan['lift'])} "
          f"(pending {st.get('pending', 0)}, confirmed {st.get('confirmed', 0)}, cautionary {st.get('cautionary', 0)}); "
          f"same-week clashes {plan['same_week']} ({same_week})")

    combined: set[str] = set()
    for p in paths:
        idents = _load_idents(p)
        print(f"[import-ladd-filter] {p.name}: {len(idents)} unique identifiers")
        combined |= idents

    if len(paths) > 1:
        print(f"[import-ladd-filter] union across {len(paths)} file(s): "
              f"{len(combined)} unique identifiers")

    # 2026-10-09: compare what these files would load with what IS loaded
    # (removals applied to both sides). Counts only -- never an identifier.
    with db.conn() as c:
        loaded = {r["n_number"] for r in c.execute("SELECT n_number FROM faa_ladd_aircraft").fetchall()}
        removed = {r["n_number"] for r in c.execute("SELECT n_number FROM faa_ladd_removals").fetchall()}
    for rp in remove_paths:
        removed |= _load_idents(rp)
    # 2026-11-04: a removal matches every stored form of an identifier (N01AB / 01AB), as _apply_removals deletes
    removed_forms = {k for r in removed for k in db.ladd_lookup_keys(r)}
    effective = {x for x in combined if not any(k in removed_forms for k in db.ladd_lookup_keys(x))}
    # 2026-12-01 (operator): additive only. Entries on the list but not in this file are KEPT (only a removal file
    # takes one off), so they are reported as kept, never as dropped.
    diff = {"would_add": len(effective - loaded), "not_in_file_kept": len(loaded - effective)}
    identical = bool(combined) and diff["would_add"] == 0
    print(f"[import-ladd-filter] vs loaded table: +{diff['would_add']} new; {diff['not_in_file_kept']} listed but not "
          f"in this file (kept: only a removal file takes an entry off) -- adds nothing new: {'yes' if identical else 'no'}")

    if stamp_only:
        from common import import_ledger
        sources = _sources(paths, remove_paths)
        entry = import_ledger.stamp("ladd-import", sources, {
            "faa_ladd_aircraft": before, "filter_union": len(combined), **diff,
            "identical_to_loaded": identical},
            note="stamp-only: tables unchanged; records the source of the existing load")
        print(f"[import-ladd-filter] STAMP ONLY (tables unchanged): ledger seq {entry['seq']} "
              f"{entry['entry_hash'][:16]} ({len(sources)} source file(s) hashed)")
        return

    # ADD only (2026-12-01, operator): never a replace. The insert is done here rather than through
    # db.faa_upsert_ladd so it is add-only even in an image built before that function stopped replacing.
    if combined:
        import time as _time
        _now = _time.time()
        with db.conn() as c:
            c.executemany("INSERT OR IGNORE INTO faa_ladd_aircraft (n_number, updated_at) VALUES (?, ?)",
                          [(n, _now) for n in sorted(combined)])

    info = _file_info(remove_paths)
    with db.conn() as c:
        for rp in remove_paths:
            seen, added = _record_removals(c, rp, info[rp][1])
            print(f"[import-ladd-filter] {rp.name}: {seen} removal(s), "
                  f"{added} newly recorded")
        relists = apply_relists(c, plan)
        print(f"[import-ladd-filter] relisted after a removal: {relists['relisted']} (pending {relists['pending']}, "
              f"confirmed {relists['confirmed']}, cautionary {relists['cautionary']}); "
              f"removed again after a relist: {relists['removed_again_after_relist']}")
        recorded, deleted = _apply_removals(c)
        if recorded:
            print(f"[import-ladd-filter] removals: {recorded} recorded, "
                  f"{deleted} deleted from faa_ladd_aircraft this run")
        after = c.execute(
            "SELECT count(*) AS n FROM faa_ladd_aircraft").fetchone()["n"]

    print(f"[import-ladd-filter] faa_ladd_aircraft: {before} -> {after} entries")

    # 2026-10-09: provable record of WHICH files produced this state (basename,
    # size, SHA-256) and the resulting counts -- hashes and counts only, no
    # identifiers (common/import_ledger.py, pg_schema/0074).
    from common import import_ledger
    sources = _sources(paths, remove_paths)
    with db.conn() as c:
        removals_total = c.execute(
            "SELECT count(*) AS n FROM faa_ladd_removals").fetchone()["n"]
    entry = import_ledger.stamp("ladd-import", sources, {
        "faa_ladd_aircraft_before": before, "faa_ladd_aircraft_after": after,
        "filter_union": len(combined), "faa_ladd_removals": removals_total, **diff,
        **{f"relist_{a}": b for a, b in relists.items()}, "same_week_rule": same_week})
    print(f"[import-ladd-filter] ledger: seq {entry['seq']} {entry['entry_hash'][:16]} "
          f"({len(sources)} source file(s) hashed)")
    if after == before and before != 0:
        print("[import-ladd-filter] WARNING: count unchanged -- verify this "
              "week's files actually differ from last week's, or that this "
              "isn't a re-run against the same data.", file=sys.stderr)


if __name__ == "__main__":
    main()
