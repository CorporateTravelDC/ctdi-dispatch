#!/usr/bin/env python3
"""config/pihole-actions/applier.py -- the root side of the scoped Pi-hole actions (2026-12-30, operator).

Runs as root from ctdc-pihole-actions.timer (every 2 minutes). It takes the pending requests from dispatch-web with
its own token (scope pihole.request.apply only, root-only file), checks each one again against the LIVE Pi-hole,
applies it or refuses it, and writes the outcome back. dispatch-web never touches Pi-hole; this never decides who
may ask (the token scopes do that).

Rules (refused, never bent):
  * no regex from agents; a wildcard never on a top-level domain, a public suffix or a shared hosting zone
  * allow.add: never a name on the DoH or threat-intelligence adlists (doh.txt, tif.txt), never over an operator
    deny, never over a country-block deny (that is embargo.exclude.add, which tells the operator)
  * deny.add: never a name that a device got an answer for in the last 30 days ("check what is already running
    first", operator 2026-12-30), never a protected name (protected.conf and the built-in list)
  * rule.remove: only a rule whose comment starts "agent " (an agent request added it); never an operator rule
  * client.label: tailnet and home addresses only; never over a label the operator set
  * at most 50 changes a UTC day and 10 an hour, every account together (the route counts too). Over a cap, only a
    change from a batch that a human signed is applied: this applier verifies the batch's detached GPG signature
    itself, against the human approver keys installed in $APPROVERS (apply.sh install copies them from the signed
    tree), and the change must be listed in the signed text (operator 2026-12-31)

Every Pi-hole change goes through the pihole command ($PIHOLE); the client label is the one direct gravity.db write
(Pi-hole has no command for it), followed by `pihole reloadlists`. Paths and the command come from the environment
so a rehearsal runs this same code on copies.

  applier.py run      take and apply the pending requests (the timer)
  applier.py status   the last run's counts
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ENV = {
    "PIHOLE": "/usr/local/sbin/pihole", "GRAVITY_DB": "/etc/pihole/gravity.db", "FTL_DB": "/etc/pihole/pihole-FTL.db",
    "TOKEN_FILE": "/etc/ctdc-pihole-actions/token", "PROTECTED": "/etc/ctdc-pihole-actions/protected.conf",
    "STATE": "/var/lib/ctdc-pihole-actions", "API": "http://127.0.0.1:8000", "DNS": "127.0.0.1",
    "EMBARGO_ALLOW": "/etc/ctdc-embargo/allow.conf", "EMBARGO_REFRESH": "corporatetraveldc-embargo-refresh.service",
    "DIG": "/usr/bin/dig", "SYSTEMCTL": "/usr/bin/systemctl", "IN_USE_DAYS": "30", "DAILY_CAP": "50",
    "HOUR_CAP": "10", "APPROVERS": "/etc/ctdc-pihole-actions/approvers", "GPG": "/usr/bin/gpg",
}
ANSWERED = (2, 3, 12, 13, 14, 17)
BLOCKED = (1, 4, 5, 6, 7, 8, 9, 10, 11, 15)
DOMAIN_RE = re.compile(r"(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
LABEL_RE = re.compile(r"[A-Za-z0-9_#:/., -]{1,40}")
GUARD_LISTS = ("/doh.txt", "/tif.txt")
# Never denied by an agent, whatever the request: the box's own reach and the operator's tools.
BUILTIN_PROTECTED = ("tailscale.com", "tailscale.io", "ts.net", "example.com", "github.com",
                     "githubusercontent.com", "anthropic.com", "claude.ai", "claude.com", "fedoraproject.org",
                     "pi-hole.net", "letsencrypt.org", "cloudflare.com", "apple.com", "icloud.com", "google.com",
                     "gstatic.com", "googleapis.com", "proton.me", "protonmail.com", "ntfy.sh")
CLIENT_NETS = tuple(ipaddress.ip_network(n) for n in ("100.64.0.0/10", "fd7a:115c:a1e0::/48", "10.x.x.x/8",
                                                       "172.x.x.x/12", "192.168.x.x/16"))
sys.path.insert(0, str(Path(__file__).resolve().parent))


def cfg() -> dict:
    return {k: os.environ.get(f"PHA_{k}", v) for k, v in ENV.items()}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def wild_rx(d: str) -> str:
    """Pi-hole's own wildcard form (as `pihole --wild` stores it)."""
    return r"(\.|^)" + d.replace(".", r"\.") + "$"


# ------------------------------------------------------------------------------------------------ API
def api(c: dict, method: str, path: str, body: dict | None = None, timeout: float = 20.0):
    tok = Path(c["TOKEN_FILE"]).read_text().strip()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(c["API"] + path, data=data, method=method)
    req.add_header("Authorization", f"Bearer {tok}")
    del tok
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}
    except (urllib.error.URLError, OSError, ValueError):
        return 0, {}


# ------------------------------------------------------------------------------------------------ Pi-hole state
def ro(db: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)


def rules(c: dict) -> list[tuple[int, str, str]]:
    """(type, domain, comment) for every enabled domainlist row: 0 allow, 1 deny, 2 allow regex, 3 deny regex."""
    with ro(c["GRAVITY_DB"]) as db:
        return [(int(t), d, cm or "") for t, d, cm in
                db.execute("SELECT type, domain, comment FROM domainlist WHERE enabled = 1")]


def matching(rs, d: str) -> list[tuple[int, str, str]]:
    out = []
    for t, dom, cm in rs:
        if t in (0, 1) and dom.lower() == d:
            out.append((t, dom, cm))
        elif t in (2, 3):
            try:
                if re.search(dom, d):
                    out.append((t, dom, cm))
            except re.error:
                pass
    return out


def on_guard_lists(c: dict, d: str, wild: bool) -> list[str]:
    q = ("SELECT DISTINCT a.address FROM gravity g JOIN adlist a ON a.id = g.adlist_id WHERE "
         + ("(g.domain = ? OR g.domain LIKE ?)" if wild else "g.domain = ?"))
    args = (d, "%." + d) if wild else (d,)
    with ro(c["GRAVITY_DB"]) as db:
        addrs = [r[0] for r in db.execute(q, args)]
    return sorted({a.rsplit("/", 1)[-1] for a in addrs if a.endswith(GUARD_LISTS)})


def adlist_hits(c: dict, d: str) -> list[str]:
    with ro(c["GRAVITY_DB"]) as db:
        addrs = [r[0] for r in db.execute("SELECT DISTINCT a.address FROM gravity g JOIN adlist a ON a.id = "
                                          "g.adlist_id WHERE g.domain = ?", (d,))]
    return sorted({a.rsplit("/", 1)[-1] for a in addrs})


def ftl_counts(c: dict, d: str, wild: bool, days: float) -> dict:
    since = time.time() - 86400 * days
    cond = "(lower(domain) = ? OR lower(domain) LIKE ?)" if wild else "lower(domain) = ?"
    args = (d, "%." + d) if wild else (d,)
    q = f"SELECT status, COUNT(*) FROM queries WHERE timestamp > ? AND {cond} GROUP BY status"
    out = {"answered": 0, "blocked": 0, "other": 0}
    with ro(c["FTL_DB"]) as db:
        for st, n in db.execute(q, (since, *args)):
            out["answered" if st in ANSWERED else "blocked" if st in BLOCKED else "other"] += int(n)
    return out


def live_answer(c: dict, d: str, runner=subprocess.run) -> str:
    try:
        r = runner([c["DIG"], "+short", "+time=2", "+tries=1", f"@{c['DNS']}", d, "A"], capture_output=True,
                   text=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    lines = [x.strip() for x in (r.stdout or "").splitlines() if x.strip()]
    if any(x in ("0.0.0.0", "::") for x in lines):
        return "blocked"
    return "answered" if lines else "no address"


def protected(c: dict) -> list[str]:
    extra = []
    p = Path(c["PROTECTED"])
    if p.is_file():
        extra = [ln.split("#")[0].strip().lower() for ln in p.read_text().splitlines() if ln.split("#")[0].strip()]
    return sorted(set(BUILTIN_PROTECTED) | set(extra))


def covers(parent: str, name: str) -> bool:
    return name == parent or name.endswith("." + parent)


def embargo_excluded(c: dict) -> set[str]:
    p = Path(c["EMBARGO_ALLOW"])
    if not p.is_file():
        return set()
    return {ln.split("#")[0].strip().lower() for ln in p.read_text().splitlines() if ln.split("#")[0].strip()}


def pihole(c: dict, args: list[str], runner=subprocess.run) -> bool:
    r = runner([c["PIHOLE"], *args], capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
    return r.returncode == 0


# ------------------------------------------------------------------------------------------------ the actions
def check_shape(req: dict) -> str | None:
    """Shape again (the route checked it first): None, or the refusal."""
    a, d, k = req.get("action"), req.get("domain") or "", req.get("kind") or "exact"
    if a == "client.label":
        try:
            ip = ipaddress.ip_address(req.get("client") or "")
        except ValueError:
            return "client: not an address"
        if not any(ip in n for n in CLIENT_NETS if n.version == ip.version):
            return "client: not a tailnet or home address"
        return None if LABEL_RE.fullmatch(req.get("label") or "") else "label: bad characters"
    if not DOMAIN_RE.fullmatch(d):
        return "domain: not a plain host name"
    if k not in ("exact", "wild"):
        return "kind: exact or wild only"
    if k == "wild" and a in ("allow.add", "deny.add"):
        from public_suffixes import wildcard_refusal
        why = wildcard_refusal(d)
        if why:
            return why
    return None


def comment_for(req: dict) -> str:
    actor = re.sub(r"[^A-Za-z0-9_.-]", "", req.get("actor") or "agent")[:40]
    return f"agent {actor} {req['id']} {now_iso()[:10]}"


def do_check(c: dict, req: dict, runner) -> tuple[str, str, dict]:
    d = req["domain"]
    rs = matching(rules(c), d)
    kinds = {0: "exact allow", 1: "exact deny", 2: "allow regex or wildcard", 3: "deny regex or wildcard"}
    det = {"answer_now": live_answer(c, d, runner), "rules": sorted({kinds[t] + (" (agent)" if cm.startswith("agent ")
           else " (country block)" if cm.startswith("embargo") else " (operator)") for t, _, cm in rs}),
           "adlists": adlist_hits(c, d), "last_24h": ftl_counts(c, d, False, 1)}
    return "applied", f"{d}: {det['answer_now']}", det


def do_allow(c: dict, req: dict, runner) -> tuple[str, str, dict]:
    d, wild = req["domain"], req["kind"] == "wild"
    guard = on_guard_lists(c, d, wild)
    if guard:
        return "refused", f"{d} is on the {', '.join(guard)} list: the operator decides", {"lists": guard}
    rs = rules(c)
    for t, dom, cm in matching(rs, d):
        if t in (1, 3) and cm.startswith("embargo"):
            return "refused", f"{d} is blocked by the country block: use embargo-exclude (it tells the operator)", {}
        if t in (1, 3) and not cm.startswith("agent "):
            return "refused", f"{d} has an operator deny rule: the operator decides", {}
    want = (2, wild_rx(d)) if wild else (0, d)
    if any((t, dom) == want for t, dom, _ in rs):
        return "applied", f"already allowed ({req['kind']})", {"changed": False}
    args = (["--allow-wild"] if wild else ["allow"]) + ["-q", "--comment", comment_for(req), d]
    if not pihole(c, args, runner):
        return "failed", "the pihole command failed", {}
    ok = any((t, dom) == want for t, dom, _ in rules(c))
    return ("applied", f"allowed {'*.' if wild else ''}{d}", {"changed": True}) if ok else \
        ("failed", "the rule is not in gravity.db after the command", {})


def do_deny(c: dict, req: dict, runner) -> tuple[str, str, dict]:
    d, wild = req["domain"], req["kind"] == "wild"
    for p in protected(c):
        if covers(p, d) or (wild and covers(d, p)):
            return "refused", f"{d} is protected ({p}): the operator decides", {}
    use = ftl_counts(c, d, wild, float(c["IN_USE_DAYS"]))
    if use["answered"]:
        return "refused", (f"{'*.' if wild else ''}{d} is in use: {use['answered']} answered queries in "
                           f"{c['IN_USE_DAYS']} days; the operator decides"), {"in_use": use}
    rs = rules(c)
    want = (3, wild_rx(d)) if wild else (1, d)
    if any((t, dom) == want for t, dom, _ in rs):
        return "applied", f"already denied ({req['kind']})", {"changed": False}
    args = (["--wild"] if wild else ["deny"]) + ["-q", "--comment", comment_for(req), d]
    if not pihole(c, args, runner):
        return "failed", "the pihole command failed", {}
    ok = any((t, dom) == want for t, dom, _ in rules(c))
    return ("applied", f"denied {'*.' if wild else ''}{d}", {"changed": True}) if ok else \
        ("failed", "the rule is not in gravity.db after the command", {})


def do_remove(c: dict, req: dict, runner) -> tuple[str, str, dict]:
    d, wild = req["domain"], req["kind"] == "wild"
    target = wild_rx(d) if wild else d
    rows = [(t, dom, cm) for t, dom, cm in rules(c) if dom == target and t in ((2, 3) if wild else (0, 1))]
    if not rows:
        return "refused", f"no {req['kind']} rule for {d}", {}
    if any(not cm.startswith("agent ") for _, _, cm in rows):
        return "refused", f"the {req['kind']} rule for {d} is not an agent rule: the operator decides", {}
    flag = {0: ["allow"], 1: ["deny"], 2: ["--allow-wild"], 3: ["--wild"]}
    for t, _, _ in rows:
        if not pihole(c, flag[t] + ["-d", d], runner):
            return "failed", "the pihole command failed", {}
    left = [1 for t, dom, _ in rules(c) if dom == target and t in ((2, 3) if wild else (0, 1))]
    return ("applied", f"removed the {req['kind']} rule for {d}", {"removed": len(rows)}) if not left else \
        ("failed", "the rule is still in gravity.db after the command", {})


def do_label(c: dict, req: dict, runner) -> tuple[str, str, dict]:
    ip, label = req["client"], f"{req['label']} (agent)"
    with sqlite3.connect(c["GRAVITY_DB"], timeout=30) as db:
        row = db.execute("SELECT comment FROM client WHERE ip = ?", (ip,)).fetchone()
        if row and (row[0] or "") and not (row[0] or "").endswith("(agent)"):
            return "refused", "this address has a label the operator set: the operator decides", {}
        if row:
            db.execute("UPDATE client SET comment = ?, date_modified = ? WHERE ip = ?", (label, int(time.time()), ip))
        else:
            db.execute("INSERT INTO client (ip, comment) VALUES (?, ?)", (ip, label))
    pihole(c, ["reloadlists"], runner)
    return "applied", f"labelled {ip}", {"changed": True}


def do_exclude(c: dict, req: dict, runner) -> tuple[str, str, dict]:
    d = req["domain"]
    from public_suffixes import wildcard_refusal
    if wildcard_refusal(d):
        return "refused", "an exclusion covers every name under it: never a top-level domain or public suffix", {}
    det = {"exclude_line": False, "denies_removed": 0, "allow": ""}
    if not any(covers(x, d) for x in embargo_excluded(c)):
        p = Path(c["EMBARGO_ALLOW"])
        with p.open("a") as f:
            f.write(f"{d}  # {comment_for(req)}\n")
        det["exclude_line"] = True
    rs = rules(c)
    gone = sorted({dom for t, dom, cm in rs if t == 1 and cm.startswith("embargo") and covers(d, dom.lower())})
    for i in range(0, len(gone), 50):
        if not pihole(c, ["deny", "-d", *gone[i:i + 50]], runner):
            return "failed", "the pihole command failed (deleting country-block names)", det
    det["denies_removed"] = len(gone)
    if any(t == 3 and cm.startswith("embargo") for t, _, cm in matching(rs, d)):
        if not any(t == 2 and dom == wild_rx(d) for t, dom, _ in rs):
            if not pihole(c, ["--allow-wild", "-q", "--comment", comment_for(req) + " exclude", d], runner):
                return "failed", "the pihole command failed (the allow over the country TLD rule)", det
        det["allow"] = f"*.{d}"
    try:
        runner([c["SYSTEMCTL"], "start", "--no-block", c["EMBARGO_REFRESH"]], capture_output=True, timeout=30,
               stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "applied", f"excluded {d} from the country block", det


ACTIONS = {"check": do_check, "allow.add": do_allow, "deny.add": do_deny, "rule.remove": do_remove,
           "client.label": do_label, "embargo.exclude.add": do_exclude}


def ledger(c: dict) -> dict:
    f = Path(c["STATE"]) / "ledger.json"
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return {}


def approvers(c: dict) -> list[tuple[str, str, Path]]:
    """[(account, FPR40, key)] from $APPROVERS/approvers.conf (`account FPR` lines, key in <account>.asc)."""
    d, out = Path(c["APPROVERS"]), []
    try:
        lines = (d / "approvers.conf").read_text().splitlines()
    except OSError:
        return []
    for ln in lines:
        p = ln.split("#", 1)[0].split()
        if len(p) == 2 and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", p[0]) and re.fullmatch(r"[0-9A-Fa-f]{40}", p[1]):
            if (d / f"{p[0]}.asc").is_file():
                out.append((p[0], p[1].upper(), d / f"{p[0]}.asc"))
    return out


def gpg_status(c: dict, text: str, sig: str, key: Path, runner=subprocess.run) -> str:
    """gpg --verify in a throwaway keyring holding only KEY; the status text ('' on any failure)."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix="pha-gpg-") as home:
        os.chmod(home, 0o700)
        env = {**os.environ, "GNUPGHOME": home}
        (Path(home) / "t").write_text(text)
        (Path(home) / "t.asc").write_text(sig)
        try:
            runner([c["GPG"], "--batch", "--quiet", "--import", str(key)], env=env, capture_output=True, timeout=30,
                   check=True, stdin=subprocess.DEVNULL)
            r = runner([c["GPG"], "--batch", "--status-fd", "1", "--verify", f"{home}/t.asc", f"{home}/t"], env=env,
                       capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            return r.stdout if r.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""


def signed_over_cap(c: dict, req: dict, runner=subprocess.run, status_fn=None) -> str:
    """'' when REQ is listed in a batch text that a human approver key signed, else why not."""
    b = req.get("batch") or {}
    text, sig = str(b.get("text") or ""), str(b.get("signature") or "")
    if not text or not sig:
        return "over the cap and not in a signed batch"
    if not any(ln.split(" ", 1)[0] == req.get("id") for ln in text.splitlines()):
        return "over the cap and not listed in its signed batch"
    for _acct, fpr, key in approvers(c):
        st = (status_fn or gpg_status)(c, text, sig, key, runner)
        for ln in st.splitlines():
            q = ln.split()
            if len(q) >= 3 and q[:2] == ["[GNUPG:]", "VALIDSIG"] and fpr in (q[2].upper(), q[-1].upper()):
                return ""
    return "over the cap and its batch signature does not verify against a human approver key"


def handle(c: dict, req: dict, led: dict, runner=subprocess.run, status_fn=None) -> tuple[str, str, dict]:
    if req.get("action") not in ACTIONS:
        return "refused", "unknown action", {}
    why = check_shape(req)
    if why:
        return "refused", why, {}
    day, now = now_iso()[:10], time.time()
    key = f"{day}|*"                                  # every account together (operator 2026-12-31)
    hour = [t for t in led.get("hour", []) if now - float(t) < 3600]
    over = int(led.get(key, 0)) >= int(c["DAILY_CAP"]) or len(hour) >= int(c["HOUR_CAP"])
    if req["action"] != "check" and over:
        why = signed_over_cap(c, req, runner, status_fn)
        if why:
            return "refused", why, {}
    try:
        st, res, det = ACTIONS[req["action"]](c, req, runner)
    except (sqlite3.Error, OSError, subprocess.TimeoutExpired) as e:
        return "failed", f"{type(e).__name__}", {}
    if st == "applied" and req["action"] != "check" and det.get("changed", True):
        led[key] = int(led.get(key, 0)) + 1
        led["hour"] = hour + [now]
    return st, res, det


def run(c: dict, runner=subprocess.run, api_fn=api) -> dict:
    code, body = api_fn(c, "GET", "/api/v1/pihole/pending?limit=20")
    if code != 200:
        out = {"at": now_iso(), "error": f"pending: HTTP {code}"}
        _save(c, out, None)
        return out
    led = ledger(c)
    counts = {"applied": 0, "refused": 0, "failed": 0, "unrecorded": 0}
    for req in body.get("requests") or []:
        st, res, det = handle(c, req, led, runner)
        counts[st] += 1
        rc, _ = api_fn(c, "POST", f"/api/v1/pihole/requests/{req['id']}/result",
                       {"state": st, "result": res, "detail": det})
        if rc != 200:
            counts["unrecorded"] += 1
    cutoff = (dt.date.today() - dt.timedelta(days=7)).isoformat()
    led = {k: v for k, v in led.items() if k == "hour" or k[:10] >= cutoff}
    out = {"at": now_iso(), **counts}
    _save(c, out, led)
    return out


def _save(c: dict, last: dict, led: dict | None) -> None:
    st = Path(c["STATE"])
    st.mkdir(parents=True, exist_ok=True)
    (st / "last.json").write_text(json.dumps(last, indent=1))
    if led is not None:
        (st / "ledger.json").write_text(json.dumps(led, indent=1, sort_keys=True))


def main(argv: list[str]) -> int:
    c = cfg()
    if argv[:1] == ["run"]:
        out = run(c)
        print("pihole-actions: " + ", ".join(f"{k} {v}" for k, v in out.items() if k != "at"))
        return 0 if "error" not in out else 1
    if argv[:1] == ["status"]:
        f = Path(c["STATE"]) / "last.json"
        print(f.read_text() if f.is_file() else "pihole-actions: no run yet")
        return 0
    print(__doc__.split("\n\n")[-1].strip())
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
