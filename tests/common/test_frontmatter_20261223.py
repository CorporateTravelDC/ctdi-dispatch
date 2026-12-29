"""Front-matter title rule for every written note (operator 2026-12-23): common.frontmatter, the vault writer
(second_brain.webdav_client), the contribution path (common.governance.prepare_contribution) and the handoff
mirror. Synthetic values only (docs/SYNTHETIC_FIXTURES.md): example.com / example.org, CHANGE_ME."""
import calendar
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from common import frontmatter as fm  # noqa: E402

NOW = calendar.timegm((2026, 12, 23, 12, 0, 0))


def test_real_title_is_kept_and_body_unchanged():
    doc = '---\ntitle: "Quarterly vendor review"\ndate: 2026-12-23\n---\n\n# Something else\n\nBody.\n'
    assert fm.ensure_title(doc, task="t", now=NOW) == doc


def test_heading_becomes_the_title_inside_existing_front_matter():
    doc = "---\ndate: 2026-12-23\ningest_method: example-watch\n---\n\n# Example Daily Watch — 2026-12-23\n\nText.\n"
    out = fm.ensure_title(doc, now=NOW)
    head, body = fm.split(out)
    assert fm.field(head, "title") == "Example Daily Watch — 2026-12-23"
    assert fm.field(head, "title_generated") == "true"
    assert fm.field(head, "ingest_method") == "example-watch"
    assert body == fm.split(doc)[1]


def test_subject_then_first_sentence_then_placeholder():
    assert fm.derive_title("---\nsubject: Ledger promotion plan\n---\n\nNo heading here.\n", now=NOW) == \
        ("Ledger promotion plan", True)
    t, gen = fm.derive_title("A short note about [the board](https://example.com/x). More text follows.\n", now=NOW)
    assert (t, gen) == ("A short note about the board", True)
    t, gen = fm.derive_title("\n\n", task="example-task", now=NOW)
    assert (t, gen) == ("draft.example-task.20261223T120000Z", True)
    assert fm.derive_title("", now=NOW, fallback=False) == (None, True)


def test_hint_is_used_before_the_first_sentence():
    t, _ = fm.derive_title("plain text without a heading.\n", hint="weekly-review_notes", now=NOW)
    assert t == "weekly review notes"


def test_cap_on_a_word_boundary():
    long = "# " + " ".join(["word"] * 80) + "\n"
    t, _ = fm.derive_title(long, now=NOW)
    assert len(t) <= fm.TITLE_CAP + 1 and t.endswith("…") and "  " not in t


@pytest.mark.parametrize("line", [
    "# Call me at 555-010-0199 today",
    "# Write to swimuser@example.com",
    "# Meet at 100 Example Street",
    "# Host 192.0.2.10 is down",
])
def test_personal_looking_candidates_are_skipped(line):
    t, gen = fm.derive_title(line + "\n\nThe review is finished.\n", task="x", now=NOW)
    assert t == "The review is finished" and gen
    t2, _ = fm.derive_title(line + "\n", task="x", now=NOW)
    assert t2 == "draft.x.20261223T120000Z"


def test_note_without_front_matter_gets_a_block_and_keeps_its_text():
    doc = "# Example heading\n\nBody.\n"
    out = fm.ensure_title(doc, now=NOW)
    assert out.startswith('---\ntitle: "Example heading"\ntitle_generated: true\n---\n\n') and out.endswith(doc)


def test_non_text_is_returned_as_is():
    assert fm.ensure_title(b"\x00\x01") == b"\x00\x01"


# ── routed writers ────────────────────────────────────────────────────────────

def _load_webdav(monkeypatch):
    monkeypatch.setenv("NEXTCLOUD_ADMIN_USER", "CHANGE_ME")
    from second_brain import webdav_client as w
    sent = {}

    class R:
        status_code = 201

        def raise_for_status(self):
            return None

    def fake_request(method, url, **kw):
        sent.setdefault("bodies", []).append(kw.get("data"))
        return R()

    monkeypatch.setattr(w.requests, "request", fake_request)
    monkeypatch.setattr(w, "mkdirs", lambda rel: None)
    monkeypatch.setattr(w, "_auth", lambda: ("CHANGE_ME", "CHANGE_ME"))
    monkeypatch.setattr(w, "_base_url", lambda: "https://example.org/dav")
    return w, sent


def test_vault_put_adds_the_title_to_markdown_only(monkeypatch):
    w, sent = _load_webdav(monkeypatch)
    w.put("Biz/04-Syntheses/daily/example.md", "---\ndate: 2026-12-23\n---\n\n# Example Watch\n\nx\n")
    w.put("Biz/archive/example.tar.gz", b"\x1f\x8b", content_type="application/gzip")
    w.put_create_only("Biz/04-Syntheses/example.md", "# Created once\n")
    w.put("Biz/04-Syntheses/verbatim.md", "# Kept as is\n", ensure_title=False)
    md, gz, co, verb = sent["bodies"]
    assert b'title: "Example Watch"' in md and b"title_generated: true" in md
    assert gz == b"\x1f\x8b"
    assert co.startswith(b'---\ntitle: "Created once"')
    assert verb == b"# Kept as is\n"


def test_contribution_title_is_derived_from_the_content(monkeypatch):
    from common import governance
    monkeypatch.setattr(governance, "contribution_path", lambda account, task, title, now=None: f"x/{title}.md")
    out = governance.prepare_contribution("ctdc-agent-example", "example-task", None,
                                          "# A derived heading\n\nBody.\n", "CHANGE_ME", now=NOW)
    assert out["title"] == "A derived heading" and out["title_generated"] is True
    empty = governance.prepare_contribution("ctdc-agent-example", "example-task", "  ", "\n", "CHANGE_ME", now=NOW)
    assert empty["title"] == "draft.example-task.20261223T120000Z"
    real = governance.prepare_contribution("ctdc-agent-example", "example-task", "Real title",
                                           "# Other\n", "CHANGE_ME", now=NOW)
    assert real["title"] == "Real title" and real["title_generated"] is False


def _backfill():
    spec = importlib.util.spec_from_file_location("fm_backfill", ROOT / "scripts" / "frontmatter-backfill.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("path,skipped", [
    ("corporatetraveldc/04-Syntheses/daily/example-watch.md", False),
    ("corporatetraveldc/01-Sources/personal-notes/Series/contributions/x/ctdc-agent-example/a.md", True),
    ("corporatetraveldc/01-Sources/personal-notes/Series/handoff/from-box/2026-12-23/a.md", True),
    ("corporatetraveldc/00-Inbox/ladd-example.md", True),
    ("corporatetraveldc/04-Syntheses/withheld/example.md", True),
    ("corporatetraveldc/04-Syntheses/vault-graph.html", True),
])
def test_backfill_never_touches_create_only_or_protected_paths(path, skipped):
    assert bool(_backfill().SKIP.search(path)) is skipped


def test_backfill_keeps_the_original_mtime_for_provenance():
    new = fm.ensure_title("# Example\n\nBody.\n", now=NOW)
    out = _backfill().with_provenance(new, "Tue, 01 Dec 2026 10:00:00 GMT")
    assert 'original_mtime: "Tue, 01 Dec 2026 10:00:00 GMT"' in out and out.endswith("# Example\n\nBody.\n")


# ── 2026-12-26: the sample dry run (a relay step never reads every note again) ────────────────────────────────────

def test_sample_evenly_spreads_over_the_whole_list():
    sample = _backfill().sample_evenly
    assert sample(list(range(1000)), 5) == [0, 250, 500, 749, 999]
    assert sample(list(range(3)), 10) == [0, 1, 2] and sample([], 4) == [] and sample(list(range(9)), 1) == [0]


def _fake_vault(monkeypatch, n):
    import contextlib
    monkeypatch.setenv("NEXTCLOUD_ADMIN_USER", "CHANGE_ME")
    from second_brain import webdav_client
    index_db = types.ModuleType("second_brain.index_db")   # a stand-in: the real module needs the vault env at import
    monkeypatch.setitem(sys.modules, "second_brain.index_db", index_db)
    notes = {f"corporatetraveldc/04-Syntheses/example-{i:05d}.md":
             (b"---\ntitle: Kept\n---\nBody.\n" if i % 4 == 0 else b"# Example\n\nBody.\n") for i in range(n)}
    reads = []

    class _Conn:
        def execute(self, _sql):
            return types.SimpleNamespace(fetchall=lambda: [(p, "") for p in sorted(notes)])

    monkeypatch.setattr(index_db, "get_conn", lambda: contextlib.nullcontext(_Conn()), raising=False)
    monkeypatch.setattr(webdav_client, "get", lambda rel: reads.append(rel) or notes[rel])
    monkeypatch.setattr(webdav_client, "put", lambda *a, **k: pytest.fail("a dry run never writes"))
    return reads


def test_a_sample_dry_run_reads_only_the_sample_and_projects_the_totals(monkeypatch, capsys):
    reads = _fake_vault(monkeypatch, 2000)
    assert _backfill().main(["--sample", "400"]) == 0
    out = capsys.readouterr().out
    assert len(reads) == 400
    assert "sample: 400 of 2000 notes" in out and "... 200/400 checked" in out
    assert "projected for all 2000 notes: about 1500 to title, 500 already titled" in out


def test_sample_with_apply_is_refused(monkeypatch):
    _fake_vault(monkeypatch, 10)
    with pytest.raises(SystemExit):
        _backfill().main(["--sample", "5", "--apply"])
