"""2026-11-28: the device-access firewall's receipts. The gate copies a signed device-access approval to
STATE_DIR/receipts; the root firewall (config/device-access) re-verifies it alone with ssh-keygen against its own
pinned approval signers. End to end against the real governance code, with throwaway keys made in tmp_path."""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

from common import governance as gov

from tests.scripts.test_device_access_signed import _sign, g, signer  # noqa: F401  (the fixture and the real-signing helpers)

ROOT = Path(__file__).resolve().parents[2]

DA = importlib.util.spec_from_file_location("da_signed", ROOT / "config/device-access/device_access.py")
da = importlib.util.module_from_spec(DA); DA.loader.exec_module(da)


def _fw_conf(tmp_path):
    return da.parse_conf(f"STATE_DIR={tmp_path}/access\nSIGNERS={tmp_path}/signers\nLEDGER={tmp_path}/ledger.json\n")


def test_the_root_firewall_rebuilds_the_signed_bytes_exactly():
    row = {"id": "appr_x", "kind": "device-access", "requester": "operator:me", "expires_at": 1764300000.7,
           "command": '{"host":"asus","type":"device-access","what":"unlock"}', "command_pattern": "device-access-unlock-asus",
           "reasoning": "device access: unlock asus"}
    assert da._canonical(row) == gov.approval_canonical(row, "allow")
    assert da.APPROVAL_NAMESPACE == gov.NAMESPACE_APPROVAL


def test_a_signed_unlock_leaves_a_receipt_the_root_firewall_verifies_alone(signer, tmp_path):
    since = time.time() - 60
    a = g.access_request("unlock", "asus")
    _sign(signer, a)
    assert g.access_signed("unlock", "asus", since) == a
    rec = tmp_path / "access/receipts/unlock-asus"
    assert rec.exists() and oct(rec.stat().st_mode & 0o777) == "0o600"
    lines = g.approval_signers_lines()
    assert len(lines) == 1 and lines[0].startswith('op namespaces="corporatetraveldc-approval" ssh-ed25519 ')
    c = _fw_conf(tmp_path)
    assert da.receipt_ok(c, "unlock", "asus", since) == ""                       # no signers pinned: nothing counts
    (tmp_path / "signers").write_text(lines[0] + "\n")
    assert da.receipt_ok(c, "unlock", "asus", since) == a                        # real ssh-keygen verify, root-side
    assert da.receipt_ok(c, "unlock", "phone", since) == ""                      # another host
    assert da.receipt_ok(c, "unlock", "asus", time.time() + 3600) == ""          # made before the lock
    import json
    forged = json.loads(rec.read_text()); forged["command_pattern"] = "device-access-unlock-asus"
    forged["reasoning"] = "edited"                                                # any edit breaks the signature
    rec.write_text(json.dumps(forged))
    assert da.receipt_ok(c, "unlock", "asus", since) == ""


def test_no_gate_query_compares_a_boolean_column_to_an_integer():
    """2026-11-28: `WHERE active = 1` passed here (SQLite) and failed on the live PostgreSQL (boolean = integer)."""
    import re
    for f in ("scripts/device-release-gate.py", "scripts/captive-release-gate.py"):
        src = (ROOT / f).read_text()
        assert not re.search(r"\bactive\s*=\s*[01]\b", src), f


def test_signers_lines_skip_an_inactive_signer(signer):
    assert len(g.approval_signers_lines()) == 1
    gov.approval_signer_set_active("op", False)
    assert g.approval_signers_lines() == []
