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


def test_script_is_injected_on_admin_pages_only():
    # 2026-12-28: every admin page (labels replace tailnet addresses everywhere), never /api or the static folders
    b = blocks(CONF.read_text())
    dash = b[r"~ ^/admin/"]
    assert "sub_filter" in dash and "/admin/ctdc/per-device-block.js" in dash
    assert 'Accept-Encoding ""' in dash and "limit_req" in dash
    for k, v in b.items():
        if k != r"~ ^/admin/":
            assert "sub_filter" not in v, k
    js = b["= /admin/ctdc/per-device-block.js"]
    assert "alias              /usr/share/nginx/html/ctdc-pihole/per-device-block.js;" in js
    assert "proxy_pass" not in js


def test_static_folders_match_before_the_admin_pages():
    text = CONF.read_text()
    assert text.index("location ~ ^/admin/(img|scripts|style|vendor)/") < text.index("location ~ ^/admin/ {")
    r = re.compile(r"^/admin/")
    for p in ("/admin/", "/admin/index.lp", "/admin/queries", "/admin/network"):
        assert r.match(p), p
    assert not r.match("/api/stats/top_clients")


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


# 2026-12-28 (operator): devices show only as dev-<tag>-<last octet>. Synthetic tailnet peers (100.64.0.x from
# docs/SYNTHETIC_FIXTURES.md), IPv6 from 2001:db8::/32, machine keys built at run time from all-0 runs.
import importlib.util as _ilu

_spec = _ilu.spec_from_file_location("device_labels", REPO / "config/pihole/device-labels/device_labels.py")
dl = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(dl)


def test_labels_key_on_machine_key_and_add_the_last_octet():
    mk = "mkey:" + "0" * 64
    status = {"Self": {"HostName": "box-made-up", "ID": "1", "TailscaleIPs": ["100.64.0.1", "2001:db8::1"]},
              "Peer": {"a": {"HostName": "phone-made-up", "TailscaleIPs": ["100.64.0.11", "2001:db8::b"]},
                       "b": {"HostName": "laptop-made-up", "TailscaleIPs": ["100.64.0.12"]}}}
    who = {"100.64.0.11": mk}
    lab = dl.labels(status, lambda ip: who.get(ip, ""), b"\x00" * 32)
    t_phone = dl.tag_of(mk, b"\x00" * 32)
    assert lab["100.64.0.11"] == t_phone + "-11" and lab["2001:db8::b"] == t_phone + "-11-v6"   # one device, one number
    assert lab["100.64.0.12"] == dl.tag_of("laptop-made-up", b"\x00" * 32) + "-12"
    box = lab["100.64.0.1"].rsplit("-", 1)[0]
    assert lab["127.0.0.1"] == box + "-1" and lab["::1"] == box + "-1-v6" and lab["2001:db8::1"] == box + "-1-v6"
    for v in lab.values():
        assert re.fullmatch(r"dev-[0-9a-f]{10}-(?:[0-9]{1,3}(?:-v6)?|v6-[0-9a-f]{1,4})", v), v
        assert "made-up" not in v and "100.64" not in v


def test_label_map_is_for_a_signed_in_session_only():
    b = blocks(CONF.read_text())
    lm = b["= /admin/ctdc/device-labels.json"]
    assert "auth_request       /ctdc-pihole-session;" in lm and "proxy_pass" not in lm
    s = b["= /ctdc-pihole-session"]
    assert "internal;" in s and "proxy_pass              http://127.0.0.1:8091/api/auth;" in s
    assert "proxy_pass_request_body off;" in s


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_panel_shows_labels_never_addresses():
    labels = {"100.64.0.11": "dev-0123456789-11", "100.64.0.5": "100.64.0.5", "192.0.2.10": "phone-made-up"}
    prog = ("const {shown}=require(process.argv[1]);const l=JSON.parse(process.argv[2]);"
            "console.log(JSON.stringify(['100.64.0.11','100.64.0.5','192.0.2.10','2001:db8::b','100.64.0.13']"
            ".map(ip=>shown(ip,l))));")
    out = json.loads(subprocess.run(["node", "-e", prog, str(JS), json.dumps(labels)], capture_output=True,
                                    text=True, timeout=30, check=True).stdout)
    assert out == ["dev-0123456789-11", "dev-untagged-5", "dev-untagged-10", "dev-untagged-b", "dev-untagged-13"]
    assert "r.name" not in JS.read_text()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_every_tailnet_address_in_text_becomes_its_label():
    labels = {"100.64.0.11": "dev-0123456789-11"}
    texts = ["100.64.0.11", "client 100.64.0.11 asked", "100.64.0.5 and 100.64.0.11",
             "fd7a:115c:a1e0::b", "192.0.2.10", "1100.64.0.11", "100.64.0.11.example", "v100.64.0.1",
             "198.51.100.7", "203.0.113.5", "dev-0123456789-11", "Client 100.64.0.11.", "(100.64.0.12)"]
    prog = ("const {relabel}=require(process.argv[1]);const a=JSON.parse(process.argv[2]);"
            "console.log(JSON.stringify(a[0].map(t=>relabel(t,a[1]))));")
    out = json.loads(subprocess.run(["node", "-e", prog, str(JS), json.dumps([texts, labels])], capture_output=True,
                                    text=True, timeout=30, check=True).stdout)
    assert out == ["dev-0123456789-11", "client dev-0123456789-11 asked", "dev-untagged-5 and dev-0123456789-11",
                   "dev-untagged-b", "192.0.2.10", "1100.64.0.11", "100.64.0.11.example", "v100.64.0.1",
                   "198.51.100.7", "203.0.113.5", "dev-0123456789-11", "Client dev-0123456789-11.",
                   "(dev-untagged-12)"]


def test_ipv6_only_device_keeps_its_group():
    # 2026-12-30: with no IPv4 address there is no octet to borrow
    status = {"Self": {"HostName": "box-made-up", "ID": "1", "TailscaleIPs": ["100.64.0.1"]},
              "Peer": {"a": {"HostName": "tablet-made-up", "TailscaleIPs": ["2001:db8::c"]}}}
    lab = dl.labels(status, lambda ip: "", b"\x00" * 32)
    assert lab["2001:db8::c"] == dl.tag_of("tablet-made-up", b"\x00" * 32) + "-v6-c"
