"""2026-12-03 (operator: root-cause the lockdowns): the hourly root leak scan read every agent
transcript three times an hour (~600 CPU-s, 13+ min). A file found clean is remembered by
(inode, size, ctime) under one fingerprint of the check set, and re-read when it changes, when
the check set changes, or after CLEAN_CACHE_MAX_AGE_S. Synthetic secrets only."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_transcript_leak_scan import FAKE, load  # noqa: E402


def _setup(monkeypatch, tmp_path):
    m = load(monkeypatch, tmp_path)
    root = tmp_path / "home"
    root.mkdir()
    clean = root / "clean.jsonl"
    clean.write_text('{"msg": "nothing to see"}\n')
    leaky = root / "leaky.jsonl"
    leaky.write_text(f'{{"msg": "{FAKE}"}}\n')
    secrets = m.load_secret_values()
    return m, root, clean, leaky, secrets


def _reads(m, monkeypatch):
    seen = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: seen.append(self.name) or real(self))
    return seen


def test_clean_file_is_not_reread_until_it_changes(monkeypatch, tmp_path):
    m, root, clean, leaky, secrets = _setup(monkeypatch, tmp_path)
    cpath = tmp_path / "cache.json"
    m.CACHE = m.CleanCache(cpath, "fp1")
    assert set(m.scan([root], secrets)) == {leaky}
    m.CACHE = m.CleanCache(cpath, "fp1")
    seen = _reads(m, monkeypatch)
    assert set(m.scan([root], secrets)) == {leaky}
    assert "clean.jsonl" not in seen and "leaky.jsonl" in seen     # a file with a hit is always re-read
    assert m.CACHE.skipped == 1
    # any write changes ctime, even with the mtime put back
    st = clean.stat()
    clean.write_text(f'{{"msg": "{FAKE}"}}\n')
    os.utime(clean, ns=(st.st_atime_ns, st.st_mtime_ns))
    m.CACHE = m.CleanCache(cpath, "fp1")
    assert set(m.scan([root], secrets)) == {leaky, clean}
    assert not cpath.read_text().count(FAKE)
    assert oct(cpath.stat().st_mode & 0o777) == "0o600"


def test_a_new_check_set_or_age_drops_the_memory(monkeypatch, tmp_path):
    m, root, clean, leaky, secrets = _setup(monkeypatch, tmp_path)
    cpath = tmp_path / "cache.json"
    m.CACHE = m.CleanCache(cpath, "fp1")
    m.scan([root], secrets)
    assert m.CleanCache(cpath, "fp2").entries == {}
    later = time.time() + m.CLEAN_CACHE_MAX_AGE_S + 1
    assert m.CleanCache(cpath, "fp1", now=later).entries == {}
    assert m.CleanCache(cpath, "fp1").entries


def test_fingerprint_moves_with_every_class(monkeypatch, tmp_path):
    m, root, clean, leaky, secrets = _setup(monkeypatch, tmp_path)
    base = m.check_fingerprint(secrets, frozenset({b"qzx7k2"}), frozenset(), set())
    assert base == m.check_fingerprint(secrets, frozenset({b"qzx7k2"}), frozenset(), set())
    assert base != m.check_fingerprint(secrets, frozenset({b"qzx7k3"}), frozenset(), set())
    assert base != m.check_fingerprint({**secrets, "X": [b"another-value"]}, frozenset({b"qzx7k2"}),
                                       frozenset(), set())
    assert base != m.check_fingerprint(secrets, frozenset({b"qzx7k2"}), frozenset(), {"allowed"})


def test_no_cache_for_a_non_root_run_without_the_test_path(monkeypatch, tmp_path):
    m = load(monkeypatch, tmp_path)
    monkeypatch.delenv("LEAK_GUARD_CLEAN_CACHE", raising=False)
    if os.geteuid() != 0:
        assert m._cache_path() is None
