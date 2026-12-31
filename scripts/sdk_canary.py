"""SDK canary (operator 2026-12-31): an alert when a block hits an app SDK by accident.

Deep CNAME inspection blocks a name when its CNAME target is on a list. One shared target on a list can then take
out every name of an app that points to it, with no warning (2026-12-31: one Meta target blocked
test-gateway.instagram.com 2,807 times in 24 h). This pass finds those blocks and tells the operator by ntfy AND
email (ntfy's X-Email relay, the same path as every emailing alert), with the exact one-name carve-out to paste.

Checks, each run (called from dns-anomaly-watch.py, every 2 minutes):
  1. Every SDK: any query that deep CNAME inspection blocked (FTL status 9, 10 or 11), from any device other than
     the box, is reported once per name per day, with the upstream CNAME chain that caused it.
  2. A family (config/sdk-canary/families.json): any block of a family name that is not one of its deliberate
     blocks is reported once per name per day, at priority 5.
  3. A family's canaries and shared CNAME targets are resolved through Pi-hole every SDK_CANARY_PROBE_MIN minutes,
     even when no device uses the app. A 0.0.0.0 or :: answer is reported at once, at priority 5.
  4. New names under a family suffix (answered, any device) go into one digest per run, with no email. The first
     run records the names it finds and reports nothing.

The carve-out is always the exact queried name (`pihole allow`), never a regex and never the shared target.
Nothing here changes Pi-hole: this account cannot, and the operator decides each carve-out.

Tunables (dispatch.env, optional): SDK_CANARY_ENABLED=true, SDK_CANARY_FAMILIES=<path>, SDK_CANARY_PROBE_MIN=10,
SDK_CANARY_MAX_ALERTS=6, SDK_CANARY_UPSTREAM_PORT=5335, SDK_CANARY_EMAIL=true.
"""
from __future__ import annotations

import json
import os
import re
import subprocess

DEFAULT_FAMILIES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "sdk-canary", "families.json")
BOX_CLIENTS = ("127.0.0.1", "::1")
CNAME_STATUSES = (9, 10, 11)
# Pi-hole v6 statuses that are a block: gravity, regex, denylist, upstream-blocked (6, 7, 8, 18), the three CNAME
# kinds and special domains.
BLOCK_STATUSES = (1, 4, 5, 6, 7, 8, 9, 10, 11, 16, 18)
STATUS_NAME = {1: "gravity", 4: "regex", 5: "exact deny", 6: "upstream block", 7: "upstream block",
               8: "upstream block", 9: "CNAME on a list (gravity)", 10: "CNAME matched a regex",
               11: "CNAME on the exact deny list", 16: "special domain", 18: "upstream block"}
REALERT_S = 86400
_HOST = re.compile(r"^(?=.{1,253}$)([a-z0-9_-]{1,63}\.)+[a-z]{2,63}$")
LOG = "sdk-canary:"


def is_host(name):
    return bool(_HOST.match(name or ""))


def _bool(v, default):
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _int(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def load_families(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f"{LOG} families file unreadable ({e.__class__.__name__}); only the every-SDK check runs")
        return []
    out = []
    for fam in data.get("families", []):
        suffixes = [s.lower() for s in fam.get("suffixes", []) if is_host(s.lower())]
        if not fam.get("name") or not suffixes:
            continue
        out.append({
            "name": str(fam["name"]),
            "suffixes": suffixes,
            "canaries": [s.lower() for s in fam.get("canaries", []) if is_host(s.lower())],
            "cname_targets": [s.lower() for s in fam.get("cname_targets", []) if is_host(s.lower())],
            "intended_blocks": {s.lower() for s in fam.get("intended_blocks", []) if is_host(s.lower())},
        })
    return out


def family_of(domain, families):
    d = domain.lower()
    for fam in families:
        if any(d == s or d.endswith("." + s) for s in fam["suffixes"]):
            return fam
    return None


def _sql_list(values):
    return ", ".join("'" + v.replace("'", "") + "'" for v in values)


def _dig(args):
    try:
        r = subprocess.run(["dig", "+short", *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.split()


def upstream_chain(domain, port):
    """The chain the upstream resolver gives (Pi-hole hides it behind 0.0.0.0)."""
    out = _dig([f"-p{port}", "@127.0.0.1", domain, "A"])
    if out is None:
        return []
    return [x.rstrip(".") for x in out if x.endswith(".")]


def pihole_answer(domain):
    """'blocked' (0.0.0.0 or ::), 'ok' (a real address) or 'unknown' (no answer, timeout)."""
    out = _dig(["@127.0.0.1", domain, "A"])
    if not out:
        return "unknown"
    addrs = [x for x in out if not x.endswith(".")]
    if any(a in ("0.0.0.0", "::") for a in addrs):
        return "blocked"
    return "ok" if addrs else "unknown"


def carve_out(name):
    return f'sudo pihole allow {name} --comment "sdk canary carve out"'


class Alerts:
    def __init__(self, cfg, state, now, send, max_alerts):
        self.cfg, self.state, self.now, self.send = cfg, state, now, send
        self.max, self.sent, self.held = max_alerts, 0, []
        self.alerted = state.setdefault("alerted", {})

    def due(self, key):
        return key not in self.alerted or self.now - float(self.alerted[key]) >= REALERT_S

    def fire(self, key, title, message, priority, email):
        if not self.due(key):
            return False
        if self.sent >= self.max:
            self.held.append(title)
            return False
        self.send(message, title, priority, email)
        self.alerted[key] = self.now
        self.sent += 1
        return True

    def finish(self, email):
        if self.held:
            self.send(f"{len(self.held)} more SDK canary finding(s) held to stop a flood: " + "; ".join(self.held[:10])
                      + ". Run the watch log or the Pi-hole query log for the rest.",
                      "SDK canary: more findings held", 4, email)
        # Forget keys older than two days so the state file stays small.
        for k in [k for k, t in self.alerted.items() if self.now - float(t) > 2 * REALERT_S]:
            del self.alerted[k]


def run(cfg, state, now, query, send):
    """One pass. `query(sql)` returns 'a|b|c' rows from pihole-FTL.db; `send(message, title, priority, email)`.
    `state` is this pass's own dict inside the watch state. Returns a short summary for the log."""
    if not _bool(cfg.get("SDK_CANARY_ENABLED"), True):
        return "disabled"
    families = load_families(cfg.get("SDK_CANARY_FAMILIES") or DEFAULT_FAMILIES)
    port = _int(cfg.get("SDK_CANARY_UPSTREAM_PORT"), 5335)
    email = _bool(cfg.get("SDK_CANARY_EMAIL"), True)
    probe_s = 60 * _int(cfg.get("SDK_CANARY_PROBE_MIN"), 10)
    alerts = Alerts(cfg, state, now, send, _int(cfg.get("SDK_CANARY_MAX_ALERTS"), 6))
    first = "last_ts" not in state
    since = int(float(state.get("last_ts", now - 600)))
    box = _sql_list(BOX_CLIENTS)
    found = {"cname": 0, "family": 0, "probe": 0, "new": 0}

    # 1 and 2: blocks seen in the query log since the last pass.
    rows = query(
        f"SELECT domain, status, COUNT(*), COUNT(DISTINCT client) FROM queries WHERE timestamp > {since} "
        f"AND status IN ({', '.join(map(str, BLOCK_STATUSES))}) AND client NOT IN ({box}) GROUP BY domain, status;")
    for row in rows:
        try:
            domain, status, n, devices = row.split("|")
            status, n, devices = int(status), int(n), int(devices)
        except ValueError:
            continue
        domain = domain.lower()
        if not is_host(domain):
            continue
        fam = family_of(domain, families)
        deliberate = fam is not None and domain in fam["intended_blocks"]
        if status in CNAME_STATUSES and not deliberate:
            chain = upstream_chain(domain, port)
            hop = " -> ".join([domain] + chain) if chain else domain
            label = f"{fam['name']} family" if fam else "an app SDK"
            found["cname"] += 1
            alerts.fire(
                f"cname|{domain}", f"SDK canary: {domain} blocked by CNAME",
                f"{domain} ({label}) was blocked {n} time(s) by deep CNAME inspection: {STATUS_NAME[status]}. "
                f"Chain: {hop}. Devices: {devices}. If the app needs it, carve out only this name:\n{carve_out(domain)}",
                5 if fam else 4, email)
        elif fam is not None and not deliberate:
            found["family"] += 1
            alerts.fire(
                f"family|{domain}", f"SDK canary: {fam['name']} name blocked",
                f"{domain} ({fam['name']} family) was blocked {n} time(s): {STATUS_NAME.get(status, status)}. "
                f"It is not one of the family's deliberate blocks. Devices: {devices}. "
                f"If the app needs it, carve out only this name:\n{carve_out(domain)}",
                5, email)

    # 3: canary probes, even with every device idle.
    if now - float(state.get("last_probe_ts", 0)) >= probe_s:
        state["last_probe_ts"] = now
        for fam in families:
            for name in fam["canaries"] + fam["cname_targets"]:
                if name in fam["intended_blocks"] or pihole_answer(name) != "blocked":
                    continue
                found["probe"] += 1
                shared = name in fam["cname_targets"]
                alerts.fire(
                    f"probe|{name}", f"SDK canary: {fam['name']} {'shared target' if shared else 'canary'} blocked",
                    f"Pi-hole answers 0.0.0.0 for {name}, a {fam['name']} "
                    f"{'shared CNAME target: every name behind it is now blocked too' if shared else 'canary name'}. "
                    f"A list change did this. Find the entry that matches it and remove it, or carve out only this "
                    f"name:\n{carve_out(name)}",
                    5, email)

    # 4: new answered names under a family suffix.
    seen = state.setdefault("seen", {})
    for fam in families:
        like = " OR ".join(f"domain = '{s}' OR domain LIKE '%.{s}'" for s in fam["suffixes"])
        names = {r.split("|")[0].lower() for r in query(
            f"SELECT DISTINCT domain FROM queries WHERE timestamp > {since} AND status IN (2, 3, 12, 13, 14, 17) "
            f"AND client NOT IN ({box}) AND ({like});")}
        names = {n for n in names if is_host(n)}
        known = set(seen.get(fam["name"], []))
        new = sorted(names - known)
        if new:
            seen[fam["name"]] = sorted(known | names)
            if not first and fam["name"] in state.get("seeded", []):
                found["new"] += len(new)
                send(f"New {fam['name']} name(s) answered: {', '.join(new[:10])}"
                     + (f" and {len(new) - 10} more" if len(new) > 10 else "")
                     + ". Information only: nothing is blocked.", f"SDK canary: new {fam['name']} names", 3, False)
        state.setdefault("seeded", [])
        if fam["name"] not in state["seeded"]:
            state["seeded"].append(fam["name"])

    alerts.finish(email)
    state["last_ts"] = int(now)
    return ("first run, baseline only; " if first else "") + ", ".join(f"{k}={v}" for k, v in found.items())
