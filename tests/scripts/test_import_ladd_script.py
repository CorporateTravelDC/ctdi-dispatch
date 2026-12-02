"""scripts/import-ladd.sh (2026-12-01): the ONE LADD import script. It takes files from ~/LADD_* or the RAM intake,
never prints a value from them, and the old name is gone."""
from __future__ import annotations

import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
S = REPO / "scripts/import-ladd.sh"


def test_one_script_and_the_old_name_is_gone():
    assert S.exists() and not (REPO / "scripts/ladd-import.sh").exists()
    assert subprocess.run(["bash", "-n", str(S)]).returncode == 0


def test_it_takes_home_directory_files_and_ledgers_and_shreds_them():
    s = S.read_text()
    assert "-name 'LADD_*' -newermt '-2 days'" in s
    assert 'shred -u "$f"' in s and "ladd-source-deleted" in s and "fstrim" in s
    assert "cmp -s" in s                                   # disk copies removed only after a verified copy


LA = REPO / "scripts/ladd_lookaside.py"


def test_the_crypto_erase_import_and_the_look_aside_check_are_kept():
    s = S.read_text()
    for part in ("openssl enc -aes-256-ctr", "LOOK-ASIDE CHECK", "ladd_lookaside.py\" check", "--stamp-only",
                 "crypto-erase", "--validate", "-e LADD_LOOKASIDE_KEY "):
        assert part in s, part


def test_it_works_through_a_symlink():
    assert 'readlink -f "${BASH_SOURCE[0]}"' in S.read_text()


def test_the_import_never_replaces():
    s = S.read_text()
    assert "full replace" not in s and "never a replace" in s
    assert "before.lst" in s
    la = LA.read_text()                                             # the check expects before + file - removals
    assert "expected = (set(B) | set(L)) - rm" in la
    f = (REPO / "scripts/import-ladd-filter.py").read_text()
    assert "not_in_file_kept" in f and "would_drop" not in f
    assert "INSERT OR IGNORE INTO faa_ladd_aircraft" in f and "faa_upsert_ladd(" not in f.split("def main")[1]
    d = (REPO / "src/common/db.py").read_text()
    start = d.index("def faa_upsert_ladd"); end = d.index("def faa_ladd_count")
    assert "DELETE" not in d[start:end].split('"""')[2]               # no delete in the function body


def test_pia_form_removals_are_counted_apart_not_failed():
    s = LA.read_text()
    assert "pia_rm" in s and "is_pia_callsign" in s


def test_the_look_aside_key_is_never_printed_or_put_in_argv():
    s = S.read_text()
    assert 'LADD_LOOKASIDE_KEY="$(cat "$LA_KEY_FILE")"' in s and "umask 077; openssl rand -hex 32" in s
    assert "echo \"$LADD_LOOKASIDE_KEY" not in s and "-e LADD_LOOKASIDE_KEY=" not in s
