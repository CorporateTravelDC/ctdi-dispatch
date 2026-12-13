"""Signed presence lock / account block orders end to end (operator 2026-12-13): scripts/override-order.sh signs with
real ed25519 keys, scripts/team-liveness.sh (LIVENESS_FAKE_ROOT) verifies, applies the kill-order quorum, writes the
decided state and acts on it; scripts/board-signer-ctl.sh refuses to re-activate a blocked account. Also: operator
presence from proof (signed approval, presence mark, login records incl. mosh wtmp) under both login policies."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import time
import unittest

from tests.scripts.test_team_liveness import DAY, NOW, FakeRoot

REPO = pathlib.Path(__file__).resolve().parents[2]
OVR = REPO / "scripts" / "override-order.sh"
CTL = REPO / "scripts" / "board-signer-ctl.sh"


class Overrides(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.fr = FakeRoot(self._tmp.name)
        self.state_dir = self.fr.root / "var/lib/corporatetraveldc/team-liveness"
        self.drop = self.state_dir / "override-orders"
        self.drop.mkdir(parents=True)
        self.state = self.state_dir / "access-overrides.json"
        self.fr.account("bot1", "ctdc-agents").creds("bot1", NOW + 20 * 3600, NOW + 300 * DAY)

    def tearDown(self):
        self._tmp.cleanup()

    def issuer(self, name, role):
        self.fr.signer(name, "active", role, "human")
        self.fr.keypair(name)
        return self

    def issue(self, issuer, *args):
        env = dict(os.environ, OVERRIDE_ORDERS_DIR=str(self.drop), OVERRIDE_ORDER_ISSUER=issuer,
                   OVERRIDE_ORDER_KEY=str(self.fr.root / "keys" / issuer))
        p = subprocess.run(["bash", str(OVR), "issue", *args], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def run_switch(self, *extra):
        return self.fr.run("--execute", "--i-am-the-operator", *extra)

    def decided(self):
        return json.loads(self.state.read_text()) if self.state.exists() else {}

    def test_one_admin_blocks_an_agent_which_goes_inert_and_cannot_be_reactivated(self):
        self.issuer("adm1", "admin")
        self.issue("adm1", "block", "bot1", "rogue agent")
        rc, out = self.run_switch()
        self.assertIn("bot1", self.decided()["blocked"], out)
        self.assertIn("ACCESS OVERRIDE: block bot1", out)
        self.assertIn("usermod -L bot1", self.fr.actions())
        self.assertIn("account block", out)
        # a fresh login / fresh credentials change nothing: still blocked, still inert
        self.fr.creds("bot1", NOW + 23 * 3600, NOW + 300 * DAY)
        rc, out = self.fr.run("--reactivate", "bot1", "--i-am-the-operator")
        self.assertEqual(rc, 6, out)
        self.assertIn("signed account block", out)

    def test_one_non_admin_cannot_block_alone_two_can(self):
        self.issuer("ops1", "member").issuer("ops2", "member")
        self.issue("ops1", "block", "bot1", "rogue agent")
        rc, out = self.run_switch()
        self.assertEqual(self.decided().get("blocked", {}), {}, out)
        self.assertIn("pending", out)
        self.issue("ops2", "block", "bot1", "rogue agent")
        rc, out = self.run_switch()
        self.assertIn("bot1", self.decided()["blocked"], out)

    def test_a_lock_survives_a_fresh_login_and_lifts_only_with_a_signed_unlock(self):
        self.issuer("adm1", "admin")
        self.issue("adm1", "lock", "compromise suspected")
        self.run_switch()
        self.assertTrue(self.decided()["lock"])
        self.fr.last_login("corporatetraveldc", int(time.time()))       # the operator logs in again
        (self.state_dir / "lastlogin").mkdir(exist_ok=True)
        (self.state_dir / "lastlogin" / "corporatetraveldc").write_text(str(int(time.time())))
        self.run_switch()
        self.assertTrue(self.decided()["lock"])
        time.sleep(1.1)                                                   # an unlock must be signed after the lock
        self.issue("adm1", "unlock", "investigated")
        rc, out = self.run_switch()
        self.assertIsNone(self.decided()["lock"], out)

    def test_an_order_signed_with_the_wrong_key_is_rejected(self):
        self.issuer("adm1", "admin").issuer("adm2", "admin")
        env = dict(os.environ, OVERRIDE_ORDERS_DIR=str(self.drop), OVERRIDE_ORDER_ISSUER="adm1",
                   OVERRIDE_ORDER_KEY=str(self.fr.root / "keys" / "adm2"))
        subprocess.run(["bash", str(OVR), "issue", "block", "bot1", "forged"], env=env, check=True,
                       capture_output=True, text=True, timeout=60)
        rc, out = self.run_switch()
        self.assertEqual(self.decided().get("blocked", {}), {})
        self.assertIn("signature does not verify", out)

    def test_signer_tool_refuses_to_reactivate_or_rekey_a_blocked_account(self):
        self.state.write_text(json.dumps({"version": 1, "lock": None,
                                          "blocked": {"bot1": {"since": NOW, "issuers": ["adm1"], "reason": "r"}}}))
        env = dict(os.environ, ACCESS_OVERRIDE_STATE=str(self.state))
        for cmd in (["activate", "bot1"], ["register", "bot1", "/dev/null"]):
            p = subprocess.run(["bash", str(CTL), *cmd], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 77, p.stdout + p.stderr)
            self.assertIn("signed account block", p.stderr)


class Presence(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.fr = FakeRoot(self._tmp.name)
        self.state_dir = self.fr.root / "var/lib/corporatetraveldc/team-liveness"
        self.state_dir.mkdir(parents=True)
        (self.fr.root / "presence").mkdir()
        (self.fr.root / "wtmp").mkdir()
        (self.fr.root / "etc").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def seen(self, *, approvals=0, login_wtmp=None, strict=False):
        (self.fr.root / "presence" / "approvals").write_text(str(approvals))
        if login_wtmp:
            iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(login_wtmp))
            (self.fr.root / "wtmp" / "corporatetraveldc").write_text(
                f"corporatetraveldc pts/7        mosh [3345148]   {iso}   still logged in\n")
        if strict:
            (self.fr.root / "etc" / "presence.json").write_text(json.dumps({"login_counts_as_presence": False}))
        rc, out = self.fr.run("--execute", "--i-am-the-operator", env={"LIVENESS_FAKE_PRESENCE": "1"})
        f = self.state_dir / "operator-last-login"
        return (int(f.read_text().split()[0]) if f.exists() else 0), out

    def test_a_signed_approval_counts_as_presence(self):
        t = NOW - 2 * DAY
        got, out = self.seen(approvals=t)
        self.assertEqual(got, t, out)
        self.assertEqual(json.loads((self.state_dir / "operator-presence.json").read_text())["source"], "signed_approval")

    def test_a_mosh_session_counts_when_logins_count(self):
        got, out = self.seen(approvals=NOW - 9 * DAY, login_wtmp=NOW - 3600)
        self.assertEqual(got, NOW - 3600, out)

    def test_a_login_cannot_reset_the_deadman_when_logins_do_not_count(self):
        got, out = self.seen(approvals=NOW - 9 * DAY, login_wtmp=NOW - 3600, strict=True)
        self.assertEqual(got, NOW - 9 * DAY, out)
        self.assertFalse(json.loads((self.state_dir / "operator-presence.json").read_text())["login_counts_as_presence"])


if __name__ == "__main__":
    unittest.main()
