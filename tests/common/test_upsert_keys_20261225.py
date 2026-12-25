"""Every INSERT OR REPLACE must fit its Postgres key (2026-12-25).

db_backend rewrites INSERT OR REPLACE to ON CONFLICT (<first column>). cifp_fixes has the key (ident, icao_region), so
Postgres refused every CIFP load from September to December 2026, while the SQLite tests passed. A table whose key is
not its first column alone must name its own ON CONFLICT target."""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
_REPLACE = re.compile(r"INSERT\s+OR\s+REPLACE\s+INTO\s+(\w+)\s*\(\s*([^)]*)\)", re.I)


def _single_column_keys() -> dict[str, set[str]]:
    keys: dict[str, set[str]] = {}
    for f in sorted((REPO / "src/common/pg_schema").glob("*.sql")):
        sql = re.sub(r"--[^\n]*", "", f.read_text())
        for t, body in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*?)\n\)", sql, re.S):
            k = keys.setdefault(t, set())
            k |= {c for c in re.findall(r"(?:PRIMARY KEY|UNIQUE)\s*\(\s*(\w+)\s*\)", body)}
            k |= {c for c in re.findall(r"^\s*(\w+)\s+[^,\n]*(?:PRIMARY KEY|UNIQUE)(?!\s*\()", body, re.M)}
    return keys


def test_every_insert_or_replace_names_a_single_column_key_first():
    keys, seen, bad = _single_column_keys(), 0, []
    for f in [*(REPO / "src").rglob("*.py"), *(REPO / "scripts").rglob("*.py")]:
        for table, cols in _REPLACE.findall(f.read_text(errors="replace")):
            seen += 1
            first = cols.split(",")[0].strip()
            if first not in keys.get(table, set()):
                bad.append(f"{f.relative_to(REPO)}: {table} ({first})")
    assert seen >= 4 and not bad, bad


def test_the_cifp_fix_write_reaches_postgres_with_both_key_columns():
    from common import db_backend
    src = (REPO / "src/common/db.py").read_text()
    sql = re.search(r'"""(INSERT INTO cifp_fixes.*?)"""', src, re.S).group(1)
    assert "ON CONFLICT (ident, icao_region) DO UPDATE" in db_backend._rewrite_sqlite_insert_dialect(sql)  # noqa: SLF001


def test_the_same_fix_twice_in_one_load_keeps_the_last():
    import sqlite3

    src = (REPO / "src/common/db.py").read_text()
    sql = re.search(r'"""(INSERT INTO cifp_fixes.*?)"""', src, re.S).group(1)
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE cifp_fixes (ident TEXT, icao_region TEXT, type TEXT, lat REAL, lon REAL, name TEXT, "
              "parent_airport TEXT, cycle TEXT, PRIMARY KEY (ident, icao_region))")
    row = {"ident": "AAAAA", "icao_region": "K6", "type": "waypoint", "lat": 1.0, "lon": 2.0, "name": None,
           "parent_airport": None, "cycle": "270101"}
    c.executemany(sql, [row, {**row, "icao_region": "K7"}, {**row, "lat": 3.0}])
    assert sorted(c.execute("SELECT icao_region, lat FROM cifp_fixes")) == [("K6", 3.0), ("K7", 1.0)]
