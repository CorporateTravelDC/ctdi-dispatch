"""common.slice_overcap -- over-cap work in an agent permission slice needs a human's GPG-signed approval
(2026-12-31, operator: "anything over 50 or anything more than 10 an hour must be signed by a GPG-signed approval,
either for myself or on the public version, from a human account for pihole or other similar permissions slice work").

A slice is one set of scoped agent actions (Pi-hole is the first). SLICE_CAPS gives each slice a daily and an hourly
cap on changes, counted across every account. A change over a cap is NOT refused: it is stored as
'awaiting-approval' in the actor's OPEN batch, and the operator is told (push and email) once per batch. A human
then runs `scripts/slice-approve.sh sign BATCH`, which:
  1. seals the batch (later changes open a new batch) and creates one approval, kind slice-overcap, whose text
     lists every change in it, exactly;
  2. makes a detached GPG signature over that text with a HUMAN key: the deployment's pinned owner key
     (security/signing.env, the operator here) or a key listed in security/slice-approvers.conf for an active human
     board signer (the public version's other humans). An agent key never counts;
  3. signs the approval with the human's SSH approver key (approve.sh), like every approval.
Only when the approval is allowed AND the GPG signature verified are the batch's changes released to the slice's
applier, which checks the GPG signature again itself before it applies them. A denied or expired approval refuses
them. Nothing here changes Pi-hole or any other system.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

from common import db

SLICE_CAPS = {"pihole": {"day": 50, "hour": 10}}      # changes, all accounts together (operator 2026-12-31)
APPROVAL_KIND = "slice-overcap"
_ROOT = Path(__file__).resolve().parents[2]
APPROVERS_CONF = _ROOT / "security" / "slice-approvers.conf"   # `account FPR40` lines; key in slice-approvers/<account>.asc
APPROVERS_DIR = _ROOT / "security" / "slice-approvers"
BATCH_RE = re.compile(r"spb_[0-9a-f]{16}")

_DDL = """CREATE TABLE IF NOT EXISTS slice_batches (
    id TEXT PRIMARY KEY, slice TEXT NOT NULL, actor TEXT NOT NULL, created_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open', approval_id TEXT NOT NULL DEFAULT '', command TEXT NOT NULL DEFAULT '',
    gpg_signature TEXT NOT NULL DEFAULT '', gpg_fpr TEXT NOT NULL DEFAULT '', gpg_account TEXT NOT NULL DEFAULT '',
    gpg_verified_at TEXT, sealed_at TEXT, resolved_at TEXT)"""
COLS = ("id", "slice", "actor", "created_at", "state", "approval_id", "command", "gpg_signature", "gpg_fpr",
        "gpg_account", "gpg_verified_at", "sealed_at", "resolved_at")


class OverCapError(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _ddl(c) -> None:
    from common import db_backend
    if db_backend.backend() != "postgres":   # Postgres: pg_schema/0115_slice_batches.sql
        c.execute(_DDL)


def _row(r) -> dict:
    return {k: r[k] for k in COLS}


def over_cap(slice_: str, day_count: int, hour_count: int) -> str:
    """'' when one more change fits both caps, else which cap it passes."""
    caps = SLICE_CAPS[slice_]
    if day_count >= caps["day"]:
        return f"over the daily cap ({day_count} of {caps['day']} changes today, UTC)"
    if hour_count >= caps["hour"]:
        return f"over the hourly cap ({hour_count} of {caps['hour']} changes in the last hour)"
    return ""


def open_batch(c, slice_: str, actor: str) -> tuple[str, bool]:
    """(batch id, new?) -- the actor's open batch in this slice, created when there is none. C is the caller's
    connection, so the change and its batch are stored together."""
    _ddl(c)
    r = c.execute("SELECT id FROM slice_batches WHERE slice = ? AND actor = ? AND state = 'open' "
                  "ORDER BY created_at ASC LIMIT 1", (slice_, actor)).fetchone()
    if r:
        return r["id"], False
    bid = "spb_" + secrets.token_hex(8)
    c.execute("INSERT INTO slice_batches (id, slice, actor, created_at, state) VALUES (?, ?, ?, ?, 'open')",
              (bid, slice_, actor, _now()))
    return bid, True


def get(bid: str) -> dict | None:
    with db.conn() as c:
        _ddl(c)
        r = c.execute(f"SELECT {','.join(COLS)} FROM slice_batches WHERE id = ?", (bid,)).fetchone()
    return _row(r) if r else None


def listing(slice_: str | None = None, states=("open", "sealed")) -> list[dict]:
    with db.conn() as c:
        _ddl(c)
        q = f"SELECT {','.join(COLS)} FROM slice_batches WHERE state IN ({','.join('?' * len(states))})"
        args = list(states)
        if slice_:
            q += " AND slice = ?"
            args.append(slice_)
        rows = c.execute(q + " ORDER BY created_at ASC LIMIT 200", tuple(args)).fetchall()
    return [_row(r) for r in rows]


def lines_for(bid: str) -> list[str]:
    """The batch's held changes, one line each, from its own slice's module (a new slice adds itself here)."""
    b = get(bid) or {}
    if b.get("slice") == "pihole":
        from common import pihole_requests
        return pihole_requests.batch_lines(bid)
    return []


def batch_text(batch: dict, lines: list[str]) -> str:
    """The exact text the human GPG-signs and SSH-approves. LINES: one per change, from the slice."""
    body = "\n".join(lines)
    return (f"slice-overcap {batch['slice']} batch {batch['id']} actor {batch['actor']} changes {len(lines)}\n"
            f"{body}\nsha256 {hashlib.sha256(body.encode()).hexdigest()}\n")


def seal(bid: str, lines: list[str], requester: str) -> dict:
    """Seal an open batch and create its approval. LINES come from the slice (pihole_requests.batch_lines).
    Rerun-safe: a sealed batch returns its existing approval."""
    from common import governance
    b = get(bid)
    if b is None:
        raise OverCapError("no such batch", 404)
    if b["state"] == "sealed":
        return b
    if b["state"] != "open":
        raise OverCapError(f"batch is {b['state']}", 409)
    if not lines:
        raise OverCapError("the batch holds no change", 409)
    text = batch_text(b, lines)
    res = governance.create_approval(f"slice-overcap-{b['slice']}-{bid}", text, kind=APPROVAL_KIND,
                                     requester=b["actor"], reasoning=f"sealed by {requester}",
                                     ttl_seconds=governance.approval_ttl(APPROVAL_KIND))
    aid = str(res["id"])
    with db.conn() as c:
        cur = c.execute("UPDATE slice_batches SET state = 'sealed', approval_id = ?, command = ?, sealed_at = ? "
                        "WHERE id = ? AND state = 'open'", (aid, text, _now(), bid))
        if (cur.rowcount or 0) != 1:
            raise OverCapError("batch changed while sealing; run it again", 409)
    governance.audit("slice.overcap.sealed", {"batch": bid, "slice": b["slice"], "changes": len(lines),
                                              "approval_id": aid, "by": requester})
    return get(bid)


# ----------------------------------------------------------------------------------------- GPG check --
def human_signer(account: str) -> bool:
    """An active HUMAN board signer (any role). Agent and service accounts never qualify."""
    try:
        r = db.board_signer_get(account)
    except Exception:  # noqa: BLE001
        return False
    return bool(r and r.get("active") and r.get("kind") == "human")


def approver_keys() -> list[tuple[str, str, Path]]:
    """[(account, FPR40, key file)] -- the pinned owner key first, then security/slice-approvers.conf."""
    from common import withheld
    out = []
    pin = withheld.pinned_fingerprint()
    if pin and withheld.TRUSTED_KEY.is_file():
        out.append(("owner", pin, withheld.TRUSTED_KEY))
    agent = ""
    try:
        for ln in withheld.SIGNING_ENV.read_text().splitlines():
            if ln.startswith("AGENT_SIGNING_KEY_FINGERPRINT="):
                agent = re.sub(r"[^A-Fa-f0-9]", "", ln.split("=", 1)[1]).upper()
    except OSError:
        pass
    if agent and out and out[0][1] == agent:            # the agent key is never a human approver
        out = []
    try:
        lines = APPROVERS_CONF.read_text().splitlines()
    except OSError:
        lines = []
    for ln in lines:
        p = ln.split("#", 1)[0].split()
        if (len(p) == 2 and p[0] != "owner" and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", p[0])
                and re.fullmatch(r"[0-9A-Fa-f]{40}", p[1]) and p[1].upper() != agent):
            f = APPROVERS_DIR / f"{p[0]}.asc"
            if f.is_file():
                out.append((p[0], p[1].upper(), f))
    return out


def gpg_verify(data: bytes, signature: str, key: Path) -> str:
    """gpg --verify in a throwaway keyring holding only KEY; gpg's status text ('' on any failure)."""
    with tempfile.TemporaryDirectory(prefix="slice-gpg-") as home:
        os.chmod(home, 0o700)
        env = {**os.environ, "GNUPGHOME": home}
        d, s = Path(home) / "text", Path(home) / "text.asc"
        d.write_bytes(data)
        s.write_text(signature)
        try:
            subprocess.run(["gpg", "--batch", "--quiet", "--import", str(key)], env=env, capture_output=True,
                           timeout=30, check=True)
            r = subprocess.run(["gpg", "--batch", "--status-fd", "1", "--verify", str(s), str(d)], env=env,
                               capture_output=True, text=True, timeout=30)
            return r.stdout if r.returncode == 0 else ""
        except Exception:  # noqa: BLE001
            return ""
        finally:
            subprocess.run(["gpgconf", "--kill", "all"], env=env, capture_output=True, timeout=10)


def verify_signature(text: str, signature: str, verify=None, keys=None) -> tuple[str, str]:
    """(account, fpr) of the human whose key made SIGNATURE over TEXT, else ('', '')."""
    from common import withheld
    for account, fpr, key in (keys if keys is not None else approver_keys()):
        if account != "owner" and not human_signer(account):
            continue
        sig_fpr, primary = withheld.parse_validsig((verify or gpg_verify)(text.encode(), signature or "", key))
        if fpr in (sig_fpr, primary):
            return account, fpr
    return "", ""


def attach_gpg(bid: str, signature: str, verify=None, keys=None) -> dict:
    """Record a human's detached GPG signature over the sealed batch's exact text. Raises on any mismatch."""
    from common import governance
    b = get(bid)
    if b is None or b["state"] != "sealed":
        raise OverCapError("no sealed batch with that id", 404)
    account, fpr = verify_signature(b["command"], signature, verify, keys)
    if not fpr:
        governance.audit("slice.overcap.gpg_refused", {"batch": bid})
        raise OverCapError("the GPG signature is not by a human approver key over this batch's exact text", 403)
    with db.conn() as c:
        c.execute("UPDATE slice_batches SET gpg_signature = ?, gpg_fpr = ?, gpg_account = ?, gpg_verified_at = ? "
                  "WHERE id = ? AND state = 'sealed'", (signature, fpr, account, _now(), bid))
    governance.audit("slice.overcap.gpg_verified", {"batch": bid, "fpr": fpr[-16:], "account": account})
    return get(bid)


def resolve(bid: str) -> str:
    """'approved' (approval allowed + GPG verified), 'refused' (denied or expired), else 'waiting'.
    Moves a sealed batch to approved or refused once; the slice then releases or refuses its changes."""
    from common import governance
    b = get(bid)
    if b is None:
        return "refused"
    if b["state"] in ("approved", "refused"):
        return b["state"]
    if b["state"] != "sealed":
        return "waiting"
    appr = governance.approval_view(b["approval_id"]) or {}
    st = appr.get("status") or ""
    if (st == "allowed" and b["gpg_verified_at"] and appr.get("kind") == APPROVAL_KIND
            and (appr.get("command") or "") == b["command"]):
        new = "approved"
    elif st in ("denied", "expired", "withdrawn") or not appr:
        new = "refused"
    else:
        return "waiting"
    with db.conn() as c:
        c.execute("UPDATE slice_batches SET state = ?, resolved_at = ? WHERE id = ? AND state = 'sealed'",
                  (new, _now(), bid))
    governance.audit(f"slice.overcap.{new}", {"batch": bid, "slice": b["slice"]})
    return new


def proof(bid: str) -> dict:
    """What the applier re-checks itself: the signed text and the detached signature."""
    b = get(bid) or {}
    return {"id": bid, "text": b.get("command", ""), "signature": b.get("gpg_signature", ""),
            "fpr": b.get("gpg_fpr", "")}


def notify_new(slice_: str, actor: str, bid: str, why: str) -> None:
    """Once per batch: a push and an email, like the sanctions feed exclusions."""
    try:
        from common import platform_sentinels as ps
        ps.push("slice_overcap", f"{actor}: {slice_} changes {why}. They wait in batch {bid} until a human signs it: "
                f"scripts/slice-approve.sh sign {bid}", title=f"{slice_} over cap: approval needed", priority=4,
                entity=slice_, email=True, detail={"batch": bid})
    except Exception:  # noqa: BLE001 -- the changes stay held; the listing shows the batch
        pass


def summary(b: dict) -> str:
    return json.dumps({k: b[k] for k in ("id", "slice", "actor", "state", "created_at", "approval_id")})
