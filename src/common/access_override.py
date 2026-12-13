"""common.access_override -- signed PRESENCE LOCK and ACCOUNT BLOCK (operator 2026-12-13).

Why: the gateway's operator dead-man (common.agent_gateway.operator_seen_ok) is reset by evidence that the operator is
present. A rogue actor holding a login could produce that evidence, and a rogue account could log in again or
re-register a key to undo a deactivation. These two switches cannot be undone that way:

  PRESENCE LOCK   (target "*")    every agent-gateway refresh, call and new link is refused, whatever the presence
                                  evidence, until a signed UNLOCK. Connections are kept (refuse, never revoke).
  ACCOUNT BLOCK   (target account) that account cannot link or relink a connector, refresh, call, be reactivated by
                                  the liveness switch, have its signer reactivated or re-keyed, or have any approval or
                                  board signature accepted; its logins never count as presence. Holds across a new
                                  login or a re-registered key until a signed UNBLOCK.

Orders are signed JSON files, exactly like kill orders (scripts/kill-order.sh) but in their own drop box and their
own signature namespace: scripts/override-order.sh issue lock|unlock|block|unblock [account] "<reason>". The root-run
liveness switch (scripts/team-liveness.sh) moves each drop into a root-only staging tree, verifies it, applies the
quorum and writes the decided state to STATE_FILE (root-owned 0644 in a root-owned 0755 directory). Everything that
enforces a lock or block only READS that file.

Validity of one order: canonical JSON with action/issuer/target/reason/ts; signature verifies against the issuer's
registered board key in NAMESPACE; issuer has an active signer, is not inert, not blocked, not the target; ts within
ORDER_MAX_AGE and not in the future; a block never targets the operator (root of trust) or root.
Quorum (the kill-order rule): ONE admin issuer, or QUORUM_NON_ADMIN (2) distinct non-admin issuers; a block or
unblock whose TARGET is an admin needs QUORUM_FOR_ADMIN (2) distinct issuers of any role. The same rule applies to
lifting: an unblock or unlock needs the same quorum, from orders signed AFTER the block or lock took effect.

This module imports only the standard library and common.board_sign, so the root-installed copy can run it.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path

NAMESPACE = "corporatetraveldc-override"   # board_sign.OVERRIDE_NAMESPACE
ACTIONS = ("lock", "unlock", "block", "unblock")
LOCK_TARGET = "*"
OPERATOR = os.environ.get("CTDC_OPERATOR_ACCOUNT", "corporatetraveldc")
STATE_FILE = Path(os.environ.get("ACCESS_OVERRIDE_STATE",
                                 "/var/lib/corporatetraveldc/team-liveness/access-overrides.json"))
ORDER_MAX_AGE = int(os.environ.get("ACCESS_OVERRIDE_ORDER_MAX_AGE", str(7 * 86400)))
QUORUM_NON_ADMIN = int(os.environ.get("QUORUM_NON_ADMIN", "2"))
QUORUM_FOR_ADMIN = int(os.environ.get("QUORUM_FOR_ADMIN", "2"))
MAX_BYTES = 65536
MAX_FILES = 50
_NAME = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


class OverrideError(ValueError):
    pass


# ------------------------------------------------------------------------------------------------ reading (enforcement)

_CACHE: dict = {"key": None, "state": None}


def empty_state() -> dict:
    return {"version": 1, "updated": None, "lock": None, "blocked": {}}


def load_state(path: Path | None = None) -> dict:
    """The decided state. A missing file means nothing is locked or blocked (a fresh install). A symlink or an
    unreadable or corrupt file fails CLOSED: treated as a lock, because only a tampered file looks like that."""
    p = Path(path or STATE_FILE)
    if p.is_symlink():
        return {**empty_state(), "lock": {"since": None, "issuers": [], "reason": "override state is a symlink"}}
    try:
        st = p.stat()
    except FileNotFoundError:
        return empty_state()
    except OSError as e:
        return {**empty_state(), "lock": {"since": None, "issuers": [], "reason": f"override state unreadable ({e})"}}
    key = (str(p), st.st_mtime_ns, st.st_size)
    if _CACHE["key"] == key:
        return _CACHE["state"]
    try:
        d = json.loads(p.read_text())
        if not isinstance(d, dict) or not isinstance(d.get("blocked", {}), dict):
            raise OverrideError("bad shape")
        state = {**empty_state(), **d}
    except (OSError, ValueError, OverrideError) as e:
        state = {**empty_state(), "lock": {"since": None, "issuers": [], "reason": f"override state unreadable ({e})"}}
    _CACHE.update(key=key, state=state)
    return state


def locked(state: dict | None = None) -> dict | None:
    """The active presence lock, or None."""
    return (state if state is not None else load_state()).get("lock") or None


def blocked(account: str, state: dict | None = None) -> dict | None:
    """The active block on `account`, or None."""
    if not account:
        return None
    return ((state if state is not None else load_state()).get("blocked") or {}).get(account) or None


# ------------------------------------------------------------------------------------------------ orders

def canonical(doc: dict) -> bytes:
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()


def make_order(action: str, issuer: str, target: str, reason: str, ts: int) -> dict:
    doc = {"action": action, "issuer": issuer, "reason": (reason or "")[:500], "target": target, "ts": int(ts)}
    if parse_order(canonical(doc)) is None:
        raise OverrideError("invalid order")
    return doc


def parse_order(raw: bytes) -> dict | None:
    """The order if its bytes are exactly the canonical form of a well-formed order, else None."""
    try:
        d = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(d, dict) or set(d) != {"action", "issuer", "reason", "target", "ts"}:
        return None
    if d["action"] not in ACTIONS or not isinstance(d["ts"], int) or not isinstance(d["reason"], str):
        return None
    if not isinstance(d["issuer"], str) or not _NAME.fullmatch(d["issuer"]):
        return None
    if d["action"] in ("lock", "unlock"):
        if d["target"] != LOCK_TARGET:
            return None
    elif not isinstance(d["target"], str) or not _NAME.fullmatch(d["target"]):
        return None
    if canonical(d) != raw.strip():
        return None
    return d


def order_problem(doc: dict, now: float, issuer: dict | None, sig_ok: bool, state: dict) -> str | None:
    """Why this order is invalid, or None. `issuer` = {"state": active|inactive|none|unavailable, "role", "inert"}."""
    if doc["issuer"] == doc["target"]:
        return "issuer is the target"
    if doc["action"] in ("block", "unblock") and doc["target"] in (OPERATOR, "root"):
        return "the operator (root of trust) and root are never a block target"
    if not (doc["ts"] <= now + 300 and now - doc["ts"] <= ORDER_MAX_AGE):
        return "timestamp stale or in the future"
    if not issuer or issuer.get("state") != "active":
        return f"issuer {doc['issuer']} has no active signer"
    if issuer.get("inert"):
        return f"issuer {doc['issuer']} is inert"
    if blocked(doc["issuer"], state):
        return f"issuer {doc['issuer']} is blocked"
    if not sig_ok:
        return "signature does not verify"
    return None


def quorum_met(issuer_roles: dict[str, str], target_role: str | None) -> bool:
    """issuer_roles: distinct issuer -> role. The kill-order rule."""
    admins = sum(1 for r in issuer_roles.values() if r == "admin")
    others = len(issuer_roles) - admins
    if target_role == "admin":
        return admins + others >= QUORUM_FOR_ADMIN
    return admins >= 1 or others >= QUORUM_NON_ADMIN


def decide(state: dict, orders: list[dict], target_roles: dict[str, str], now: float) -> tuple[dict, list[dict]]:
    """Apply VALID orders (each {"doc", "role", "name"}) to `state`. Returns (new_state, results) where each result is
    {"name", "outcome": executed|pending|superseded, "why"} and transitions are listed as outcome "transition".
    An order counts only toward the action that would CHANGE the current state, and an unblock/unlock only when it was
    signed after the block/lock took effect."""
    new = json.loads(json.dumps(state))
    new.setdefault("blocked", {})
    results: list[dict] = []
    by_target: dict[str, list[dict]] = {}
    for o in orders:
        by_target.setdefault(o["doc"]["target"], []).append(o)
    for target, group in sorted(by_target.items()):
        is_lock = target == LOCK_TARGET
        current = new.get("lock") if is_lock else new["blocked"].get(target)
        want = ("unlock" if current else "lock") if is_lock else ("unblock" if current else "block")
        since = (current or {}).get("since") or 0
        votes: dict[str, str] = {}
        counted = []
        for o in sorted(group, key=lambda o: o["doc"]["ts"]):
            d = o["doc"]
            if d["action"] != want:
                results.append({"name": o["name"], "outcome": "superseded",
                                "why": f"{d['action']} does not change the current state"})
                continue
            if want in ("unlock", "unblock") and d["ts"] <= since:
                results.append({"name": o["name"], "outcome": "superseded",
                                "why": f"signed before the {'lock' if is_lock else 'block'} took effect"})
                continue
            votes.setdefault(d["issuer"], o["role"])
            counted.append(o)
        if not counted:
            continue
        if quorum_met(votes, None if is_lock else target_roles.get(target)):
            entry = {"since": int(now), "issuers": sorted(votes), "reason": counted[0]["doc"]["reason"]}
            if want == "lock":
                new["lock"] = entry
            elif want == "unlock":
                new["lock"] = None
            elif want == "block":
                new["blocked"][target] = entry
            else:
                new["blocked"].pop(target, None)
            results.append({"name": "", "outcome": "transition", "target": target, "action": want,
                            "issuers": sorted(votes), "why": counted[0]["doc"]["reason"]})
            results.extend({"name": o["name"], "outcome": "executed", "why": want} for o in counted)
        else:
            results.extend({"name": o["name"], "outcome": "pending",
                            "why": f"{want}: {len(votes)} issuer(s), quorum not met"} for o in counted)
    new["updated"] = int(now)
    return new, results


# ------------------------------------------------------------------------------------------------ root processing

def write_state(state: dict, path: Path | None = None) -> None:
    p = Path(path or STATE_FILE)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.chmod(tmp, 0o644)
    os.replace(tmp, p)


def _verify(pub: str, sig_path: Path, msg: bytes, issuer: str) -> bool:
    import base64
    from common import board_sign as bs
    try:
        armored = sig_path.read_text()
        return bool(bs.verify(pub, base64.b64encode(armored.encode()).decode(), msg, issuer, namespace=NAMESPACE))
    except Exception:  # noqa: BLE001 -- any failure is "does not verify"
        return False


def _with(base: Path, ext: str) -> Path:
    """base + ext. Never Path.with_suffix: order names are <issuer>.<ts>, so the ts would be taken for a suffix."""
    return base.parent / (base.name + ext)


def _stem(f: Path) -> Path:
    return f.parent / f.name[: -len(".json")]


def process(drop: Path, root: Path, state_file: Path, signer, inert_dir: Path, now: float | None = None,
            mutate: bool = True, owner_ok=None, verify=_verify) -> dict:
    """One root pass. drop: the group-writable drop box (<issuer>.<ts>.json + .sig). root: root-only tree holding
    staging/ (orders awaiting quorum) and archive/{executed,rejected,superseded}/. signer(name) -> {"state", "role",
    "pubkey"} or None. Returns {"state", "results", "transitions"}. With mutate=False nothing moves or is written."""
    now = time.time() if now is None else now
    state = load_state(state_file) if Path(state_file).exists() else empty_state()
    staging = root / "staging"
    results: list[dict] = []

    def archive(kind: str, base: Path, why: str = "") -> None:
        if not mutate:
            return
        d = root / "archive" / kind
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        for ext in (".json", ".sig"):
            f = _with(base, ext)
            if f.is_symlink():
                f.unlink()
            elif f.exists():
                shutil.move(str(f), str(d / f.name))
        if why:
            (d / (base.name + ".why")).write_text(f"{int(now)} {why}\n")

    if mutate:
        staging.mkdir(parents=True, exist_ok=True, mode=0o700)
        n = 0
        for f in sorted(Path(drop).glob("*.json")) if Path(drop).is_dir() else []:
            base = _stem(f)
            sig = _with(base, ".sig")
            n += 1
            if n > MAX_FILES:
                why = f"per-run cap of {MAX_FILES} orders exceeded"
            elif f.is_symlink() or not f.is_file() or sig.is_symlink() or not sig.is_file():
                why = "symlink, non-regular file or no signature file"
            elif f.stat().st_size > MAX_BYTES or sig.stat().st_size > MAX_BYTES:
                why = f"file larger than {MAX_BYTES} bytes"
            elif owner_ok is not None and not (owner_ok(f) and owner_ok(sig)):
                why = "file not owned by a team member"
            else:
                shutil.move(str(f), str(staging / f.name))
                shutil.move(str(sig), str(staging / sig.name))
                continue
            results.append({"name": base.name, "outcome": "rejected", "why": why})
            archive("rejected", base, why)
        pool = staging
    else:
        pool = Path(drop)

    valid = []
    for f in sorted(pool.glob("*.json")) if pool.is_dir() else []:
        base = _stem(f)
        if f.is_symlink() or not f.is_file():
            continue
        raw = f.read_bytes()
        doc = parse_order(raw)
        why = None
        if doc is None:
            why = "unparseable or not canonical"
        elif not base.name.startswith(doc["issuer"] + "."):
            why = "file name does not match issuer"
        else:
            info = signer(doc["issuer"])
            if info and info.get("state") == "unavailable":
                results.append({"name": base.name, "outcome": "pending", "why": "signer registry unavailable"})
                continue
            info = dict(info or {})
            info["inert"] = (Path(inert_dir) / doc["issuer"]).exists()
            sig = _with(base, ".sig")
            ok = bool(info.get("pubkey")) and sig.is_file() and verify(info["pubkey"], sig, raw, doc["issuer"])
            why = order_problem(doc, now, info, ok, state)
            if why is None:
                valid.append({"doc": doc, "role": info.get("role") or "member", "name": base.name})
                continue
        results.append({"name": base.name, "outcome": "rejected", "why": why})
        archive("rejected", base, why)

    targets = {o["doc"]["target"] for o in valid if o["doc"]["target"] != LOCK_TARGET}
    roles = {t: ((signer(t) or {}).get("role") or "member") for t in targets}
    new, res = decide(state, valid, roles, now)
    results.extend(res)
    for r in res:
        if r["outcome"] in ("executed", "superseded") and r.get("name"):
            archive(r["outcome"], pool / r["name"], r.get("why", ""))
    if mutate:
        write_state(new, state_file)
    return {"state": new, "results": results, "transitions": [r for r in res if r["outcome"] == "transition"]}


def summary(state: dict | None = None) -> dict:
    s = state if state is not None else load_state()
    lk = s.get("lock")
    return {"lock": bool(lk), "lock_since": (lk or {}).get("since"), "blocked": sorted((s.get("blocked") or {}).keys())}
