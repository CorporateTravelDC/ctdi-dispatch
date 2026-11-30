"""
2026-11-29 (operator: "versioned copies, but only one that is ever actually executable").

A compacted or resumed session re-injects the skill text it loaded at first use; on 11-29
that was an 11-01 copy of flight-hifi-track, weeks older than the installed one. The
managed SessionStart hook names every installed (granted) skill that changed after the
session began and tells the session to Read it from disk. It only adds context and never
blocks a session.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "scripts" / "ctdc-skill-freshness-hook.py"
POLICY = json.loads((ROOT / "config" / "claude-code" / "managed-settings.json").read_text())

spec = importlib.util.spec_from_file_location("fresh", HOOK)
fresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fresh)

T0 = 1_800_000_000.0          # session start
LATER = T0 + 18 * 86400       # installed after the session began


def _skill(base: Path, name: str, mtime: float, granted: bool = True) -> None:
    d = base / name
    (d / "scripts").mkdir(parents=True)
    for f in (d / "SKILL.md", d / "scripts" / "x.py"):
        f.write_text("x")
        os.utime(f, (mtime, mtime))
    if granted:
        (d / ".ctdc-grant").write_text("{}")


def _transcript(tmp: Path, start: float) -> Path:
    from datetime import datetime, timezone
    t = tmp / "t.jsonl"
    ts = datetime.fromtimestamp(start, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    t.write_text(json.dumps({"type": "summary"}) + "\n" + json.dumps({"timestamp": ts}) + "\n")
    return t


def test_names_only_granted_skills_changed_after_the_session_began(tmp_path):
    base = tmp_path / "skills"
    _skill(base, "flight-hifi-track", LATER)
    _skill(base, "pdf", T0 - 3600)                          # older than the session: fine
    _skill(base, "stray", LATER, granted=False)             # not a reconciled copy: never an edition
    changed = fresh.changed_since(T0, str(base))
    assert [n for n, _ in changed] == ["flight-hifi-track"]
    msg = fresh.message(changed, str(base))
    assert "flight-hifi-track/SKILL.md" in msg and "OLDER version" in msg and "Read its" in msg


def test_session_start_is_the_first_timestamp(tmp_path):
    assert abs(fresh.session_start(str(_transcript(tmp_path, T0))) - T0) < 1
    assert fresh.session_start(str(tmp_path / "missing.jsonl")) is None


def _run(payload, home: Path) -> subprocess.CompletedProcess:
    data = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run([sys.executable, str(HOOK)], input=data, capture_output=True, text=True,
                          env={**os.environ, "HOME": str(home)})


def test_hook_output_on_compact(tmp_path):
    _skill(tmp_path / ".claude" / "skills", "flight-hifi-track", LATER)
    t = _transcript(tmp_path, T0)
    r = _run({"source": "compact", "transcript_path": str(t)}, tmp_path)
    assert r.returncode == 0
    ctx = json.loads(r.stdout)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "SessionStart" and "flight-hifi-track" in ctx["additionalContext"]


def test_hook_is_silent_on_startup_and_fails_open(tmp_path):
    _skill(tmp_path / ".claude" / "skills", "flight-hifi-track", LATER)
    t = _transcript(tmp_path, T0)
    for payload in ({"source": "startup", "transcript_path": str(t)}, "not json",
                    {"source": "resume", "transcript_path": str(tmp_path / "none.jsonl")}):
        r = _run(payload, tmp_path)
        assert r.returncode == 0 and r.stdout == ""


def test_hook_is_wired_installed_and_checked():
    ss = POLICY["hooks"]["SessionStart"]
    e = [x for x in ss if any("ctdc-skill-freshness-hook.py" in h["command"] for h in x["hooks"])]
    assert len(e) == 1 and set(e[0]["matcher"].split("|")) == {"compact", "resume"}
    assert e[0]["hooks"][0]["command"].startswith("/usr/bin/python3 /usr/local/libexec/ctdc/")
    root_copies = (ROOT / "scripts" / "install-root-copies.sh").read_text()
    assert "scripts/ctdc-skill-freshness-hook.py" in root_copies.split("SCRIPTS=(", 1)[1].split(")", 1)[0]
    assert "skill freshness hook" in (ROOT / "scripts" / "claude-policy-check.sh").read_text()
    assert os.access(HOOK, os.X_OK)
