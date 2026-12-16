"""2026-12-16 (operator, casebook G60/D31): the LADD tripwire's dual-purpose screen.

False positives: a letters-only entry after a code token that only looks like an aviation key
('-r', '$TAIL_FILE') no longer refuses the push. Safety scan: every form with a digit and every
real key keeps refusing it, in every file kind and position. Synthetic values only (Q-forms).
"""
from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts/leak-guard"))
import privacy_lists as pl  # noqa: E402

WORD = "QSYNWORD"                      # a letters-only entry (never a real registration)
LADD = ["QSYN1", "QX-ABC", WORD] + [f"QFILL{i}" for i in range(1000)]
FORMS = pl.aviation_forms(LADD)


def spans(src: str, kind):
    screened: list = []
    out = pl.aviation_spans(src.encode(), FORMS, set(), kind=kind, screened=screened)
    return out, screened


def load():
    spec = importlib.util.spec_from_file_location("lpc", REPO / "scripts/leak-guard/ladd_public_check.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def run(m, monkeypatch, tree):
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(LADD) + "\n"))
    return m.main(["--tree", str(tree)])


def test_file_kind():
    assert pl.file_kind("config/x/apply.sh") == pl.CODE_KIND
    assert pl.file_kind("bin/tool", b"#!") == pl.CODE_KIND
    assert pl.file_kind("docs/A.md") == pl.DOC_KIND
    assert pl.file_kind("fixtures/a.csv") == pl.DATA_KIND
    assert pl.file_kind("fixtures/a.json") == pl.DATA_KIND


def test_code_tokens_are_not_aviation_keys_for_a_letters_only_entry():
    for src in (f'read -r {WORD}\n', f'[ -r "${WORD}_X" ]\n', f'cp "$TAIL_{WORD}" /tmp/x\n',
                f'x="$HEX_{WORD}"\n', f'tail "${{{WORD}}}"\n', f'flight_{WORD}=1\n',
                f'tail {WORD}\n', f'ident\n{WORD} x\n', f'cat >/etc/tail/{WORD}\n', f'flight.{WORD}()\n'):
        hits, screened = spans(src, pl.CODE_KIND)
        assert hits == [] and screened, src


def test_real_keys_still_refuse_a_letters_only_entry():
    for kind in (pl.CODE_KIND, pl.DOC_KIND, pl.DATA_KIND, None):
        for src in (f'tail: {WORD}\n', f'registration = "{WORD}"\n', f'{{"callsign": "{WORD}"}}\n', f'r={WORD}\n'):
            hits, _ = spans(src, kind)
            assert hits, (kind, src)


def test_safety_scan_forms_with_a_digit_ignore_the_screen():
    """A live-shaped value cannot be hidden in a name, a flag or a doc: these keep failing."""
    for kind in (pl.CODE_KIND, pl.DOC_KIND, pl.DATA_KIND):
        for src in ('X_QSYN1=1\n', '"$QSYN1"\n', 'read -r QSYN1\n', 'echo QSYN1\n', 'mark QX-ABC here\n',
                    '# QSYN1\n'):
            hits, screened = spans(src, kind)
            assert hits and not screened, (kind, src)


def test_data_files_and_unscoped_callers_keep_the_old_rule():
    for kind in (pl.DATA_KIND, None):
        hits, screened = spans(f'read -r {WORD}\n', kind)
        assert hits and not screened, kind


def test_doc_screens_flags_but_not_code_name_position():
    hits, _ = spans(f'Run `read -r {WORD}` to see it.\n', pl.DOC_KIND)
    assert hits == []
    hits, _ = spans(f'tail {WORD}_x\n', pl.DOC_KIND)          # a real key in prose still counts
    assert hits


def test_push_check_passes_screened_and_logs_locations_only(monkeypatch, tmp_path, capsys):
    m = load()
    (tmp_path / "apply.sh").write_text(f'#!/bin/sh\nok\n[ -r "${WORD}_FILE" ] || cp -r "$TAIL_{WORD}" /x\n')
    assert run(m, monkeypatch, tmp_path) == 0
    out = capsys.readouterr().out
    assert "screened (not counted)" in out and "apply.sh: line(s) 3 [screened]" in out
    assert WORD not in out and "QSYN" not in out


def test_push_check_still_refuses_a_live_shaped_value_in_code(monkeypatch, tmp_path, capsys):
    m = load()
    (tmp_path / "apply.sh").write_text('#!/bin/sh\nTAIL_QSYN1=1\n')
    (tmp_path / "notes.md").write_text(f'registration: {WORD}\n')
    assert run(m, monkeypatch, tmp_path) == 1
    out = capsys.readouterr().out
    assert "apply.sh: line(s) 2 [aviation" in out and "notes.md: line(s) 1 [aviation" in out
    assert "QSYN" not in out
