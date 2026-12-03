"""tests/scripts/test_ladd_relists.py -- 2026-12-03 (operator): removed, then listed again.

A filter file dated in a LATER week than an aircraft's removal lists it again (faa_ladd_relists, pg_schema/0096); it
must hold for two separate import weeks, else it stays protected with the cautionary note. A removal and a listing in
the SAME week stops the import before anything is written (exit 3) unless --same-week protect; the re-addition must
come from a different file. Synthetic identifiers only, built at runtime (public scrub rule)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from common import db, import_ledger

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "import-ladd-filter.py"
LA = REPO / "scripts" / "ladd_lookaside.py"
A, B, C, D = ("N" + "73" + x for x in ("RA", "RB", "RC", "RD"))
K = bytes(range(32))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture()
def imp():
    db.init_db_v11()
    m = _load("import_ladd_filter_r", SCRIPT)
    with db.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS faa_ladd_removals (n_number TEXT PRIMARY KEY, "
                  "removed_at DOUBLE PRECISION NOT NULL, source_file TEXT, note TEXT)")
        m._ensure_relists(c)
        for t in ("faa_ladd_aircraft", "faa_ladd_removals", "faa_ladd_relists"):
            c.execute(f"DELETE FROM {t}")
        import_ledger._ensure(c)
        c.execute("DELETE FROM reference_import_ledger")
    return m


def _f(tmp, name, *ids):
    """A remove file ends in an extra blank line (skipped on load), so a one-line remove file and a one-line filter
    file are never the same bytes -- the importer refuses one file used in both roles."""
    p = tmp / name
    p.write_text("\n".join(ids) + "\n" + ("\n" if "remove" in name else ""))
    return p


def _run(imp, filters, removes, same_week="fail"):
    with db.conn() as c:
        refusals, plan = imp.preflight(c, filters, removes, same_week)
    if refusals:
        return refusals, None
    with db.conn() as c:
        for rp in removes:
            imp._record_removals(c, rp, imp._file_info([rp])[rp][1])
        counts = imp.apply_relists(c, plan)
        imp._apply_removals(c)
    return [], counts


def _rel():
    with db.conn() as c:
        return {r["n_number"]: dict(r) for r in c.execute("SELECT * FROM faa_ladd_relists")}


def test_dates_and_weeks(imp):
    assert imp._date_in("LADD_Industry_CUI_20261201.txt") == "20261201" and imp._date_in("x.txt") == ""
    assert imp._week("20261130") == imp._week("20261206") != imp._week("20261207")   # ISO weeks run Monday-Sunday
    assert imp._canon(A[1:]) == A


def test_file_info_reads_files_tsv_written_by_import_ladd(imp, tmp_path):
    p = _f(tmp_path, "filter-0.txt", A)
    (tmp_path / "files.tsv").write_text("filter-0.txt\t20260907\tLADD_Industry_X_20260907.txt\n")
    assert imp._file_info([p])[p] == ("20260907", "LADD_Industry_X_20260907.txt")


def test_removed_then_listed_two_weeks_running_is_confirmed(imp, tmp_path):
    rm = _f(tmp_path, "LADD_remove_20260907.txt", A)
    f1 = _f(tmp_path, "LADD_Industry_20260914.txt", A, B)
    f2 = _f(tmp_path, "LADD_Industry_20260921.txt", A, B, C)
    refusals, counts = _run(imp, [f1, f2], [rm])
    assert refusals == [] and counts["relisted"] == 1 and counts["confirmed"] == 1
    r = _rel()[A]
    assert (r["removed_on"], r["relisted_on"], r["confirmed_on"], r["status"], r["note"]) == \
        ("20260907", "20260914", "20260921", "confirmed", None)
    with db.conn() as c:
        assert c.execute("SELECT count(*) AS n FROM faa_ladd_removals").fetchone()["n"] == 0
        c.execute("INSERT OR IGNORE INTO faa_ladd_aircraft (n_number, updated_at) VALUES (?, 0)", (B,))
    assert db.faa_is_ladd(A) and db.faa_is_ladd(A[1:])


def test_not_holding_the_next_week_stays_protected_with_the_note(imp, tmp_path):
    rm = _f(tmp_path, "LADD_remove_20260907.txt", A)
    f1 = _f(tmp_path, "LADD_Industry_20260914.txt", A)
    f2 = _f(tmp_path, "LADD_Industry_20260921.txt", B)
    _, counts = _run(imp, [f1, f2], [rm])
    r = _rel()[A]
    assert counts["cautionary"] == 1 and r["status"] == "cautionary"
    assert r["note"] == "Current status unknown. Protected on cautionary protocol."
    assert db.faa_is_ladd(A)


def test_relisted_in_the_last_week_is_pending_then_decided_by_the_next_import(imp, tmp_path):
    rm = _f(tmp_path, "LADD_remove_20260907.txt", A)
    f1 = _f(tmp_path, "LADD_Industry_20260914.txt", A)
    _, counts = _run(imp, [f1], [rm])
    assert counts["pending"] == 1 and _rel()[A]["status"] == "pending" and db.faa_is_ladd(A)
    f2 = _f(tmp_path, "LADD_Industry_20260921.txt", A)
    _, counts = _run(imp, [f2], [])
    assert counts["confirmed"] == 1 and _rel()[A]["confirmed_on"] == "20260921"


def test_a_pending_entry_missing_the_next_week_becomes_cautionary(imp, tmp_path):
    _run(imp, [_f(tmp_path, "LADD_Industry_20260914.txt", A)], [_f(tmp_path, "LADD_remove_20260907.txt", A)])
    _run(imp, [_f(tmp_path, "LADD_Industry_20260921.txt", B)], [])
    assert _rel()[A]["status"] == "cautionary" and db.faa_is_ladd(A)


def test_same_week_removal_and_listing_is_a_hard_fail_by_default(imp, tmp_path):
    rm = _f(tmp_path, "LADD_remove_20260907.txt", A)
    f = _f(tmp_path, "LADD_Industry_20260909.txt", A)            # same ISO week, different day
    refusals, _ = _run(imp, [f], [rm])
    assert len(refusals) == 1 and "same week" in refusals[0] and A not in refusals[0] and "20260909" in refusals[0]
    with db.conn() as c:                                          # nothing written
        assert c.execute("SELECT count(*) AS n FROM faa_ladd_removals").fetchone()["n"] == 0
        assert c.execute("SELECT count(*) AS n FROM faa_ladd_relists").fetchone()["n"] == 0


def test_same_week_protect_keeps_it_protected_under_the_cautionary_note(imp, tmp_path):
    rm = _f(tmp_path, "LADD_remove_20260907.txt", A)
    f = _f(tmp_path, "LADD_Industry_20260907.txt", A)
    refusals, counts = _run(imp, [f], [rm], same_week="protect")
    assert refusals == [] and counts["cautionary"] == 1
    assert _rel()[A]["note"].startswith("Current status unknown") and db.faa_is_ladd(A)


def test_the_re_addition_must_be_a_different_file(imp, tmp_path):
    old = _f(tmp_path, "LADD_Industry_20260831.txt", A, C)
    rm = _f(tmp_path, "LADD_remove_20260908.txt", A)                        # removal week = that week
    redated = tmp_path / "LADD_Industry_20260914.txt"
    redated.write_bytes(old.read_bytes())                                   # the removal week's list, re-dated
    refusals, counts = _run(imp, [old, redated], [rm])                      # both in one run
    assert refusals == [] and counts["relisted"] == 0 and not db.faa_is_ladd(A)
    import_ledger.stamp("ladd-import", imp._sources([old], []), {})         # or the old one imported in an earlier run
    refusals, counts = _run(imp, [redated], [rm])
    assert refusals == [] and counts["relisted"] == 0 and not db.faa_is_ladd(A)
    both = _f(tmp_path, "LADD_Industry_20260928.txt", C)
    (tmp_path / "LADD_remove_20260928.txt").write_bytes(both.read_bytes())
    refusals, _ = _run(imp, [both], [tmp_path / "LADD_remove_20260928.txt"])
    assert any("both a filter file and a remove file" in r for r in refusals)


def test_a_repeat_of_the_relisting_file_does_not_prove_the_second_week(imp, tmp_path):
    rm = _f(tmp_path, "LADD_remove_20260907.txt", A)
    f1 = _f(tmp_path, "LADD_Industry_20260914.txt", A, B)
    f2 = tmp_path / "LADD_Industry_20260921.txt"
    f2.write_bytes(f1.read_bytes())
    _, counts = _run(imp, [f1, f2], [rm])
    assert counts["cautionary"] == 1 and db.faa_is_ladd(A)


def test_undated_files_are_fine_when_no_removal_is_involved(imp, tmp_path):
    refusals, counts = _run(imp, [_f(tmp_path, "filter-0.txt", C)], [])
    assert refusals == [] and counts["relisted"] == 0
    refusals, _ = _run(imp, [_f(tmp_path, "filter-1.txt", C)], [_f(tmp_path, "remove-2.txt", D)])
    assert any("no FAA date" in r for r in refusals)


def test_a_file_imported_earlier_in_the_other_role_is_refused(imp, tmp_path):
    rm = _f(tmp_path, "LADD_remove_20260907.txt", C)
    import_ledger.stamp("ladd-import", [{**import_ledger.file_meta(rm), "role": "remove"}], {})
    refusals, _ = _run(imp, [rm], [])
    assert any("other role" in r for r in refusals)


def test_removal_before_any_later_listing_still_stands(imp, tmp_path):
    f0 = _f(tmp_path, "LADD_Industry_20260831.txt", A, B)
    rm = _f(tmp_path, "LADD_remove_20260907.txt", A)
    f1 = _f(tmp_path, "LADD_Industry_20260914.txt", B)
    with db.conn() as c:
        c.executemany("INSERT OR IGNORE INTO faa_ladd_aircraft (n_number, updated_at) VALUES (?, 0)", [(A,), (B,)])
    _, counts = _run(imp, [f0, f1], [rm])
    assert counts["relisted"] == 0 and not db.faa_is_ladd(A) and db.faa_is_ladd(B)


def test_a_removal_dated_after_the_relist_takes_it_off_again(imp, tmp_path):
    _run(imp, [_f(tmp_path, "LADD_Industry_20260914.txt", A), _f(tmp_path, "LADD_Industry_20260921.txt", A, B)],
         [_f(tmp_path, "LADD_remove_20260907.txt", A)])
    assert _rel()[A]["status"] == "confirmed"
    _, counts = _run(imp, [_f(tmp_path, "LADD_Industry_20261005.txt", B)], [_f(tmp_path, "LADD_remove_20260928.txt", A)])
    assert counts["removed_again_after_relist"] == 1 and A not in _rel() and not db.faa_is_ladd(A)


def test_replaying_the_whole_history_is_idempotent(imp, tmp_path):
    files = [_f(tmp_path, "LADD_Industry_20260914.txt", A), _f(tmp_path, "LADD_Industry_20260921.txt", A, B)]
    rm = [_f(tmp_path, "LADD_remove_20260907.txt", A)]
    _run(imp, files, rm)
    first = _rel()[A]
    _, counts = _run(imp, files, rm)
    again = _rel()[A]
    assert counts["relisted"] == 1 and {k: again[k] for k in ("status", "relisted_on", "confirmed_on")} == \
        {k: first[k] for k in ("status", "relisted_on", "confirmed_on")}
    with db.conn() as c:
        assert c.execute("SELECT count(*) AS n FROM faa_ladd_removals").fetchone()["n"] == 0


def test_removal_source_file_keeps_the_latest_dated_name(imp, tmp_path):
    with db.conn() as c:
        imp._record_removals(c, _f(tmp_path, "r1", C), "LADD_remove_20260907.txt")
        imp._record_removals(c, _f(tmp_path, "r2", C), "LADD_remove_20260921.txt")
        imp._record_removals(c, _f(tmp_path, "r3", C), "LADD_remove_20260914.txt")
        assert c.execute("SELECT source_file FROM faa_ladd_removals").fetchone()["source_file"] == "LADD_remove_20260921.txt"


def test_the_command_line_refuses_with_exit_3_and_names_no_identifier(imp, tmp_path, monkeypatch, capsys):
    rm = _f(tmp_path, "LADD_remove_20260907.txt", D)
    f = _f(tmp_path, "LADD_Industry_20260907.txt", D)
    monkeypatch.setattr(sys, "argv", ["import-ladd-filter.py", "--stamp-only", str(f), "--remove", str(rm)])
    with pytest.raises(SystemExit) as e:
        imp.main()
    out = capsys.readouterr()
    assert e.value.code == 3 and "REFUSED" in out.err
    assert D not in out.out + out.err and D[1:] not in out.out + out.err


def test_the_look_aside_checks_count_a_relist_as_listed(imp, tmp_path):
    la = _load("ladd_lookaside_r", LA)
    la._ensure(db.conn().__enter__())
    with db.conn() as c:
        c.execute("DELETE FROM faa_ladd_lookaside")
        c.executemany("INSERT OR IGNORE INTO faa_ladd_aircraft (n_number, updated_at) VALUES (?, 0)", [(B,)])
    rm = _f(tmp_path, "LADD_remove_20260907.txt", A)
    files = [_f(tmp_path, "LADD_Industry_20260914.txt", A, B), _f(tmp_path, "LADD_Industry_20260921.txt", B)]
    _run(imp, files, [rm])
    with db.conn() as c:
        c.executemany("INSERT OR IGNORE INTO faa_ladd_aircraft (n_number, updated_at) VALUES (?, 0)", [(B,)])
    counts, sets = la.evaluate({B}, {A, B}, {A}, K)
    assert counts["ok"], counts
    assert counts["relisted"] == 1 and counts["relisted_cautionary"] == 1 and counts["relisted_not_protected"] == 0
    assert counts["removals"] == 0 and sets["relist"] == {la.h(A, K)}
    with db.conn() as c:
        la.record(7, "master_after", sets["master_after"], conn=c)
        la.record(7, "remove", {la.h(A, K)}, conn=c)            # an older version that still had it as a removal
        la.record(7, "master_before", set(), conn=c)
    v = la.validate(K, 7)
    assert v["ok"], v
    assert v["relisted_missing_from_master"] == 0


def test_the_look_aside_relist_count_reads_the_three_column_files_tsv(imp, tmp_path):
    la = _load("ladd_lookaside_t3", LA)
    _f(tmp_path, "remove-0.txt", A)
    _f(tmp_path, "filter-1.txt", A)
    (tmp_path / "files.tsv").write_text("remove-0.txt\t20260907\tLADD_remove_X_20260907.txt\n"
                                        "filter-1.txt\t20260914\tLADD_Industry_X_20260914.txt\n")
    assert la.relisted_after_removal(tmp_path, K) == {"removals_relisted_by_a_later_filter": 1}


def test_every_new_statement_translates_for_postgres(imp):
    from common import db_backend
    for sql in ("SELECT n_number, removed_on, removal_file, relisted_on, confirmed_on, status, note FROM faa_ladd_relists",
                "DELETE FROM faa_ladd_relists WHERE n_number IN (?,?)",
                "INSERT INTO faa_ladd_relists (n_number, removed_on, removal_file, relisted_on, confirmed_on, status, note, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                "UPDATE faa_ladd_removals SET source_file = ? WHERE n_number = ?",
                "INSERT OR IGNORE INTO faa_ladd_aircraft (n_number, updated_at) VALUES (?, ?)"):
        out = db_backend.translate_sql(sql)
        assert "?" not in out and "OR IGNORE" not in out and ("%s" in out) == ("?" in sql), out
