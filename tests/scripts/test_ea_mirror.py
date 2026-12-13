"""tests/scripts/test_ea_mirror.py -- 2026-11-26: the EA read mirror (scripts/mirror/)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SPLIT = REPO / "scripts/mirror/ea_mirror_split.py"
SCRIPT = (REPO / "scripts/mirror/ea-mirror.sh").read_text()


def run_split(tmp_path, entries, keep="3"):
    data = "".join(json.dumps(e) + "\n" for e in entries)
    return subprocess.run([sys.executable, str(SPLIT), str(tmp_path / "j"), keep], input=data, text=True,
                          capture_output=True, check=True)


def test_split_writes_one_rolling_file_per_unit(tmp_path):
    t = 1_795_500_000_000_000
    run_split(tmp_path, [
        {"_SYSTEMD_USER_UNIT": "corporatetraveldc-ingest-fdps.service", "MESSAGE": "a", "__REALTIME_TIMESTAMP": str(t)},
        {"_SYSTEMD_USER_UNIT": "corporatetraveldc-ingest-fdps.service", "MESSAGE": [104, 105], "__REALTIME_TIMESTAMP": str(t)},
        {"_SYSTEMD_USER_UNIT": "corporatetraveldc-backup.service", "MESSAGE": "b", "__REALTIME_TIMESTAMP": str(t)},
        "not json",
    ])
    f = tmp_path / "j/corporatetraveldc-ingest-fdps.service.log"
    assert f.read_text().splitlines() == ["2026-11-24T06:00:00Z a", "2026-11-24T06:00:00Z hi"]
    run_split(tmp_path, [{"_SYSTEMD_USER_UNIT": "corporatetraveldc-ingest-fdps.service", "MESSAGE": f"m{i}",
                          "__REALTIME_TIMESTAMP": str(t)} for i in range(5)])
    assert [l.split()[1] for l in f.read_text().splitlines()] == ["m2", "m3", "m4"]      # newest KEEP lines only


def test_split_names_are_safe(tmp_path):
    run_split(tmp_path, [{"_SYSTEMD_USER_UNIT": "../../evil unit", "MESSAGE": "x", "__REALTIME_TIMESTAMP": "1"}])
    assert [p.name for p in (tmp_path / "j").iterdir()] == [".._.._evil_unit.log"]
    assert not (tmp_path / "evil unit.log").exists()


def test_mirror_redacts_then_scans_then_publishes():
    r, s, p = SCRIPT.index(" redact --root"), SCRIPT.index(" scan --root"), SCRIPT.index("rsync -a --delete")
    assert r < s < p
    assert "--require-ladd --require-coords" in SCRIPT[r:s] and "--include-live" in SCRIPT[r:s]
    gate = SCRIPT[s:p]
    assert "NOT publishing" in gate and "exit 1" in gate


def test_mirror_never_lists_borg_near_the_nightly_or_without_the_backup_lock():
    assert '10#$hour >= 12 && 10#$hour < 20' in SCRIPT
    assert 'flock -n "$BSTATE/.lock" podman unshare' in SCRIPT


def test_mirror_reads_no_secret_files_and_only_selects():
    assert "dispatch-secrets.env" not in SCRIPT and "source " not in SCRIPT
    sql = [l for l in SCRIPT.splitlines() if l.strip().upper().startswith(("INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "TRUNCATE"))]
    assert not sql


def test_growth_queries_publish_counts_and_dates_only():
    # 2026-12-07: the longitudinal vault view. The OUTPUT is counts, days and methods only: never a path, title,
    # content or tag. Paths and content are read only to join and to pull a date out of the front matter.
    import re
    block = SCRIPT[SCRIPT.index("vault_documents ORDER BY id LIMIT 3"):SCRIPT.index('"$W/db/vault-growth.txt"')]
    outputs = [l for l in block.splitlines() if re.match(r"\s*(UNION ALL )?SELECT '", l)]
    assert len(outputs) >= 4                                           # created, modified, indexed, created-from
    for l in outputs:
        for col in ("path", "title", "content", "filename", "tags", "etag"):
            assert not re.search(rf"\b{col}\b", l), (col, l)
    assert re.search(r"substring\(n\.content from '[^']*\(\[0-9\]\{4\}-", block)          # content -> a date only
    assert "db/vault-growth.txt" in SCRIPT and "db/compile-history.txt" in SCRIPT
    assert SCRIPT.index('"$W/db/compile-history.txt"') < SCRIPT.index("redact --root \"$W\"")      # redacted + scanned before publish


def test_growth_has_all_three_dates_and_casts_timestamps():
    # 2026-12-07: first created, last modified, last indexed (indexed_at alone moved on the 08-18 / 10-07 re-indexes);
    # started_at is timestamptz, so left(started_at, 10) failed outright
    for kind in ("'created'", "'modified'", "'indexed'", "'created-from'"):
        assert f"SELECT {kind}" in SCRIPT, kind
    assert "to_date(substr(d.mtime, 6, 11), 'DD Mon YYYY')" in SCRIPT
    assert "left(started_at, 10)" not in SCRIPT and "to_char(started_at, 'YYYY-MM-DD')" in SCRIPT


# ---- vault folders (2026-12-13) ------------------------------------------------------------------------------
import importlib.util as _ilu
import io as _io
import json as _json
import sys as _sys
import types as _types
from pathlib import Path as _P

_MIR = _P(__file__).resolve().parents[2] / "scripts" / "mirror"


def _load(name):
    spec = _ilu.spec_from_file_location(name, _MIR / f"{name}.py")
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_vault_section_reads_through_the_container_client_and_is_scanned_before_publish():
    text = (_MIR / "ea-mirror.sh").read_text()
    i = text.index("vault folders the EA's research route cannot reach")
    assert i < text.index("# ---- redact, verify, publish")             # redacted and scanned like everything else
    assert 'python3 - "${VDIRS[@]}"' in text and '< "${HERE}/vault_fetch.py"' in text
    assert "python3 -c" not in text
    conf = (_MIR / "vault-folders.conf").read_text()
    assert "01-Sources/personal-notes/Series/contributions/personal-exposure-daily/ctdc-agent-anthropic-cowork|" in conf
    assert "01-Sources/personal-notes/Series/contributions/personal-exposure-weekly/ctdc-agent-anthropic-cowork|" in conf


def test_vault_fetch_keeps_newest_n_md_and_reports_failures(monkeypatch, capsys):
    fake = _types.SimpleNamespace(BUSINESS_ROOT="biz")
    store = {f"biz/notes/2026-12-0{d}.md": f"day {d}".encode() for d in range(1, 6)}
    store["biz/notes/image.png"] = b"x"
    fake.list_files = lambda rel: ([{"path": p} for p in store if p.startswith(rel + "/")]
                                   if rel != "biz/broken" else (_ for _ in ()).throw(RuntimeError("401")))
    fake.get = lambda p: store.get(p)
    pkg = _types.ModuleType("second_brain")
    pkg.webdav_client = fake
    monkeypatch.setitem(_sys.modules, "second_brain", pkg)
    monkeypatch.setitem(_sys.modules, "second_brain.webdav_client", fake)
    mod = _load("vault_fetch")
    mod.main(["notes|3", "broken|5", "../etc|5"])
    out = [_json.loads(x) for x in capsys.readouterr().out.splitlines()]
    files = [o["name"] for o in out if "name" in o]
    assert files == ["2026-12-03.md", "2026-12-04.md", "2026-12-05.md"]
    status = {o["folder"]: o["status"] for o in out if "status" in o}
    assert status["notes"] == "ok" and status["broken"].startswith("list failed") and status["../etc"].startswith("refused")


def test_vault_write_sanitises_and_never_escapes(tmp_path, monkeypatch):
    mod = _load("vault_write")
    lines = [
        {"folder": "a/b", "name": "2026-12-01.md", "content": "hello"},
        {"folder": "../../x", "name": "../evil.md", "content": "nope"},
        {"folder": "a/b", "status": "ok", "count": 1},
    ]
    monkeypatch.setattr(_sys, "stdin", _io.StringIO("\n".join(_json.dumps(x) for x in lines)))
    assert mod.main(str(tmp_path)) == 0
    assert (tmp_path / "a" / "b" / "2026-12-01.md.txt").read_text() == "hello"
    assert all(str(p.resolve()).startswith(str(tmp_path.resolve())) for p in tmp_path.rglob("*"))
    assert "a/b | ok | 1 files" in (tmp_path / "INDEX.txt").read_text()


def test_gate_baggage_stats_are_counts_only_and_the_heavy_join_runs_last():
    s = SCRIPT
    i = s.index("SELECT 'obs'")
    block = s[i:s.index("db/gate-baggage.txt", i)]
    assert block.index("SELECT 'lead'") > block.index("SELECT 'aeroapi'") > block.index("SELECT 'changes'")
    for col in ("value_norm", "value_raw", "leg_key,", "flight_num,", "airport,"):
        assert f"SELECT {col}" not in block and f", {col}" not in block.split("FROM")[0]
    assert "SELECT 'obs', substr(observed_at, 1, 10), source, side, field, count(*), count(DISTINCT leg_key)" in block
