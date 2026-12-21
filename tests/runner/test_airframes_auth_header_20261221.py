"""Every airframes.io REST caller sends the key in a documented header.

airframes.io accepts only ``Authorization: Bearer <key>`` or ``X-API-Key: <key>``
(docs.airframes.io/api/authentication) and requires a key on every request from
2026-12-23. The runner sent ``X-Airframes-Token``, which the API ignores, so its
fallback tier ran keyless. These checks read the source text, so no caller
module is imported and no request is made.
"""
from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[2]

CALLERS = (
    "src/runner/main.py",
    "src/common/acars.py",
    "src/acars_watcher/acars_watcher.py",
    "scripts/gate-backfill-airframes.py",
)


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_no_caller_uses_the_undocumented_header():
    for rel in CALLERS:
        assert "X-Airframes-Token" not in _text(rel), rel


def test_every_caller_sends_a_bearer_key():
    for rel in CALLERS:
        text = _text(rel)
        assert 'f"Bearer {' in text, rel


def test_runner_headers_carry_the_key_in_both_documented_forms():
    tree = ast.parse(_text("src/runner/main.py"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_airframes_headers")
    ret = next(n for n in ast.walk(fn) if isinstance(n, ast.Return))
    assert isinstance(ret.value, ast.Dict)
    keys = {k.value for k in ret.value.keys if isinstance(k, ast.Constant)}
    assert {"Authorization", "X-API-Key"} <= keys
    ns = {"AIRFRAMES_TOKEN": "CHANGE_ME"}
    headers = eval(compile(ast.Expression(ret.value), "<headers>", "eval"), ns)
    assert headers["Authorization"] == "Bearer CHANGE_ME"
    assert headers["X-API-Key"] == "CHANGE_ME"


def test_runner_fallback_uses_the_header_helper():
    text = _text("src/runner/main.py")
    assert "headers=_airframes_headers()" in text
