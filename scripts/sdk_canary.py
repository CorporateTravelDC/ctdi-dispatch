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
  5. Decoys (operator 2026-12-31, "whack-a-moles"): a name OUTSIDE every family suffix whose upstream addresses all
     sit in the family's own registered ranges (families.json "address_ranges", or RANGES from the app-shape report
     for its FAMILY, which keeps real ranges out of the tracked code) or in addresses the family's own names were
     seen to use. On 2026-12-31 the Uber app switched to cn-dc1.oojoovae.org in the same
     second that cn-dc1.uber.com was blocked: a lookalike name that hides the company and gets around a name
     block. Each new decoy is reported once, at priority 5 with email. Names are checked from a queue, at most
     SDK_CANARY_DECOY_MAX per run, and rechecked after a day. The learned addresses and decoys are exported to
     SDK_CANARY_SHAPE_EXPORT for the root app-shape unit (config/app-shape/), which counts and caps the traffic.
  6. Traffic shape (operator 2026-12-31): the app-shape report (SDK_CANARY_SHAPE_REPORT, written as root) gives the
     phone's bytes up and down to the family's addresses for each 3-minute run. A video-like upload (upload above
     SDK_CANARY_VIDEO_KBPS, or at least SDK_CANARY_VIDEO_CAPPED_MB held back by the upload cap in one run) and a
     telemetry spike (a run's upload above SDK_CANARY_TELEMETRY_FACTOR times the median of the last 48 runs, and
     above SDK_CANARY_TELEMETRY_FLOOR_MB) are reported at priority 5 with email, at most once an hour each.

The carve-out is always the exact queried name (`pihole allow`), never a regex and never the shared target.
Nothing here changes Pi-hole: this account cannot, and the operator decides each carve-out.

Tunables (dispatch.env, optional): SDK_CANARY_ENABLED=true, SDK_CANARY_FAMILIES=<path>, SDK_CANARY_PROBE_MIN=10,
SDK_CANARY_MAX_ALERTS=6, SDK_CANARY_UPSTREAM_PORT=5335, SDK_CANARY_EMAIL=true,
SDK_CANARY_TRACKERS=<path> (default config/trackers/tracker-firms.json); decoys and shape:
SDK_CANARY_DECOYS_ENABLED=0 (the deployment turns it on), SDK_CANARY_DECOY_MAX=120,
SDK_CANARY_SHAPE_EXPORT=/var/lib/corporatetraveldc/app-shape-learned.json,
SDK_CANARY_SHAPE_REPORT=/var/lib/ctdc-appshape/latest.json, SDK_CANARY_VIDEO_KBPS=96, SDK_CANARY_VIDEO_CAPPED_MB=1,
SDK_CANARY_TELEMETRY_FACTOR=4, SDK_CANARY_TELEMETRY_FLOOR_MB=2.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import statistics
import subprocess

DEFAULT_FAMILIES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "sdk-canary", "families.json")
# 2027-01-02 (operator): tracking firms (LexisNexis ThreatMetrix, Sift and the like) are blocked on purpose, also when
# an app hides one behind its own name (a CNAME alias). Such a CNAME block is a finding, never a carve-out.
DEFAULT_TRACKERS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "trackers",
                                "tracker-firms.json")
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
ANSWERED = (2, 3, 12, 13, 14, 17)
DEFAULT_SHAPE_EXPORT = "/var/lib/corporatetraveldc/app-shape-learned.json"
DEFAULT_SHAPE_REPORT = "/var/lib/ctdc-appshape/latest.json"
DECOY_RECHECK_S = 86400
DECOY_FORGET_S = 7 * 86400
FAMILY_ADDR_KEEP_S = 7 * 86400
QUEUE_MAX = 3000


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
            "ranges": _nets(fam.get("address_ranges", [])),
            "known_decoys": [s.lower() for s in fam.get("known_decoys", []) if is_host(s.lower())],
        })
    return out


def load_trackers(path):
    """[{suffix, firm, owner, kind}] for the firms marked block, longest suffix first; [] if the list is absent."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f"{LOG} tracker list unreadable ({e.__class__.__name__}); no cloaked-tracker check")
        return []
    out = []
    for firm in data.get("firms", []):
        if firm.get("block") is not True:
            continue
        for sfx in firm.get("suffixes", []):
            sfx = str(sfx).lower()
            if is_host(sfx):
                out.append({"suffix": sfx, "firm": str(firm.get("name", "")), "owner": str(firm.get("owner", "")),
                            "kind": str(firm.get("kind", ""))})
    out.sort(key=lambda t: -len(t["suffix"]))
    return out


def tracker_in(names, trackers):
    """The first tracker firm that any name in `names` falls under, else None."""
    for name in names:
        n = name.lower()
        for t in trackers:
            if n == t["suffix"] or n.endswith("." + t["suffix"]):
                return t
    return None


def _nets(values):
    out = []
    for v in values or []:
        try:
            n = ipaddress.ip_network(str(v), strict=False)
        except ValueError:
            continue
        if n.is_global and n.prefixlen >= (8 if n.version == 4 else 19):   # never a whole /7 by mistake
            out.append(n)
    return out


def _addr(v):
    try:
        a = ipaddress.ip_address(v)
    except ValueError:
        return None
    return a if a.is_global else None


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


def upstream_lookup(domain, port):
    """(CNAME chain, A addresses) from the upstream resolver; ([], []) on no answer."""
    out = _dig([f"-p{port}", "@127.0.0.1", domain, "A"])
    if not out:
        return [], []
    return [x.rstrip(".") for x in out if x.endswith(".")], [x for x in out if not x.endswith(".")]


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


# --- 5 and 6: decoys and traffic shape (operator 2026-12-31) --------------------------------------------------------

def _in_family(addr, fam, learned):
    ip = _addr(addr)
    return ip is not None and (any(ip in n for n in fam["ranges"]) or addr in learned)


def learn_family_addresses(fam, state, now, port, lookup):
    """Addresses the family's own names resolve to, outside its registered ranges (kept 7 days)."""
    learned = state.setdefault("family_addrs", {}).setdefault(fam["name"], {})
    seen = sorted(state.get("seen", {}).get(fam["name"], []))[:40]
    for name in dict.fromkeys(fam["canaries"] + fam["cname_targets"] + seen):
        for a in lookup(name, port)[1]:
            ip = _addr(a)
            if ip is not None and not any(ip in n for n in fam["ranges"]):
                learned[a] = int(now)
    for a in [a for a, t in learned.items() if now - float(t) > FAMILY_ADDR_KEEP_S]:
        del learned[a]
    return learned


def decoy_record(fam, name, chain, addrs, state):
    """The decoy test: answered, no family name in the chain, and every address the family's own."""
    if not addrs or any(family_of(h, [fam]) for h in chain):
        return False
    learned = state.get("family_addrs", {}).get(fam["name"], {})
    return all(_in_family(a, fam, learned) for a in addrs)


def decoy_pass(cfg, state, now, query, families, port, lookup, alerts, email, since, box, found, probed):
    decoys = state.setdefault("decoys", {})
    for fam in families:
        known = decoys.setdefault(fam["name"], {})
        for name in fam["known_decoys"]:
            known.setdefault(name, {"first": int(now), "last": int(now), "addrs": [], "kind": "known"})
        if probed or fam["name"] not in state.get("family_addrs", {}):
            learn_family_addresses(fam, state, now, port, lookup)
            for name, rec in list(known.items())[:50]:          # keep the decoys' addresses current for app shape
                chain, addrs = lookup(name, port)
                if decoy_record(fam, name, chain, addrs, state):
                    rec["addrs"], rec["last"] = sorted(addrs), int(now)
    queue = state.setdefault("decoy_queue", [])
    checked = state.setdefault("decoy_checked", {})
    queued = set(queue)
    for row in query(f"SELECT DISTINCT domain FROM queries WHERE timestamp > {since} "
                     f"AND status IN ({', '.join(map(str, ANSWERED))}) AND client NOT IN ({box});"):
        name = row.split("|")[0].lower()
        if (not is_host(name) or name in queued or family_of(name, families)
                or (name in checked and now - float(checked[name]) < DECOY_RECHECK_S)):
            continue
        queue.append(name)
        queued.add(name)
    del queue[:-QUEUE_MAX]
    batch = queue[:max(0, _int(cfg.get("SDK_CANARY_DECOY_MAX"), 120))]
    del queue[:len(batch)]
    for name in batch:
        checked[name] = int(now)
        chain, addrs = lookup(name, port)
        for fam in families:
            if not decoy_record(fam, name, chain, addrs, state):
                continue
            recs = decoys[fam["name"]]
            new = name not in recs or (recs[name].get("kind") == "known" and not recs[name].get("addrs"))
            rec = recs.setdefault(name, {"first": int(now), "kind": "chain" if chain else "plain"})
            rec["addrs"], rec["last"] = sorted(addrs), int(now)
            if new and rec.get("kind") != "known":
                found["decoy"] += 1
                ranges = ", ".join(str(n) for n in fam["ranges"]) or "addresses its own names use"
                alerts.fire(
                    f"decoy|{name}", f"SDK canary: {fam['name']} decoy domain (whack-a-mole)",
                    f"{name} answers with {', '.join(sorted(addrs)[:6])}: {fam['name']}'s own addresses ({ranges}), "
                    f"with no {fam['name']} name in the chain. A lookalike name like this hides the company and gets "
                    f"around a name block. Its traffic is now counted, and its uploads capped, by app shape (exit node "
                    f"only). Nothing is blocked. To block it:\nsudo pihole deny {name} --comment \"decoy {fam['name']}\"",
                    5, email)
    for name in [n for n, t in checked.items() if now - float(t) > DECOY_FORGET_S]:
        del checked[name]


def export_shape(cfg, state, families, now):
    """The root app-shape unit reads this: each family's ranges, extra addresses and decoys (no secrets)."""
    doc = {"schema": 1, "families": {}}
    for fam in families:
        decs = {n: {k: r.get(k) for k in ("addrs", "first", "last", "kind")}
                for n, r in sorted(state.get("decoys", {}).get(fam["name"], {}).items())}
        extra = set(state.get("family_addrs", {}).get(fam["name"], {}))
        extra |= {a for r in decs.values() for a in r.get("addrs") or []
                  if _addr(a) is not None and not any(_addr(a) in n for n in fam["ranges"])}
        doc["families"][fam["name"]] = {"ranges": [str(n) for n in fam["ranges"]], "addrs": sorted(extra),
                                        "decoys": decs}
    body = json.dumps(doc, sort_keys=True)
    if state.get("export_body") == body:
        return
    path = cfg.get("SDK_CANARY_SHAPE_EXPORT") or DEFAULT_SHAPE_EXPORT
    doc["generated"] = int(now)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(doc, f, indent=1, sort_keys=True)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
        state["export_body"] = body
    except OSError as e:
        print(f"{LOG} shape export not written ({e.__class__.__name__})")


def read_shape_report(cfg, now):
    """(report, None) or (None, why). The report also carries the family's registered ranges (FAMILY, RANGES)."""
    path = cfg.get("SDK_CANARY_SHAPE_REPORT") or DEFAULT_SHAPE_REPORT
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None, "no app-shape report"
    if not isinstance(doc, dict) or doc.get("schema") != 1 or now - float(doc.get("generated", 0)) > 900:
        return None, "app-shape report stale or unknown"
    return doc, None


def shape_pass(cfg, state, now, families, alerts, email, found, doc):
    runs = sorted((r for r in doc.get("runs", []) if isinstance(r, dict) and "ts" in r), key=lambda r: r["ts"])
    if not runs:
        return "app-shape report has no runs"
    last = state.get("shape_last_ts")
    state["shape_last_ts"] = runs[-1]["ts"]
    if last is None:
        return "app-shape baseline"
    names = {}
    for fam in families:
        for n, r in state.get("decoys", {}).get(fam["name"], {}).items():
            for a in r.get("addrs") or []:
                names.setdefault(a, []).append(n)
    label = "/".join(f["name"] for f in families) or "the app"
    kbps = _int(cfg.get("SDK_CANARY_VIDEO_KBPS"), 96)
    capped_mb = _int(cfg.get("SDK_CANARY_VIDEO_CAPPED_MB"), 1)
    factor = _int(cfg.get("SDK_CANARY_TELEMETRY_FACTOR"), 4)
    floor = _int(cfg.get("SDK_CANARY_TELEMETRY_FLOOR_MB"), 2) * 1048576
    for i, r in enumerate(runs):
        if r["ts"] <= last:
            continue
        up, secs = int(r.get("up_bytes", 0)), max(1, int(r.get("secs", 180)))
        capped = int(r.get("capped_bytes", 0))
        top = "; ".join(f"{d} {int(b) // 1024} KB" + (f" ({', '.join(sorted(names[d]))})" if d in names else "")
                        for d, b in (r.get("top_up") or [])[:5])
        when = r.get("utc", "")
        if up / secs >= kbps * 1024 or capped >= capped_mb * 1048576:
            found["video"] += 1
            alerts.fire(f"shape-video|{int(r['ts'] // 3600)}", f"App shape: video-like upload to {label}",
                        f"Run ending {when}: {up // 1024} KB up in {secs} s ({up // 1024 // secs} KB/s), "
                        f"{capped // 1024} KB held back by the upload cap. Top: {top or 'none'}.", 5, email)
        prev = [int(x.get("up_bytes", 0)) for x in runs[max(0, i - 48):i]]
        if len(prev) >= 12 and up > max(floor, factor * statistics.median(prev)):
            found["telemetry"] += 1
            alerts.fire(f"shape-telemetry|{int(r['ts'] // 3600)}", f"App shape: telemetry spike to {label}",
                        f"Run ending {when}: {up // 1024} KB up, {factor}x over the median of the last {len(prev)} "
                        f"runs ({int(statistics.median(prev)) // 1024} KB). Top: {top or 'none'}.", 5, email)
    return f"app-shape {len(runs)} run(s)"


def run(cfg, state, now, query, send, lookup=None):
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
    found = {"cname": 0, "cloaked": 0, "family": 0, "probe": 0, "new": 0}
    trackers = load_trackers(cfg.get("SDK_CANARY_TRACKERS") or DEFAULT_TRACKERS)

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
            tr = tracker_in([domain] + chain, trackers)
            if tr is not None:
                # A tracking firm behind an app's own name: blocked on purpose. Say who it is; offer no carve-out.
                found["cloaked"] += 1
                alerts.fire(
                    f"cloaked|{domain}", f"Tracker cloaked behind {domain}",
                    f"{domain} is an alias for {tr['firm']} ({tr['owner']}, {tr['kind']}). Deep CNAME inspection "
                    f"blocked it {n} time(s), on purpose. Chain: {hop}. Devices: {devices}. No carve-out: the "
                    f"tracker list blocks this firm.",
                    3, False)
                continue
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
    probed = False
    if now - float(state.get("last_probe_ts", 0)) >= probe_s:
        state["last_probe_ts"] = now
        probed = True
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

    shape = ""
    if _bool(cfg.get("SDK_CANARY_DECOYS_ENABLED"), False):
        found.update(decoy=0, video=0, telemetry=0)
        doc, why = read_shape_report(cfg, now)
        for fam in families:
            if doc and doc.get("family") == fam["name"]:
                fam["ranges"] = fam["ranges"] + [n for n in _nets(doc.get("ranges", [])) if n not in fam["ranges"]]
        decoy_pass(cfg, state, now, query, families, port, lookup or upstream_lookup, alerts, email, since, box,
                   found, probed)
        export_shape(cfg, state, families, now)
        shape = "; " + (shape_pass(cfg, state, now, families, alerts, email, found, doc) if doc else why)

    alerts.finish(email)
    state["last_ts"] = int(now)
    return (("first run, baseline only; " if first else "") + ", ".join(f"{k}={v}" for k, v in found.items())
            + shape)
