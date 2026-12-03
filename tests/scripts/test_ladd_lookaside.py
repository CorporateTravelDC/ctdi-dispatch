"""tests/scripts/test_ladd_lookaside.py -- 2026-12-01 (operator): ONE master list, never rebuilt; each import (and
the backup restore) keeps a look-aside version as keyed hashes only, and the master is checked against it:
(1) everything listed before still protected, additions protected, removals not; (2) the final list equals
before + additions - removals. Synthetic identifiers only, built at runtime (public scrub rule)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from common import db, import_ledger

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ladd_lookaside.py"
K = bytes(range(32))
A, B, C, D = ("N" + "71" + x for x in ("QA", "QB", "QC", "QD"))


def _la():
    spec = importlib.util.spec_from_file_location("ladd_lookaside_t", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture()
def la():
    db.init_db_v11()
    m = _la()
    with db.conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS faa_ladd_removals (n_number TEXT PRIMARY KEY, "
                  "removed_at DOUBLE PRECISION NOT NULL, source_file TEXT, note TEXT)")
        m._ensure(c)
        for t in ("faa_ladd_aircraft", "faa_ladd_removals", "faa_ladd_lookaside"):
            c.execute(f"DELETE FROM {t}")
    return m


def _put(*ids):
    with db.conn() as c:
        c.executemany("INSERT OR IGNORE INTO faa_ladd_aircraft (n_number, updated_at) VALUES (?, 0)", [(i,) for i in ids])


def _rm(*ids):
    with db.conn() as c:
        c.executemany("INSERT OR IGNORE INTO faa_ladd_removals (n_number, removed_at) VALUES (?, 0)", [(i,) for i in ids])
        c.executemany("DELETE FROM faa_ladd_aircraft WHERE n_number = ?", [(i,) for i in ids])


def test_both_forms_hash_the_same_and_the_hash_is_keyed(la):
    assert la.h(A, K) == la.h(A[1:], K)
    assert la.h(A, K) != la.h(A, bytes(32))
    assert A not in la.h(A, K)


def test_add_and_remove_pass_both_checks(la):
    _put(A, B, C)                      # master before
    before = {A, B, C}
    _put(D)                            # this import adds D
    _rm(C)                             # and removes C
    r, sets = la.evaluate(before, {A, D}, {C}, K)
    assert r["check1_ok"] and r["check2_ok"] and r["ok"]
    assert (r["additions"], r["before_removed_by_this_import"], r["missing"], r["extra"]) == (1, 1, 0, 0)
    # B is not in this file but was listed before: it stays (never a replace)
    assert r["before_still_protected"] == 2


def test_a_replace_that_drops_an_unremoved_entry_fails(la):
    _put(A, D)                         # B was listed before but dropped without a removal
    r, _ = la.evaluate({A, B}, {A, D}, set(), K)
    assert not r["check1_ok"] and r["before_not_protected"] == 1
    assert not r["check2_ok"] and r["missing"] == 1


def test_a_removal_left_on_the_list_fails(la):
    _put(A, B)
    with db.conn() as c:
        c.execute("INSERT INTO faa_ladd_removals (n_number, removed_at) VALUES (?, 0)", (B,))
    r, _ = la.evaluate({A, B}, {A}, set(), K)
    assert r["removals_still_protected"] == 1 and not r["ok"]


def test_validate_later_against_the_recorded_version(la, monkeypatch):
    _put(A, B)
    _, sets = la.evaluate({A}, {B}, set(), K)
    with db.conn() as c:
        for role, hs in sets.items():
            la.record(7, role, hs, conn=c)
    assert la.validate(K)["ok"]
    with db.conn() as c:               # something drops B without a removal
        c.execute("DELETE FROM faa_ladd_aircraft WHERE n_number = ?", (B,))
    v = la.validate(K)
    assert not v["ok"] and v["dropped_without_removal"] == 1
    _rm(B)                             # a recorded removal makes the drop legitimate
    assert la.validate(K)["ok"]


def test_restore_from_baseline_and_last_night_adds_only(la, tmp_path, monkeypatch):
    monkeypatch.setattr(import_ledger, "stamp", lambda *a, **k: {"seq": 90})
    _put(A)                            # today's master after the replace
    _rm(C)                             # C was removed since the baseline
    (tmp_path / "base.lst").write_text("\n".join([A, B, C]) + "\n")
    (tmp_path / "night.lst").write_text("\n".join([A, B[1:], D]) + "\n")
    r = la.restore_from_backups(tmp_path, K, [])
    assert r["ok"] and r["added_back"] == 2          # B (either form) and D; C stays removed
    assert db.faa_is_ladd(B) and db.faa_is_ladd(D) and not db.faa_is_ladd(C) and db.faa_is_ladd(A)
    assert r["in_both"] == 2 and r["baseline_only_removed_since"] == 1
    assert la.restore_from_backups(tmp_path, K, [])["added_back"] == 0   # safe to rerun
    with db.conn() as c:
        roles = {x["role"] for x in c.execute("SELECT role FROM faa_ladd_lookaside WHERE import_seq = 90")}
    assert {"baseline", "backup", "remove", "master_after"} <= roles


def test_nothing_identifying_is_stored(la):
    _put(A)
    _, sets = la.evaluate({A}, {A}, set(), K)
    with db.conn() as c:
        la.record(1, "master_after", sets["master_after"], conn=c)
        rows = [r["h"] for r in c.execute("SELECT h FROM faa_ladd_lookaside")]
    assert rows and all(len(x) == 64 and A not in x and A[1:] not in x for x in rows)


def test_every_ledger_kind_the_script_stamps_is_a_real_kind():
    """2026-12-02: the restore test stubbed import_ledger.stamp, so 'ladd-restore' was never checked against
    import_ledger.KINDS and the live restore stopped at its ledger entry. Read the kinds from the script itself."""
    import re
    src = SCRIPT.read_text()
    kinds = set(re.findall(r'import_ledger\.stamp\(\s*"([a-z-]+)"', src))
    kinds |= set(re.findall(r'_RESTORE_KIND, _RESTORE_FALLBACK = "([a-z-]+)", "([a-z-]+)"', src)[0])
    assert kinds and kinds <= set(import_ledger.KINDS), kinds - set(import_ledger.KINDS)


def test_restore_falls_back_when_the_container_ledger_is_older(la, tmp_path, monkeypatch):
    """2026-12-02: the poller image predated 'ladd-restore'; the restore must still write its entry."""
    seen = {}
    monkeypatch.setattr(import_ledger, "KINDS", tuple(k for k in import_ledger.KINDS if k != "ladd-restore"))
    monkeypatch.setattr(import_ledger, "stamp", lambda kind, *a, **k: seen.update(kind=kind, note=k.get("note", "")) or {"seq": 91})
    _put(A)
    (tmp_path / "night.lst").write_text(A + "\n" + B + "\n")
    assert la.restore_from_backups(tmp_path, K, [])["ok"]
    assert seen["kind"] == "baseline" and seen["note"].startswith("ladd-restore: ")


def test_check_import_records_its_roles_and_counts_relisted_removals(la, tmp_path, monkeypatch):
    """2026-12-03: check_import iterated ROLES (which now also names the restore roles) and raised KeyError
    'baseline' after the 00:50Z import; it also reports how many removals a LATER filter lists again."""
    monkeypatch.setattr(la, "_latest_import_seq", lambda: 5)
    _put(A)
    _rm(B)
    (tmp_path / "before.lst").write_text(A + "\n")
    (tmp_path / "filter-0.txt").write_text(A + "\n" + B + "\n")
    (tmp_path / "remove-1.txt").write_text(B + "\n")
    (tmp_path / "filter-2.txt").write_text(A + "\n" + B + "\n")
    (tmp_path / "files.tsv").write_text("filter-0.txt\t20260901\nremove-1.txt\t20260908\nfilter-2.txt\t20260915\n")
    r = la.check_import(tmp_path, K)
    assert r["ok"] and r["import_seq"] == 5
    assert r["removals_relisted_by_a_later_filter"] == 1
    with db.conn() as c:
        roles = {x["role"] for x in c.execute("SELECT role FROM faa_ladd_lookaside WHERE import_seq = 5")}
    assert roles == {"master_before", "filter", "remove", "master_after"}
