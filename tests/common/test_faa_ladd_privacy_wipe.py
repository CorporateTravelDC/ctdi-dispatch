"""
Regression test for the 2026-08-25 C-31/C-14 fix (Opus blind review):
db.faa_upsert_ladd() used to unconditionally DELETE + re-insert the FAA
LADD privacy opt-out list, so any upstream hiccup that made the parse come
back empty (redirect swallowed as a valid zip, format change, transient
outage -- all non-fatal per faa_registry.py's own except clause) silently
wiped every previously-protected tail number's privacy flag to false, with
nothing louder than an info-level "0 entries stored" line. Confirmed live:
faa_ladd_aircraft held 0 rows. This locks in the corrected contract: an
empty replacement is refused, not applied.
"""
import tempfile
from pathlib import Path

import common.db as db


def test_faa_upsert_ladd_refuses_to_wipe_on_empty_input():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    orig_db_path = db._db_path
    try:
        db._db_path = lambda: Path(tmp.name)
        db.init_db_all()

        stored = db.faa_upsert_ladd(["Q43CH", "Q8M5S", "Q5T5C"])
        assert stored == 3
        assert db.faa_ladd_count() == 3

        # The regression: an empty parse result must NOT clear the table.
        refused = db.faa_upsert_ladd([])
        assert refused == 3, (
            "an empty LADD parse must leave the existing privacy list "
            "intact -- this is the exact wipe-to-zero the FAA LADD privacy "
            "list actually suffered live"
        )
        assert db.faa_ladd_count() == 3

        # 2026-12-01 (operator: never a replace, only add / remove / validate): a later list ADDS; nothing that is
        # absent from it is dropped. Only a removal file takes an entry off (scripts/import-ladd-filter.py --remove).
        after = db.faa_upsert_ladd(["Q1T45"])
        assert after == 4
        assert db.faa_ladd_count() == 4
    finally:
        db._db_path = orig_db_path
        Path(tmp.name).unlink(missing_ok=True)


def test_faa_upsert_ladd_ignores_blank_strings_without_treating_as_empty():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    orig_db_path = db._db_path
    try:
        db._db_path = lambda: Path(tmp.name)
        db.init_db_all()

        db.faa_upsert_ladd(["Q43CH"])
        # blank/whitespace noise is ignored; the real entry is ADDED beside the existing one (never a replace)
        stored = db.faa_upsert_ladd(["", "  ", "Q8M5S"])
        assert stored == 2
        assert db.faa_ladd_count() == 2
    finally:
        db._db_path = orig_db_path
        Path(tmp.name).unlink(missing_ok=True)


def test_the_list_is_never_replaced_only_added_to():
    """2026-12-01: 100 listed entries absent from that day's file were dropped by the old DELETE + re-insert."""
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    orig_db_path = db._db_path
    try:
        db._db_path = lambda: Path(tmp.name)
        db.init_db_all()
        db.faa_upsert_ladd(["Q43CH", "Q8M5S"])
        db.faa_upsert_ladd(["Q8M5S", "Q5T5C"])            # a later file without Q43CH
        assert db.faa_is_ladd("Q43CH") and db.faa_is_ladd("Q8M5S") and db.faa_is_ladd("Q5T5C")
        assert db.faa_ladd_count() == 3
        db.faa_upsert_ladd(["Q8M5S"])                       # the same entry again adds nothing
        assert db.faa_ladd_count() == 3
    finally:
        db._db_path = orig_db_path
        Path(tmp.name).unlink(missing_ok=True)
