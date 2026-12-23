"""tests/second_brain/test_ontology_pilot_20261221.py -- the council pilot (2026-12-21): extraction from a synthetic
vault index (sqlite test double, read-only), the triples it writes, the "what changed between run A and run B"
query, the Ask lines, and the daily skill's export and pilot steps (flags, contained failures). Synthetic councils,
accounts and URLs only (example.com, docs/SYNTHETIC_FIXTURES.md)."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from common import council_changes as cc  # noqa: E402
from common import turtle_lite as tl  # noqa: E402
from second_brain.semantic import pilot as P  # noqa: E402
from second_brain.semantic.model import load  # noqa: E402

ROOT = "vaultroot/01-Sources/personal-notes/Series/contributions"
CA, CB = "c00000000aa", "c00000000bb"


def _doc(account: str, stamp: str, title: str, body: str, task: str = f"council-{CA}") -> str:
    iso = f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]}T{stamp[9:11]}:{stamp[11:13]}:{stamp[13:15]}Z"
    return (f"---\naccount: {account}\ntask: {task}\ntitle: \"{title}\"\ncontent_sha256: {'0' * 64}\n"
            f"submitted_at: {iso}\nrequest_signature: agent-gateway:example\nstatus: draft -- agents never publish\n"
            f"---\n{body}")


RUN1 = """# Fresh audit (synthetic)

### A1. Re-checked findings

| # | Finding | Result | Source checked |
|---|---|---|---|
| 1 | Page one lists the service | STILL TRUE (2026-01-02) | https://example.com/one |
| 2 | Page two shows a price | CHANGED (2026-01-02). The price moved. | https://example.com/two |
| 3 | Page three has a form | COULD NOT RE-CHECK. The page did not load. | n/a |
| 4 | Two listings disagree | Site: STILL TRUE. Listing: CHANGED. | https://example.com/four , https://example.org/four |
| 5 | A plain row with no mark | not checked in this pass | https://example.com/five |
"""

RUN2 = """# Final audit (synthetic)

Inputs: the fresh audit 20260102T100000Z.

### A1. Re-checked findings

| # | Finding | Result | Source checked |
|---|---|---|---|
| 1 | Page one lists the service | CHANGED (2026-01-03) | https://example.com/one |
| 2 | Page two shows a price | CHANGED (2026-01-03) | https://example.com/two |
| 3 | Page three has a form | STILL TRUE (2026-01-03) | https://example.com/three |
| 6 | A new row | PARTLY CHANGED | https://example.com/six |

## Notes

| Item | Final status | Agreement |
|---|---|---|
| A summary row | STILL TRUE | All agree |
"""


@pytest.fixture
def index(tmp_path):
    db = tmp_path / "index.db"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE vault_notes_fulltext (path TEXT PRIMARY KEY, title TEXT, content TEXT, tags TEXT)")
    rows = [
        (f"{ROOT}/council-{CA}/ctdc-agent-example/20260102T100000Z-fresh-audit.md",
         _doc("ctdc-agent-example", "20260102T100000Z", "Fresh audit", RUN1)),
        (f"{ROOT}/council-{CA}/ctdc-agent-example/20260103T100000Z-final-audit.md",
         _doc("ctdc-agent-example", "20260103T100000Z", "Final audit", RUN2)),
        (f"{ROOT}/council-{CB}/ctdc-agent-other/20260104T100000Z-no-front-matter.md", RUN1),
        (f"{ROOT}/general/ctdc-agent-example/20260105T100000Z-not-a-council.md", RUN1),
    ]
    conn.executemany("INSERT INTO vault_notes_fulltext (path, title, content, tags) VALUES (?, '', ?, '')", rows)
    # 2026-12-22: the pilot selects vault_documents LEFT JOIN vault_notes_fulltext, as the live index does.
    conn.execute("CREATE TABLE vault_documents (path TEXT PRIMARY KEY, mtime TEXT)")
    conn.executemany("INSERT INTO vault_documents (path, mtime) VALUES (?, '')", [(r[0],) for r in rows])
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture
def check_status():
    return load().raw["check_status"]


def test_marks_follow_the_rules():
    assert P.mark_of("STILL TRUE (2026-01-02)") == "check_still_true"
    assert P.mark_of("CHANGED (fixed)") == "check_changed"
    assert P.mark_of("PARTLY TRUE. Service pages state limits.") == "check_partly_changed"
    assert P.mark_of("COULD NOT RE-CHECK LIVE") == "check_could_not_recheck"
    assert P.mark_of("Site: STILL TRUE. Listing: CHANGED.") == "check_partly_changed"
    assert P.mark_of("NO CHANGE IS NEEDED") == "check_still_true"
    assert P.mark_of("UNCHANGED wording") is None
    assert P.mark_of("not checked") is None


def test_extraction_is_scoped_and_complete(index, check_status):
    before = index.total_changes
    res = P.extract(index, None, check_status)
    assert index.total_changes == before, "the pilot never writes the index"
    assert set(res.councils) == {CA, CB}
    assert res.contributions == 3
    assert res.councils[CA]["findings"] == 5 + 5      # run 1: rows 1-5; run 2: rows 1,2,3,6 and the summary row
    assert res.councils[CA]["checks"] == 4 + 5
    assert res.derivations == 1                        # run 2 names run 1's stamp
    assert res.sources >= 5 and res.shape_violations == 0
    only = P.extract(index, {CB}, check_status)
    assert set(only.councils) == {CB} and only.contributions == 1


def test_triples_use_the_core_and_read_back(index, check_status):
    res = P.extract(index, {CA}, check_status)
    ttl = P.to_turtle(res, "test")
    triples, _ = tl.parse(ttl)
    sb = "https://example.com/ns/second-brain/"
    types = {o for _s, p, o in triples if p == tl.RDF + "type"}
    assert {sb + "Council", sb + "Contribution", sb + "Finding", sb + "Source", sb + "Check"} <= types
    preds = {p for _s, p, _o in triples}
    for local in ("checkedAgainst", "checkOf", "checkStatus", "reportedIn", "statedIn", "partOfCouncil",
                  "findingKey"):
        assert sb + local in preds, local
    assert "http://www.w3.org/ns/prov#wasDerivedFrom" in preds
    assert "agent-gateway:example" not in ttl, "the request signature is never exported"


def test_change_between_runs(index, check_status):
    res = P.extract(index, {CA}, check_status)
    pilot = cc.Pilot(tl.parse(P.to_turtle(res))[0])
    runs = pilot.runs(CA)
    assert [r.created for r in runs] == ["2026-01-02T10:00:00Z", "2026-01-03T10:00:00Z"]
    rep = pilot.compare(CA)
    assert rep["matched"] == 3
    assert ("A1#1", "STILL TRUE", "CHANGED") in rep["changes"]
    assert ("A1#3", "COULD NOT RE-CHECK", "STILL TRUE") in rep["changes"]
    assert ("A1#2", "CHANGED", "CHANGED") not in rep["changes"]
    assert rep["only_a"] == ["A1#4"] and "A1#6" in rep["only_b"]
    explicit = pilot.compare(CA, a=runs[1], b=runs[0])
    assert ("A1#1", "CHANGED", "STILL TRUE") in explicit["changes"]


def test_ask_lines(index, check_status):
    res = P.extract(index, {CA}, check_status)
    pilot = cc.Pilot(tl.parse(P.to_turtle(res))[0])
    lines = cc.ask_lines(f"what changed in council {CA}?", pilot)
    assert lines[0].startswith(f"Council {CA}: 2 run(s)")
    assert any("A1#1: STILL TRUE -> CHANGED" in l for l in lines)
    assert lines[-1].startswith("A CHANGED mark records a change")
    assert cc.ask_lines("what is the weather?", pilot) == []
    assert cc.ask_lines(f"tell me about council {CA}", pilot) == []          # no change question
    assert cc.ask_lines("what changed in council c0000000099?", pilot)[0].endswith("not in the council pilot data.")
    assert "not available" in cc.ask_lines(f"what changed in council {CA}", None)[0]


def test_run_pilot_writes_atomically(index, check_status, tmp_path, monkeypatch):
    import second_brain.semantic.compile as C
    from contextlib import contextmanager

    @contextmanager
    def fake(db_path=None):
        yield index
    monkeypatch.setattr(C, "_connect", fake)
    s = P.run_pilot({CA}, out_dir=str(tmp_path / "pilot"))
    assert s["checks"] == 9 and s["triples"] > 0
    assert sorted(p.name for p in (tmp_path / "pilot").iterdir()) == ["councils-summary.json", "councils.ttl"]
    p = cc.load_pilot(s["paths"]["turtle"])
    assert p.councils() == [CA]


def test_daily_skill_runs_export_and_pilot_behind_flags(monkeypatch):
    from poller.skills import semantic_compile_daily as d
    import second_brain.semantic.compile as C
    calls = []
    import second_brain.semantic.export as E
    monkeypatch.setattr(C, "evaluate_metrics", lambda *a, **k: [])      # never the live index
    monkeypatch.setattr(E, "write_all", lambda **kw: calls.append("export") or {"scheme_stats": {"concepts": 1}})
    monkeypatch.setattr(P, "run_pilot", lambda councils=None: calls.append(("pilot", councils)) or {"triples": 3})
    monkeypatch.setenv("SEMANTIC_PILOT_COUNCILS", f"{CA}, {CB}")
    out = d.after_compile()
    assert calls == ["export", ("pilot", {CA, CB})] and out["after_compile_errors"] == 0
    calls.clear()
    monkeypatch.setenv("SEMANTIC_EXPORT_DAILY", "0")
    monkeypatch.setenv("SEMANTIC_PILOT", "0")
    assert d.after_compile() == {"after_compile_errors": 0} and calls == []


def test_daily_skill_contains_a_failing_step(monkeypatch):
    from poller.skills import semantic_compile_daily as d
    import second_brain.semantic.compile as C
    import second_brain.semantic.export as E
    monkeypatch.setattr(C, "evaluate_metrics", lambda *a, **k: [])

    def boom(**kw):
        raise OSError("synthetic")
    monkeypatch.setattr(E, "write_all", boom)
    monkeypatch.setattr(P, "run_pilot", lambda councils=None: {"triples": 1})
    out = d.after_compile()
    assert out["after_compile_errors"] == 1 and out["export"] == {"error": "OSError"} and "pilot" in out
