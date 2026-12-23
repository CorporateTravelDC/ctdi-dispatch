"""2026-12-22: scripts/events/es-snapshot.py, the Events page's copied list from the blog repo.

It reads front matter (draft: false only) and _data/newsdesk.json from a separate repo, read only, and writes one
JSON file. A synthetic repo in tmp_path; example.com URLs only."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("es_snapshot", ROOT / "scripts/events/es-snapshot.py")
snap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snap)


def _repo(tmp_path):
    md = tmp_path / "repo/_md"
    md.mkdir(parents=True)
    (md / "one.md").write_text('---\ntitle: "Example Summit Week"\ndescription: "A test piece"\ndate: 2026-12-01\n'
                               'draft: false\nslug: "one"\ncanonical_url: "https://example.com/one.html"\n'
                               'tags:\n  - x\n---\nBody\n')
    (md / "two.md").write_text('---\ntitle: "A draft"\ndraft: true\n---\nBody\n')
    (md / "three.md").write_text("No front matter\n")
    data = tmp_path / "repo/_data"
    data.mkdir()
    (data / "newsdesk.json").write_text(json.dumps({"about": "x", "items": [
        {"date": "2026-12-20", "line": "Sample Forum 2027 sets dates", "link": "https://example.com/n",
         "source": "Example", "lane": "a", "extra": "dropped"}]}))
    return tmp_path / "repo"


def test_snapshot_keeps_published_articles_and_the_picks(tmp_path):
    repo = _repo(tmp_path)
    before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    out = tmp_path / "out/es-snapshot.json"
    assert snap.main(["--repo", str(repo), "--out", str(out)]) == 0
    d = json.loads(out.read_text())
    assert [a["title"] for a in d["articles"]] == ["Example Summit Week"]
    assert d["articles"][0]["canonical_url"] == "https://example.com/one.html"
    assert d["newsdesk"] == [{"date": "2026-12-20", "line": "Sample Forum 2027 sets dates",
                              "link": "https://example.com/n", "source": "Example", "lane": "a"}]
    assert {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()} == before      # the blog repo is unchanged
    assert not list(out.parent.glob(".es-snapshot.*"))                                # no temp file left


def test_a_missing_repo_fails_without_writing(tmp_path):
    out = tmp_path / "out.json"
    assert snap.main(["--repo", str(tmp_path / "nothing"), "--out", str(out)]) == 1
    assert not out.exists()


def test_the_timer_is_daily_with_no_requires():
    svc = (ROOT / ".config/systemd/user/corporatetraveldc-events-es-snapshot.service").read_text()
    tmr = (ROOT / ".config/systemd/user/corporatetraveldc-events-es-snapshot.timer").read_text()
    assert "scripts/events/es-snapshot.py" in svc and "Requires=" not in svc and "Wants=" not in svc
    assert "OnCalendar=*-*-* 14:00:00 UTC" in tmr and "Persistent=true" in tmr
