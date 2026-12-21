"""tests/second_brain/test_shapes_backtest_20261221b.py -- 2026-12-21b: the shapes backtest over synthetic vault
fixtures (clean, old-format and real defects), the deterministic verdict classifier, progressive blocking (parsing
and the contribute route: log or refuse per rule), the shadow log and the READY rule after N days, and the rule
that no report holds note text or a value. Synthetic values only (docs/SYNTHETIC_FIXTURES.md)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from second_brain.semantic import metadata as md  # noqa: E402
from second_brain.semantic import shapes_backtest as sbt  # noqa: E402

ROOT = "corporatetraveldc/01-Sources/personal-notes/Series/contributions"
SECRET = "SENTINEL-do-not-leak"          # appears in titles, bodies and bad values; must never reach a report


def _contrib(body: str, title: str = "A synthetic title", **over) -> str:
    fm = {"account": "ctdc-agent-example", "task": "general", "title": json.dumps(title),
          "content_sha256": hashlib.sha256(body.encode()).hexdigest(), "submitted_at": "2026-11-01T00:00:00Z",
          "request_signature": "agent-gateway:example", "status": "draft -- agents never publish"}
    for k, v in over.items():
        if v is None:
            fm.pop(k, None)
        else:
            fm[k] = v
    return "---\n" + "".join(f"{k}: {v}\n" for k, v in fm.items()) + "---\n" + body.rstrip("\n") + "\n"


def _path(task: str, account: str, stamp: str, slug: str = "x") -> str:
    return f"{ROOT}/{task}/{account}/{stamp}-{slug}.md"


BODY = f"# Synthetic\n\nBody {SECRET}.\n\n\n"

# (path, mtime, content or None = not in the index, expected (rule, legacy reason or None) set)
FIXTURES = [
    # clean
    (_path("general", "ctdc-agent-example", "20261101T000000Z", "clean"), None, _contrib(BODY), set()),
    (_path("council-c00000000aa", "ctdc-agent-other", "20261102T000000Z", "clean-two"), None,
     _contrib("short\n", task="council-c00000000aa", account="ctdc-agent-other"), set()),
    # old formats (LEGACY)
    (_path("general", "ctdc-agent-example", "20260901T000000Z", "no-front-matter"), None, f"plain {SECRET}\n",
     {(r, "no_front_matter") for r in md.CONTRIBUTION_RULES if r.endswith(".min")}),
    (_path("general", "ctdc-agent-example", "20260930T000000Z", "early"), None,
     _contrib(BODY, status=None), {("contribution.status.min", "predates_schema")}),
    (_path("general", "ctdc-agent-example", "20261103T000000Z", "untitled"), None,
     _contrib(BODY, title=""), {("contribution.title.min", "empty_title_allowed_by_route")}),
    ("corporatetraveldc/01-Sources/manual/older-note.md", "Tue, 01 Sep 2026 10:00:00 GMT",
     f"---\ntitle: {SECRET}\ncreated: 2026-09-01 10:00\n---\nnote {SECRET}\n",
     {("note.created.date", "older_date_format")}),
    # real defects
    (_path("general", "ctdc-agent-example", "20261104T000000Z", "published"), None,
     _contrib(BODY, status=f"published {SECRET}"), {("contribution.status.draft", None)}),
    (_path("general", "ctdc-agent-example", "20261105T000000Z", "tampered"), None,
     _contrib(BODY).replace("Body", "Changed body"), {("contribution.content_sha256.hash", None)}),
    (_path("general", "ctdc-agent-example", "20261106T000000Z", "late-missing"), None,
     _contrib(BODY, status=None), {("contribution.status.min", None)}),
    ("corporatetraveldc/04-Syntheses/bad-date.md", None, f"---\ncreated: {SECRET}\n---\nx\n",
     {("note.created.date", None)}),
    # a plain note with no front matter passes; a file not in the index is read from the vault
    ("corporatetraveldc/00-Inbox/plain.md", "2026-12-01T00:00:00+00:00", "no front matter here\n", set()),
    (_path("general", "ctdc-agent-other", "20261107T000000Z", "only-on-disk"), None, None, set()),
]
ON_DISK = {FIXTURES[-1][0]: _contrib("from the file\n", account="ctdc-agent-other").encode()}


@pytest.mark.parametrize("path,mtime,content,want", [f for f in FIXTURES if f[2] is not None])
def test_check_item_classifies_each_fixture(path, mtime, content, want):
    item = sbt.check_item(path, content, mtime)
    assert {(rid, reason) for rid, _vc, reason in item["failures"]} == want


def test_hash_accepts_the_trimmed_trailing_newlines_of_the_route():
    body = "text\n\n\n\n"
    item = sbt.check_item(_path("general", "ctdc-agent-example", "20261101T000000Z"), _contrib(body))
    assert item["failures"] == []


def test_value_classes_name_the_shape_not_the_value():
    rule = md.RULES["note.created.date"]
    assert sbt.value_class(rule, {"created": ["2026-01-01 10:00"]}) == "datetime_space"
    assert sbt.value_class(rule, {"created": ["01/02/2026"]}) == "slash_date"
    assert sbt.value_class(rule, {"created": [SECRET]}) == "other"
    assert sbt.value_class(md.RULES["contribution.submitted_at.datetime"], {"submitted_at": ["2026-01-01T00:00:00"]}) \
        == "datetime_no_zone"
    assert sbt.value_class(md.RULES["contribution.content_sha256.pattern"], {"content_sha256": ["abc"]}) \
        == "hex_wrong_length"
    assert sbt.value_class(md.RULES["contribution.title.min"], {}) == "missing"
    assert sbt.value_class(md.RULES["contribution.title.min"], {"title": [""]}) == "empty"


def test_verdict_classifier_is_simple_and_deterministic():
    assert sbt.verdict(0, 0) == "CLEAN"
    assert sbt.verdict(5, 0) == "NOISY"
    assert sbt.verdict(5, 1) == "REAL"
    r = md.RULES["contribution.status.min"]
    assert sbt.legacy_reason(r, "missing", False, "2026-12-01") == "no_front_matter"
    assert sbt.legacy_reason(r, "missing", True, "2026-10-04") == "predates_schema"
    assert sbt.legacy_reason(r, "missing", True, "2026-10-05") is None
    assert sbt.legacy_reason(md.RULES["contribution.title.min"], "empty", True, "2026-12-01") \
        == "empty_title_allowed_by_route"
    assert sbt.legacy_reason(md.RULES["contribution.status.min"], "empty", True, "2026-12-01") is None
    assert sbt.legacy_reason(md.RULES["note.created.date"], "epoch", True, None) == "older_date_format"
    assert sbt.legacy_reason(md.RULES["note.created.date"], "other", True, None) is None
    assert sbt.legacy_reason(md.RULES["contribution.status.draft"], "not_draft", True, None) is None


@pytest.fixture
def index_db(tmp_path, monkeypatch):
    monkeypatch.setenv("CTDC_ALLOW_SQLITE_FOR_TESTS", "1")
    p = tmp_path / "index.db"
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE vault_documents (path TEXT PRIMARY KEY, mtime TEXT)")
    conn.execute("CREATE TABLE vault_notes_fulltext (path TEXT PRIMARY KEY, title TEXT, content TEXT, tags TEXT)")
    for path, mtime, content, _want in FIXTURES:
        conn.execute("INSERT INTO vault_documents VALUES (?, ?)", (path, mtime))
        if content is not None:
            conn.execute("INSERT INTO vault_notes_fulltext VALUES (?, '', ?, '')", (path, content))
    conn.execute("INSERT INTO vault_documents VALUES (?, NULL)", ("corporatetraveldc/00-Inbox/image.png",))
    conn.commit()
    conn.close()
    return str(p)


def _run(index_db, tmp_path, **kw):
    reads = []

    def getter(path):
        reads.append(path)
        return ON_DISK.get(path)
    rep = sbt.run_backtest(out_dir=str(tmp_path / "out"), db_path=index_db, getter=getter, **kw)
    return rep, reads


def test_backtest_totals_shapes_rules_and_verdicts(index_db, tmp_path):
    rep, reads = _run(index_db, tmp_path)
    assert reads == [FIXTURES[-1][0]]                       # only the file with no indexed text; never the .png
    assert rep["sources"] == {"from_files": 1, "from_index": 11, "index_rows": 12}
    t = rep["totals"]
    assert (t["items"], t["contributions"], t["notes"]) == (12, 9, 3)
    assert rep["shapes"]["ContributionShape"] == {"checked": 9, "passed": 3, "failed": 6,
                                                   "violations": 11}
    assert rep["shapes"]["NoteShape"] == {"checked": 3, "passed": 1, "failed": 2, "violations": 2}
    r = rep["rules"]
    assert r["contribution.status.min"]["failed"] == 3            # no front matter, early, late
    assert r["contribution.status.min"]["reasons"] == {"defect": 1, "no_front_matter": 1, "predates_schema": 1}
    assert r["contribution.status.min"]["verdict"] == "REAL"
    assert r["contribution.title.min"]["verdict"] == "NOISY"       # no front matter + empty title only
    assert r["contribution.account.min"]["verdict"] == "NOISY"     # no front matter only
    assert r["contribution.status.draft"]["verdict"] == "REAL"
    assert r["contribution.content_sha256.hash"]["verdict"] == "REAL"
    assert r["note.created.date"]["verdict"] == "REAL"            # one older format, one defect
    assert r["note.created.date"]["value_classes"] == {"datetime_space": 1, "other": 1}
    for rid in ("contribution.account.pattern", "contribution.task.pattern", "contribution.title.length",
                "contribution.submitted_at.datetime", "contribution.title.max", "note.title.max"):
        assert r[rid]["verdict"] == "CLEAN", rid
    assert set(rep["verdicts"]["CLEAN"]) | set(rep["verdicts"]["NOISY"]) | set(rep["verdicts"]["REAL"]) == set(md.RULES)
    sug = rep["suggested_blocking_rules"]
    assert sug == sorted(x for x in rep["verdicts"]["CLEAN"] if x.startswith("contribution."))
    assert "contribution.title.min" not in sug and "note.title.max" not in sug
    assert rep["suggested_blocking"] == ",".join(sug)
    assert md.parse_blocking(rep["suggested_blocking"]) == frozenset(sug)


def test_backtest_groups_and_signatures(index_db, tmp_path):
    rep, _ = _run(index_db, tmp_path)
    assert set(rep["by_account"]) == {"ctdc-agent-example", "ctdc-agent-other", "(note)"}
    assert rep["by_account"]["ctdc-agent-other"]["failed"] == 0
    assert rep["by_task"]["general"]["failed"] == 6
    assert rep["by_month"]["2026-09"]["failed"] == 3               # no front matter, early, the older note
    assert set(rep["by_folder"]) == {"(contribution)", "01-Sources", "04-Syntheses", "00-Inbox"}
    sigs = rep["top_signatures"]
    assert len(sigs) <= sbt.TOP_SIGNATURES and sigs == sorted(sigs, key=lambda s: (-s["count"], s["rule"], s["field"], s["value_class"]))
    top = {(s["rule"], s["value_class"]): s for s in sigs}
    assert top[("contribution.status.min", "missing")]["count"] == 3
    assert top[("contribution.status.min", "missing")]["class"] == "mixed"
    assert set(sigs[0]) == {"rule", "field", "value_class", "count", "class"}


def test_since_and_no_fetch(index_db, tmp_path):
    rep, reads = _run(index_db, tmp_path, since="2026-11-04", fetch=False)
    assert reads == []
    assert rep["sources"]["not_fetched"] == 1
    assert rep["totals"]["contributions"] == 3                     # 11-04, 11-05, 11-06
    assert rep["sources"]["skipped_since"] == 5 + 2                # five older contributions, the 09-01 and the undated note
    rep2, reads2 = _run(index_db, tmp_path, max_fetch=0)
    assert reads2 == [] and rep2["sources"]["fetch_capped"] == 1


def test_reports_hold_no_note_text_values_or_paths(index_db, tmp_path):
    rep, _ = _run(index_db, tmp_path)
    blob = Path(rep["paths"]["json"]).read_text() + Path(rep["paths"]["markdown"]).read_text()
    assert SECRET not in blob
    for path, _m, content, _w in FIXTURES:
        assert path not in blob and path.rsplit("/", 1)[1] not in blob
    for word in ("published", "Changed body", "2026-09-01 10:00", "agent-gateway:example", "synthetic title"):
        assert word not in blob, word
    md_text = Path(rep["paths"]["markdown"]).read_text()
    assert "| Rule | Checked | Failed | Legacy | Defects | Verdict | Reasons |" in md_text
    assert f"CONTRIBUTION_SHAPES_BLOCKING={rep['suggested_blocking']}" in md_text


# ── progressive blocking ──────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value,want", [
    # 2026-12-21 (operator): unset or empty means all; "0" or "none" is the emergency roll-back
    (None, set(md.CONTRIBUTION_RULES)), ("", set(md.CONTRIBUTION_RULES)), ("0", set()), (" 0 ", set()), ("none", set()),
    ("1", set(md.CONTRIBUTION_RULES)), ("all", set(md.CONTRIBUTION_RULES)), ("ALL", set(md.CONTRIBUTION_RULES)),
    ("contribution.status.draft", {"contribution.status.draft"}),
    (" contribution.status.draft , contribution.title.length ,", {"contribution.status.draft", "contribution.title.length"}),
    ("contribution.status.draft,no.such.rule,note.title.max", {"contribution.status.draft"}),
    ("2", set()),
])
def test_parse_blocking(value, want):
    assert md.parse_blocking(value) == frozenset(want)


def test_blocking_value_round_trips():
    assert md.blocking_value([]) == "0"
    assert md.blocking_value(md.CONTRIBUTION_RULES) == "all"
    assert md.blocking_value(["note.title.max", "contribution.title.length"]) == "contribution.title.length"
    assert md.parse_blocking(md.blocking_value(["contribution.task.pattern", "contribution.account.pattern"])) == \
        frozenset({"contribution.task.pattern", "contribution.account.pattern"})


def test_every_violation_carries_a_known_rule_id():
    fm = {"title": ["a", "b"], "content_sha256": ["zz"], "submitted_at": ["x"], "status": ["final"],
          "account": ["A B"], "task": ["../x"]}
    got = md.validate_front_matter(fm, body="b")
    assert got and all(v.rule in md.RULES for v in got)
    assert {v.rule for v in md.validate_front_matter({"created": ["x"], "title": ["a", "b"]}, "note")} == \
        {"note.created.date", "note.title.max"}
    assert len(md.RULES) == 22 and len(md.CONTRIBUTION_RULES) == 19


def _shadow_lines(tmp_path) -> list[dict]:
    d = tmp_path / "shapes-shadow"
    return [json.loads(line) for f in sorted(d.glob("*.jsonl")) for line in f.read_text().splitlines()]


def _route_call(title: str, content: str = "synthetic body\n", drop_title: bool = False):
    import web.main as web_main
    from common import governance as gov

    body = web_main.ContributionIn(task="general", title=title, content=content)
    real_render = gov.render_contribution

    def _render(*a, **k):   # drop_title: a rendered file with no title line, so contribution.title.min fails
        doc = real_render(*a, **k)
        return "".join(ln for ln in doc.splitlines(True) if not ln.startswith("title")) if drop_title else doc
    raw = json.dumps({"task": "general", "title": title, "content": content}).encode()

    async def _body():
        return raw
    req = SimpleNamespace(body=_body, headers={"X-Board-Signature": "agent-gateway:example"})

    async def _auth(*_a, **_k):
        return "ctdc-agent-example"
    with patch.object(web_main, "_board_auth", _auth), patch.object(gov, "check_contribution", lambda *a, **k: None), \
            patch.object(web_main, "_scrub_gate", lambda *a, **k: None), patch.object(gov, "render_contribution", _render), \
            patch("second_brain.webdav_client.put_create_only") as put:
        try:
            resp = asyncio.run(web_main.workspace_contribute_route(body, req))
            return resp.status_code, put.called, None
        except web_main.HTTPException as e:
            return e.status_code, put.called, e.detail


# 2026-12-21 (operator): a missing title becomes a placeholder, so drop_title simulates a file with no title line.
# The default (unset) now blocks every rule; "0" or "none" is the roll-back.
@pytest.mark.parametrize("env,drop,status,written,refused", [
    (None, True, 422, False, ["contribution.title.min"]),                 # the default: every rule blocks
    ("0", True, 201, True, []),
    ("none", True, 201, True, []),
    ("contribution.status.draft", True, 201, True, []),                   # another rule blocks; this one logs
    ("contribution.title.min", True, 422, False, ["contribution.title.min"]),
    ("1", True, 422, False, ["contribution.title.min"]),                  # "1" still means all
    ("all", False, 201, True, []),                                        # no violation: never refused
    (None, False, 201, True, []),                                         # the placeholder title passes
])
def test_route_logs_or_refuses_per_rule(monkeypatch, tmp_path, env, drop, status, written, refused):
    if env is None:
        monkeypatch.delenv("CONTRIBUTION_SHAPES_BLOCKING", raising=False)
    else:
        monkeypatch.setenv("CONTRIBUTION_SHAPES_BLOCKING", env)
    got_status, put_called, detail = _route_call("", drop_title=drop)
    assert (got_status, put_called) == (status, written)
    if refused:
        assert "contribution.title.min" in detail
    lines = _shadow_lines(tmp_path)
    assert len(lines) == 1
    assert lines[0]["refused"] == refused
    assert lines[0]["rules"] == (["contribution.title.min"] if drop else [])
    assert set(lines[0]) == {"t", "rules", "refused"}


def test_shadow_line_never_holds_values(tmp_path):
    md.check_contribution_doc(f"---\naccount: {SECRET}\ntitle: {SECRET}\n---\n{SECRET}\n", content=SECRET)
    text = "".join(f.read_text() for f in (tmp_path / "shapes-shadow").glob("*.jsonl"))
    assert text and SECRET not in text


def test_shadow_write_failure_never_raises(monkeypatch, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setenv("SHAPES_SHADOW_DIR", str(blocker / "sub"))
    assert md.check_contribution_doc("---\naccount: ctdc-agent-example\n---\nx\n")


# ── shadow report and the READY rule ──────────────────────────────────────────────────────────────

def _write_shadow(tmp_path, per_day: dict[str, list[list[str]]]):
    d = tmp_path / "shapes-shadow"
    d.mkdir(exist_ok=True)
    for day, records in per_day.items():
        with open(d / f"{day}.jsonl", "w") as f:
            for rules in records:
                f.write(json.dumps({"t": day + "T12:00:00Z", "rules": rules, "refused": []}) + "\n")


def _backtest(tmp_path, verdicts: dict[str, str]):
    out = tmp_path / "shapes-backtest"
    out.mkdir(exist_ok=True)
    rules = {rid: {"verdict": verdicts.get(rid, "CLEAN")} for rid in md.RULES}
    (out / sbt.REPORT_JSON).write_text(json.dumps({"rules": rules}))


def test_ready_after_n_clean_evidence_days(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTRIBUTION_SHAPES_BLOCKING", "0")              # shadow mode: the default is all since 2026-12-21
    _backtest(tmp_path, {"contribution.title.min": "NOISY", "contribution.status.draft": "REAL"})
    _write_shadow(tmp_path, {
        "2026-12-15": [["contribution.title.min"]],
        "2026-12-16": [[], []],
        # 12-17: no contribution, not evidence: neither counts nor breaks the run
        "2026-12-18": [[]],
        "2026-12-19": [["contribution.content_sha256.hash"], []],
        "2026-12-20": [[]],
        "2026-12-21": [[]],
    })
    rd = sbt.shadow_report(n_days=3, today=date(2026, 12, 21))
    r = rd["rules"]
    assert rd["evidence_days"] == 6
    assert r["contribution.title.min"]["streak_days"] == 5 and r["contribution.title.min"]["ready"]      # NOISY = explained
    assert r["contribution.content_sha256.hash"]["streak_days"] == 2 and not r["contribution.content_sha256.hash"]["ready"]
    assert r["contribution.status.draft"]["streak_days"] == 6 and not r["contribution.status.draft"]["ready"]  # REAL
    assert r["contribution.account.pattern"]["ready"]
    assert "contribution.content_sha256.hash" not in rd["ready"] and "contribution.status.draft" not in rd["ready"]
    assert rd["env_value"] == md.blocking_value(rd["ready"])
    assert md.parse_blocking(rd["env_value"]) == frozenset(rd["ready"])
    assert rd["daily"]["2026-12-19"] == {"checked": 2, "with_violations": 1,
                                         "rules": {"contribution.content_sha256.hash": 1}, "refused": {}}
    rd5 = sbt.shadow_report(n_days=6, today=date(2026, 12, 21))
    assert not rd5["rules"]["contribution.title.min"]["ready"] and rd5["rules"]["contribution.account.pattern"]["ready"]


def test_not_ready_without_evidence_or_backtest(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTRIBUTION_SHAPES_BLOCKING", "0")              # the default is all since 2026-12-21
    rd = sbt.shadow_report(n_days=3, today=date(2026, 12, 21))
    assert rd["evidence_days"] == 0 and rd["ready"] == [] and rd["env_value"] == "0"
    _write_shadow(tmp_path, {"2026-12-19": [[]], "2026-12-20": [[]], "2026-12-21": [[]]})
    rd = sbt.shadow_report(n_days=3, today=date(2026, 12, 21))         # no backtest report: UNKNOWN, never READY
    assert rd["ready"] == [] and rd["rules"]["contribution.title.min"]["backtest"] == "UNKNOWN"


def test_env_value_keeps_the_rules_that_block_now(tmp_path, monkeypatch):
    _backtest(tmp_path, {})
    monkeypatch.setenv("CONTRIBUTION_SHAPES_BLOCKING", "contribution.status.draft")
    _write_shadow(tmp_path, {"2026-12-21": [["contribution.status.draft"]]})
    rd = sbt.shadow_report(n_days=3, today=date(2026, 12, 21))
    assert rd["ready"] == [] and rd["env_value"] == "contribution.status.draft"
    assert rd["rules"]["contribution.status.draft"]["blocking_now"]


def test_window_ignores_old_days_and_bad_lines(tmp_path):
    _backtest(tmp_path, {})
    _write_shadow(tmp_path, {"2026-10-01": [["contribution.title.min"]], "2026-12-21": [[]]})
    with open(tmp_path / "shapes-shadow" / "2026-12-21.jsonl", "a") as f:
        f.write("not json\n")
    rd = sbt.shadow_report(n_days=1, window_days=30, today=date(2026, 12, 21))
    assert list(rd["daily"]) == ["2026-12-21"] and rd["daily"]["2026-12-21"]["checked"] == 1
    assert "contribution.title.min" in rd["ready"]


def test_cli_wires_both_reports():
    src = (REPO / "src/second_brain/semantic/__main__.py").read_text(encoding="utf-8")
    for flag in ("--shapes-backtest", "--shapes-shadow-report", "--since", "--no-fetch", "--max-fetch", "--days"):
        assert f'"{flag}"' in src, flag
    assert "return cmd_shapes_backtest(args)" in src and "return cmd_shapes_shadow_report(args)" in src
