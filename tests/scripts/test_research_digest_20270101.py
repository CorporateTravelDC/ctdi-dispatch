"""scripts/research-digest.py: research lanes become items and the CTDI bot feed (spec v0.3, Part 1 and 3).

Every value here is synthetic (docs/SYNTHETIC_FIXTURES.md): example.com/.org/.net hosts, the tail N000TS and the
hex 000001. The lane letter q and the series "Quiet Series" are names no code holds.
"""
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("research_digest", ROOT / "scripts" / "research-digest.py")
rd = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rd)

FILING = """---
account: ctdc-agent-example
task: {task}
submitted_at: {filed}
---
---
lane: {letter}
tier: {tier}
date: {day}
sources_read:
  - https://example.com/a (Example, {day}; primary)
  - https://example.org/b (Example Org, {day}; search snippet only)
  - https://example.net/c (Example Net, {day})
---

# Brief

## Findings

### 1. Two sources agree about the Quiet Series → weekly

- The rule changed ([one](https://example.com/a)) and a second outlet says so ([two](https://example.net/c)).

### 2. One snippet only

- Only a snippet ([snip](https://example.org/b)).

### 3. An aircraft detail

- The aircraft N000TS with hex 000001 was seen ([one](https://example.com/a)).

## Watching

- Nothing new in window.

## Calls

- This section is never an item.
"""


def _brief(root, account, task, name, **kw):
    d = root / account / task
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(FILING.format(task=task, **kw), encoding="utf-8")


@pytest.fixture()
def world(tmp_path):
    src = tmp_path / "from-vault"
    _brief(src, "ctdc-agent-example", "watch-briefs-q-quiet-lane-daily", "20270101T110000Z-q-daily.md",
           letter="Q", tier="daily", day="2027-01-01", filed="2027-01-01T11:00:00Z")
    _brief(src, "ctdc-agent-example", "watch-briefs-q-quiet-lane-daily", "20270102T110000Z-q-daily.md",
           letter="Q", tier="daily", day="2027-01-02", filed="2027-01-02T11:00:00Z")
    _brief(src, "ctdc-agent-example", "personal-exposure-daily", "20270101T110000Z-pe.md",
           letter="P", tier="daily", day="2027-01-01", filed="2027-01-01T11:00:00Z")
    _brief(src, "ctdc-agent-example", "rss-feed-candidates", "20270101T110000Z-rss.md",
           letter="R", tier="daily", day="2027-01-01", filed="2027-01-01T11:00:00Z")
    legacy = src / "ctdc-agent-example" / "quiet-digest"
    legacy.mkdir()
    (legacy / "20261001T110000Z-quiet-digest-weekly.md").write_text(
        "---\ntitle: Old weekly\nsubmitted_at: 2026-10-01T11:00:00Z\n---\nA summary with no link.\n", encoding="utf-8")
    blog = tmp_path / "blog"
    (blog / "_data").mkdir(parents=True)
    (blog / "_md").mkdir()
    (blog / "_data" / "sections.json").write_text(json.dumps({"sections": [
        {"name": "Mapped Series", "series": ["Mapped Series"]}]}), encoding="utf-8")
    (blog / "_md" / "post.md").write_text('---\ntitle: "x"\nseries:\n  - "Quiet Series"\n---\nbody\n',
                                          encoding="utf-8")
    out = tmp_path / "out"
    items, lanes = rd.build(str(src), str(blog), str(out))
    return items, lanes, out


def test_a_new_lane_and_a_new_series_join_with_no_code_change(world):
    items, lanes, out = world
    assert sorted(s["lane"] for s in lanes.values()) == ["Q", "legacy"]
    first = {i["title"]: i for i in items if i["date"] == "2027-01-01"}
    assert first["Two sources agree about the Quiet Series"]["series"] == ["Quiet Series"]
    feed = json.loads((out / "feed" / "daily" / "latest.json").read_text())
    assert feed["schema"] == 1 and feed["period"] == "2027-01-02"
    assert "Quiet Series: " in (out / "INVENTORY.md").read_text()
    assert "(not in the section map)" in (out / "INVENTORY.md").read_text()


def test_verdicts(world):
    items, _, _ = world
    day1 = {i["title"]: i["verdict"] for i in items if i["date"] == "2027-01-01"}
    assert day1["Two sources agree about the Quiet Series"] == "corroborated"
    assert day1["One snippet only"] == "single source"
    assert day1["An aircraft detail"] == "withheld"
    assert day1["Watching: lane Q daily, 2027-01-01"] == "watching"
    assert not any(t.startswith("This section") for t in day1)
    day2 = {i["title"]: i for i in items if i["date"] == "2027-01-02"}
    assert day2["Two sources agree about the Quiet Series"]["verdict"] == "duplicate"


def test_private_lanes_and_other_folders_never_enter(world):
    items, _, out = world
    assert {i["lane"] for i in items} == {"Q", "legacy"}
    old = [i for i in items if i["lane"] == "legacy"]
    assert len(old) == 1 and old[0]["verdict"] == "legacy" and old[0]["cadence"] == "weekly"
    blob = "".join(p.read_text() for p in out.rglob("*") if p.is_file())
    assert "pe.md" not in blob and "rss.md" not in blob


def test_withheld_text_never_reaches_any_output(world):
    _, _, out = world
    blob = "".join(p.read_text() for p in out.rglob("*") if p.is_file())
    assert "N000TS" not in blob and "000001" not in blob
    assert "tail-shaped identifier" in blob


def test_a_run_refuses_an_existing_folder(world, capsys):
    _, _, out = world
    with pytest.raises(SystemExit):
        rd.main(["--out", str(out)])


def test_no_fixed_list_of_lanes_or_series_in_the_source():
    text = (ROOT / "scripts" / "research-digest.py").read_text()
    for name in ("executive-privacy", "ground-air", "luxury-travel", "family-office", "sidelines",
                 "app-faults", "h-energy", "Build vs. Rent", "The Analyst"):
        assert name not in text
    assert not re.search(r"\bLANES\s*=\s*[\[{(]", text)


def test_file_vault_files_everything_but_withheld_and_a_rerun_adds_nothing(world, tmp_path):
    items, _, out = world
    dry = tmp_path / "vault"
    vault = rd._DryVault(dry)
    w, p, b = rd.file_vault(str(out), vault)
    expected = sum(1 for i in items if i["verdict"] != "withheld")
    assert (w, p, b) == (expected, 0, 0)
    notes = [x for x in dry.rglob("*.md") if not x.name.startswith(("INDEX-", "CURRENT"))]
    assert len(notes) == expected
    assert all(str(x.relative_to(dry)).startswith(rd.VAULT_DIR + "/") for x in notes)
    blob = "".join(x.read_text() for x in dry.rglob("*.md"))
    assert "N000TS" not in blob and "000001" not in blob
    assert (dry / rd.VAULT_DIR / "CURRENT.md").is_file()
    assert list((dry / rd.VAULT_DIR / "daily" / "2027-01-01").glob("INDEX-*.md"))
    assert rd.file_vault(str(out), vault) == (0, expected, 0)


def test_a_second_filing_for_the_same_lane_and_date_is_superseded(tmp_path):
    # Operator 2027-01-01: parallel runs of one scheduled task filed the same lane and day twice.
    src = tmp_path / "from-vault"
    for name, filed in (("20270101T110000Z-q-daily.md", "2027-01-01T11:00:00Z"),
                        ("20270101T113000Z-q-daily.md", "2027-01-01T11:30:00Z")):
        _brief(src, "ctdc-agent-example", "watch-briefs-q-quiet-lane-daily", name,
               letter="Q", tier="daily", day="2027-01-01", filed=filed)
    blog = tmp_path / "blog"
    (blog / "_data").mkdir(parents=True)
    (blog / "_md").mkdir()
    (blog / "_data" / "sections.json").write_text(json.dumps({"sections": []}), encoding="utf-8")
    out = tmp_path / "out"
    items, lanes = rd.build(str(src), str(blog), str(out))
    kept = [i for i in items if i["brief"] == "20270101T110000Z-q-daily.md"]
    later = [i for i in items if i["brief"] == "20270101T113000Z-q-daily.md"]
    assert kept and later
    assert all(i["verdict"] == "superseded" and i["superseded_by"] == kept[0]["brief"] for i in later)
    assert not any(i["verdict"] in ("superseded", "duplicate") for i in kept)
    assert [s["superseded_briefs"] for s in lanes.values()] == [1]
    feed = json.loads((out / "feed" / "daily" / "2027-01-01.json").read_text())
    assert {i["id"] for i in feed["items"]} == {i["id"] for i in kept}
    inv = (out / "INVENTORY.md").read_text()
    assert "`20270101T113000Z-q-daily.md` (kept: `20270101T110000Z-q-daily.md`)" in inv
    blob = "".join(p.read_text() for p in out.rglob("*") if p.is_file())
    assert "N000TS" not in blob and "000001" not in blob
    dry = tmp_path / "vault"
    w, p, b = rd.file_vault(str(out), rd._DryVault(dry))
    assert w == sum(1 for i in kept if i["verdict"] != "withheld") and (p, b) == (0, 0)
    filed = {x.stem for x in dry.rglob("*.md") if not x.name.startswith(("INDEX-", "CURRENT"))}
    assert not filed & {i["id"] for i in later}


def test_the_vault_index_opens_a_connection_per_note_and_counts(monkeypatch):
    # 2027-01-02 rresdig2: _Vault stored get_conn() (a context manager) as a connection, so every index call raised
    # AttributeError and the run still said ok. Each call now uses `with get_conn() as conn`, and the run counts.
    import contextlib
    import sys
    import types

    calls, opened = [], []

    @contextlib.contextmanager
    def get_conn():
        conn = object()
        opened.append(conn)
        yield conn

    def index_note(conn, path, **kw):
        if "bad" in path:
            raise ValueError("stand-in failure")
        calls.append((conn, path, kw["tags"]))

    sb = types.ModuleType("second_brain")
    wd = types.ModuleType("second_brain.webdav_client")
    wd.BUSINESS_ROOT = "root"
    idx = types.ModuleType("second_brain.index_db")
    idx.get_conn, idx.index_note = get_conn, index_note
    sb.webdav_client, sb.index_db = wd, idx
    monkeypatch.setitem(sys.modules, "second_brain", sb)
    monkeypatch.setitem(sys.modules, "second_brain.webdav_client", wd)
    monkeypatch.setitem(sys.modules, "second_brain.index_db", idx)

    v = rd._Vault()
    v.index("a/one.md", "One", "text")
    v.index("a/two.md", "Two", "text")
    v.index("a/bad.md", "Bad", "text")
    assert [c[0] for c in calls] == opened[:2]          # the yielded connection, not the context manager
    assert [c[1] for c in calls] == ["root/a/one.md", "root/a/two.md"]
    assert (v.indexed, v.index_skipped) == (2, 1)
    assert v.index_report() == "index: 2 indexed, 1 skipped; first error ValueError; the daily index scan indexes the rest"
