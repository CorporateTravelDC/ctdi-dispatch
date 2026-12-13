"""scripts/approve.sh approval cards (2026-12-13): the plain-language text must match what approving does.
The connector-hold card said "hold (freeze) ... stops working until thawed", the opposite of a hold
(common.agent_gateway.on_approval_resolved keeps the link open); the gateway-thaw card said agents could call tools
again, but kill-all also revoked every connection and disabled every connector."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _show(kind, command):
    src = (ROOT / "scripts/approve.sh").read_text()
    start = src.index("req_py() {")
    body = src[src.index("<<'PYEOF'\n", start) + len("<<'PYEOF'\n"):src.index("\nPYEOF", start)]
    now = time.time()
    r = {"id": "test-approval", "kind": kind, "status": "pending", "requester": "operator-cli",
         "command_pattern": f"{kind}-test", "command": json.dumps(command), "created_at": now, "expires_at": now + 1800}
    out = subprocess.run([sys.executable, "-", "show"], input=body, capture_output=True, text=True, timeout=60,
                         env=dict(os.environ, REQ_JSON=json.dumps(r)))
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_connector_hold_card_says_the_link_is_kept_open():
    t = _show("connector-hold", {"type": "connector-hold", "connector": "testslug", "account": "ctdc-agent-test",
                                 "connection": "cx_test", "hold_until": 1_800_000_000})
    assert "keep our side of its link open" in t and "2027-01-15" in t
    assert "freeze" not in t.lower() and "stops working" not in t
    assert "APPROVE: the session is held" in t and "DENY: no hold" in t


def test_gateway_thaw_card_says_connectors_stay_disabled():
    t = _show("gateway-thaw", {"type": "gateway-thaw", "ts": 1})
    assert "every connector stays disabled" in t and "re-link" in t
    assert "agents can call tools again" not in t
