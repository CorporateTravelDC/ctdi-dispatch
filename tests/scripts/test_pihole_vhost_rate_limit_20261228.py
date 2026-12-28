"""
tests/scripts/test_pihole_vhost_rate_limit_20261228.py

2026-12-28 (operator): the Pi-hole admin pages broke behind the nginx proxy. The login page loads 32 static files at
once, the shared zone allowed a burst of 20, and every request after that got a 503 (no logo, no counters). The
fail2ban limit-req jail bans on one such line. Pins the fix in the tracked vhost:
  * the admin static folders have no limit_req;
  * login (/api/auth) keeps a small burst;
  * every other path has a burst that fits one dashboard load and is still limited.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
VHOST = REPO / "nginx" / "conf.d" / "pihole.example.com.conf"


def _locations(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in re.finditer(r"location\s+([^{]+?)\s*\{(.*?)\n\s*\}", text, re.S):
        out[m.group(1).strip()] = m.group(2)
    return out


def _burst(body: str) -> int | None:
    m = re.search(r"limit_req\s+zone=corporatetraveldc_lr\s+burst=(\d+)", body)
    return int(m.group(1)) if m else None


class PiholeVhostRateLimit(unittest.TestCase):
    def setUp(self) -> None:
        self.text = re.sub(r"#[^\n]*", "", VHOST.read_text())
        self.locs = _locations(self.text)

    def test_static_folders_unlimited(self) -> None:
        key = next(k for k in self.locs if k.startswith("~") and "/admin/" in k)
        for folder in ("img", "scripts", "style", "vendor"):
            self.assertIn(folder, key)
        self.assertNotIn("limit_req", self.locs[key])
        self.assertIn("proxy_pass         http://127.0.0.1:8091;", self.locs[key])

    def test_login_small_burst(self) -> None:
        b = _burst(self.locs["/api/auth"])
        self.assertIsNotNone(b)
        self.assertLessEqual(b, 10)

    def test_rest_limited_but_fits_a_dashboard(self) -> None:
        b = _burst(self.locs["/"])
        self.assertIsNotNone(b)
        self.assertGreaterEqual(b, 60)
        self.assertLessEqual(b, 200)

    def test_every_location_proxies_to_ftl_only(self) -> None:
        for key, body in self.locs.items():
            if key in ("= /admin/ctdc/per-device-block.js", "= /admin/ctdc/device-labels.json"):
                self.assertNotIn("proxy_pass", body)   # 2026-12-28: fixed files nginx serves itself
                continue
            if key == "= /ctdc-pihole-session":       # 2026-12-28: internal session check, FTL /api/auth only
                self.assertEqual(re.findall(r"proxy_pass\s+(\S+);", body), ["http://127.0.0.1:8091/api/auth"])
                continue
            self.assertEqual(re.findall(r"proxy_pass\s+(\S+);", body), ["http://127.0.0.1:8091"], key)


if __name__ == "__main__":
    unittest.main()
