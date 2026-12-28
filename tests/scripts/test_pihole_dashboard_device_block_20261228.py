"""nginx pihole vhost (2026-12-28): the dashboard page gets one extra script, a per-device block rate panel.
The script is injected on the dashboard page only, is served by nginx from a fixed file, and its row maths is right.
Synthetic addresses only (RFC 5737 192.0.2.x)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CONF = REPO / "nginx/conf.d/pihole.example.com.conf"
JS = REPO / "nginx/static/pihole/per-device-block.js"


def blocks(text: str) -> dict[str, str]:
    out = {}
    for m in re.finditer(r"location\s+([^{]+?)\s*\{(.*?)\n    \}", text, re.S):
        out[m.group(1).strip()] = m.group(2)
    return out


def test_script_is_injected_on_the_dashboard_page_only():
    b = blocks(CONF.read_text())
    dash = b[r"~ ^/admin/(index\.lp)?$"]
    assert "sub_filter" in dash and "/admin/ctdc/per-device-block.js" in dash
    assert 'Accept-Encoding ""' in dash and "limit_req" in dash
    for k, v in b.items():
        if k != r"~ ^/admin/(index\.lp)?$":
            assert "sub_filter" not in v, k
    js = b["= /admin/ctdc/per-device-block.js"]
    assert "alias              /usr/share/nginx/html/ctdc-pihole/per-device-block.js;" in js
    assert "proxy_pass" not in js


def test_regex_matches_dashboard_and_nothing_else():
    r = re.compile(r"^/admin/(index\.lp)?$")
    assert r.match("/admin/") and r.match("/admin/index.lp")
    for p in ("/admin", "/admin/queries", "/admin/login", "/admin/settings/dns", "/admin/index.lp/x"):
        assert not r.match(p), p


def test_script_uses_text_not_markup_for_device_names():
    s = JS.read_text()
    assert "textContent" in s
    assert "innerHTML" not in s.split("function box()")[1].split("function draw")[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_rows_maths():
    total = {"clients": [{"ip": "192.0.2.10", "name": "phone", "count": 200},
                         {"ip": "192.0.2.11", "name": "", "count": 1000},
                         {"ip": "192.0.2.12", "name": "tv", "count": 0}]}
    blocked = {"clients": [{"ip": "192.0.2.10", "name": "phone", "count": 66},
                           {"ip": "192.0.2.11", "name": "", "count": 16},
                           {"ip": "192.0.2.99", "name": "gone", "count": 5}]}
    prog = ("const {rows}=require(process.argv[1]);const a=JSON.parse(process.argv[2]);"
            "console.log(JSON.stringify(rows(a[0],a[1])));")
    out = subprocess.run(["node", "-e", prog, str(JS), json.dumps([total, blocked])],
                         capture_output=True, text=True, timeout=30, check=True).stdout
    r = json.loads(out)
    assert [x["ip"] for x in r] == ["192.0.2.11", "192.0.2.10", "192.0.2.12"]
    assert r[0]["blocked"] == 16 and abs(r[0]["pct"] - 1.6) < 1e-9
    assert r[1]["blocked"] == 66 and abs(r[1]["pct"] - 33.0) < 1e-9
    assert r[2]["pct"] == 0
