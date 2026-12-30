"""2026-12-22: the council pilot finds contributions that the index lists but holds no text for.

Live cause: index_db.scan_vault writes vault_documents only, and only index_note() fills vault_notes_fulltext.
The workspace-contribute route never calls index_note(), so a SELECT on vault_notes_fulltext alone found no council
file and the pilot held zero councils. The pilot now joins vault_documents and reads a file with no indexed text
over a read-only getter (WebDAV GET in production; a dict here). All values are synthetic.
"""
import os
import sqlite3
import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from second_brain.semantic import pilot as P  # noqa: E402
from second_brain.semantic.model import load  # noqa: E402

ROOT = "vaultroot/01-Sources/personal-notes/Series/contributions"
CA, CB = "c00000000aa", "c00000000bb"
FILE_A = f"{ROOT}/council-{CA}/ctdc-agent-example/20260102T100000Z-fresh-audit.md"
FILE_B = f"{ROOT}/council-{CB}/ctdc-agent-other/20260104T100000Z-other-audit.md"
NOT_COUNCIL = f"{ROOT}/general/ctdc-agent-example/20260105T100000Z-not-a-council.md"

DOC = """---
account: ctdc-agent-example
task: council-{cid}
title: "Fresh audit"
content_sha256: """ + "0" * 64 + """
submitted_at: 2026-01-02T10:00:00Z
request_signature: agent-gateway:example
status: draft -- agents never publish
---
## A1 Summary

| # | Claim | Result |
|---|---|---|
| 1 | The example claim | STILL TRUE |
"""


@pytest.fixture
def index(tmp_path):
    conn = sqlite3.connect(tmp_path / "index.db")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE vault_notes_fulltext (path TEXT PRIMARY KEY, title TEXT, content TEXT, tags TEXT)")
    conn.execute("CREATE TABLE vault_documents (path TEXT PRIMARY KEY, mtime TEXT)")
    # Listed by the scan, no indexed text: the live state of every workspace contribution.
    conn.executemany("INSERT INTO vault_documents (path, mtime) VALUES (?, '')",
                     [(FILE_A,), (FILE_B,), (NOT_COUNCIL,)])
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture
def check_status():
    return load().raw["check_status"]


def _getter(calls):
    files = {FILE_A: DOC.format(cid=CA).encode(), FILE_B: DOC.format(cid=CB).encode()}

    def get(path):
        calls.append(path)
        return files.get(path)
    return get


def test_a_contribution_with_no_indexed_text_is_read_from_the_vault(index, check_status):
    calls = []
    res = P.extract(index, None, check_status, getter=_getter(calls), pause_s=0)
    assert sorted(res.councils) == [CA, CB]
    assert res.contributions == 2 and res.findings == 2 and res.checks == 2
    assert res.read == {"index_rows": 2, "from_index": 0, "from_files": 2, "unreadable": 0, "fetch_capped": 0}
    assert NOT_COUNCIL not in calls          # the LIKE pattern keeps it out of the SELECT


def test_the_councils_filter_applies_before_any_read(index, check_status):
    calls = []
    res = P.extract(index, {CA}, check_status, getter=_getter(calls), pause_s=0)
    assert list(res.councils) == [CA] and calls == [FILE_A]


def test_indexed_text_is_used_without_a_read(index, check_status):
    index.execute("INSERT INTO vault_notes_fulltext (path, title, content, tags) VALUES (?, '', ?, '')",
                  (FILE_A, DOC.format(cid=CA)))
    calls = []
    res = P.extract(index, {CA}, check_status, getter=_getter(calls), pause_s=0)
    assert res.contributions == 1 and calls == [] and res.read["from_index"] == 1


def test_no_vault_reader_counts_unreadable_and_does_not_fail(index, check_status, monkeypatch):
    monkeypatch.setattr(P, "_default_getter", lambda: None)
    res = P.extract(index, None, check_status, pause_s=0)
    assert res.contributions == 0 and res.read["unreadable"] == 2


def test_a_failed_read_and_the_cap_are_counted(index, check_status):
    def boom(path):
        raise OSError("synthetic")
    res = P.extract(index, None, check_status, getter=boom, pause_s=0)
    assert res.read["unreadable"] == 2
    res = P.extract(index, None, check_status, getter=_getter([]), max_fetch=1, pause_s=0)
    assert res.read["from_files"] == 1 and res.read["fetch_capped"] == 1


def test_summary_carries_the_read_counts(index, check_status):
    res = P.extract(index, None, check_status, getter=_getter([]), pause_s=0)
    assert P.summary(res)["read"]["from_files"] == 2


def test_written_files_are_world_readable(tmp_path):
    p = tmp_path / "pilot" / "councils.ttl"
    P._atomic_write(str(p), "# synthetic\n")
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o644


def test_the_read_transaction_ends_before_any_file_read(index, check_status):
    # 2026-12-30: file reads inside the open read transaction tripped the 60 s idle-in-transaction limit
    import sqlite3
    order = []

    class Spy(sqlite3.Connection):
        def commit(self):
            order.append("commit")
            return super().commit()

    conn = sqlite3.connect(":memory:", factory=Spy)
    index.backup(conn)
    conn.row_factory = sqlite3.Row

    def get(path):
        order.append("read")
        return None

    P.extract(conn, None, check_status, getter=get, pause_s=0)
    assert order[0] == "commit" and "read" in order
