"""Token rotation by expiry, not revoke (operator 2026-12-31).

scripts/mint-agent-api-token.sh: a mint expires the account's other active scoped tokens (expires_at = now) unless
--keep-old; --expire-orphans keeps the token in the delivered file and expires the rest; --revoke-label stays the
incident path. A revoke is the liveness kill signal (db.board_tokens_revoked_since), an expiry is not.

The EXPIREEOF heredoc runs here against an in-memory SQLite stand-in for common.db. Labels and token values are
made up for the test; hashes are computed, never literals.
"""
from __future__ import annotations

import contextlib
import hashlib
import re
import sqlite3
import sys
import time
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "mint-agent-api-token.sh"
TEXT = SCRIPT.read_text()
EXPIRE_PY = re.search(r"<<'EXPIREEOF'\n(.*?)\nEXPIREEOF\n", TEXT, re.S).group(1)

UL = "ctdc-agent-fixture-a"
DL = f"{UL}-api-scoped"


def h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


KEEP, OLD1, OLD2 = h("fixture-token-keep"), h("fixture-token-old-1"), h("fixture-token-old-2")


def make_db():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE auth_tokens (id INTEGER PRIMARY KEY, token_hash TEXT, user_label TEXT, device_label TEXT,"
              " expires_at REAL, revoked_at REAL)")
    rows = [(1, KEEP, UL, DL, None, None), (2, OLD1, UL, DL, None, None), (3, OLD2, UL, DL, None, 5.0),
            (4, h("fixture-other-account"), "ctdc-agent-fixture-b", "ctdc-agent-fixture-b-api-scoped", None, None),
            (5, h("fixture-other-device"), UL, "fixture-device", None, None)]
    c.executemany("INSERT INTO auth_tokens VALUES (?,?,?,?,?,?)", rows)

    @contextlib.contextmanager
    def conn():
        yield c
        c.commit()

    mod = types.ModuleType("common.db")
    mod.conn = conn
    return c, mod


def run(monkeypatch, mode: str, keep: str):
    c, mod = make_db()
    pkg = types.ModuleType("common")
    pkg.db = mod
    monkeypatch.setitem(sys.modules, "common", pkg)
    monkeypatch.setitem(sys.modules, "common.db", mod)
    monkeypatch.setenv("KEEP_HASH", keep)
    monkeypatch.setattr(sys, "argv", ["-", UL, DL, mode])
    err = None
    try:
        exec(compile(EXPIRE_PY, "EXPIREEOF", "exec"), {"__name__": "__main__"})
    except SystemExit as e:
        err = str(e)
    return c, err


def state(c):
    return {r["id"]: (r["expires_at"], r["revoked_at"]) for r in c.execute("SELECT * FROM auth_tokens")}


def test_apply_expires_the_others_and_keeps_the_delivered_token(monkeypatch, capsys):
    before = time.time()
    c, err = run(monkeypatch, "apply", KEEP)
    assert err is None
    s = state(c)
    assert s[1] == (None, None)                                    # the kept token stays active
    assert s[2][0] is not None and s[2][0] >= before and s[2][1] is None   # expired now, NOT revoked
    assert s[3] == (None, 5.0)                                     # an already revoked token is untouched
    assert s[4] == (None, None) and s[5] == (None, None)           # another account / device is untouched
    assert "expired 1 token(s)" in capsys.readouterr().out


def test_expiry_is_not_a_liveness_kill_signal(monkeypatch):
    c, _ = run(monkeypatch, "apply", KEEP)
    revoked_after = c.execute("SELECT COUNT(*) FROM auth_tokens WHERE user_label=? AND revoked_at IS NOT NULL "
                              "AND revoked_at > ?", (UL, 100.0)).fetchone()[0]
    assert revoked_after == 0          # the count board_tokens_revoked_since makes for the liveness switch


def test_plan_changes_nothing(monkeypatch, capsys):
    c, err = run(monkeypatch, "plan", KEEP)
    assert err is None
    assert state(c)[2] == (None, None)
    assert "plan; nothing changed" in capsys.readouterr().out


@pytest.mark.parametrize("keep", ["", "short", OLD2, h("fixture-not-a-token")])
def test_refuses_when_the_kept_token_is_not_active(monkeypatch, keep):
    c, err = run(monkeypatch, "apply", keep)
    assert err and "nothing changed" in err
    assert state(c)[1] == (None, None) and state(c)[2] == (None, None)


def test_mint_rotates_by_default_and_revoke_is_incident_only():
    mint_tail = TEXT[TEXT.index('[[ "$TOK" == ctdc_* ]]'):]
    assert 'expire_others "$ACCT" apply' in mint_tail
    assert "KEEP_OLD" in mint_tail
    assert mint_tail.index('KEEP_HASH="$(printf') < mint_tail.index("unset TOK")
    assert "(incident only)" in TEXT
    assert 'GOV_PASS_ENV="KEEP_HASH"' in TEXT                      # the hash travels by env name, not argv
    assert re.search(r"--expire-orphans\) ORPH=", TEXT)
