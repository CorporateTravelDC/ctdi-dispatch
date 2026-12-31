#!/usr/bin/env python3
"""app_shape.py -- 2026-12-31 (operator): traffic shape for one app's own addresses, as root.

Why: on 2026-12-31 the Uber driver app got around name blocks with lookalike names (cn-dc1.oojoovae.org in the same
second that cn-dc1.uber.com was blocked). Those names answer with addresses inside Uber's own registered ranges, the
same addresses the app's needed names use. A name block cannot keep up, and an address block would stop the whole
app. So this unit MEASURES the traffic to those addresses and, when the switch is on, CAPS UPLOAD SPEED to them: a
video or bulk telemetry upload cannot get out at speed, and downloads (map, offers) are never limited.

It works only on traffic routed through this host (the box as the phone's Tailscale exit node, or its gateway).

An nft table (inet ctdc_appshape) in the forward hook:
  * ranges4: the family's registered ranges (RANGES) -- fixed in the conf.
  * learned4: extra single addresses the SDK canary learned (LEARNED_FILE, written by scripts/sdk_canary.py as the
    dispatch account). Only global unicast IPv4 addresses are taken, at most MAX_LEARNED; never a private, tailnet,
    loopback or link-local address. The worst a bad file can do is cap the phone's own uploads to an address.
  * up4 / down4: dynamic sets keyed on phone . address (and address . phone), each element with byte counters.
  * counters c_up, c_down, c_capped. With CAP=yes, upload packets above CAP_KBYTES/s (burst CAP_BURST_KBYTES) from a
    watched client to those addresses are dropped (TCP and UDP), so the sender slows to the cap.

Each run (system timer, every 3 min): make sure the table matches the conf (re-created when it changes; counters then
restart, which the delta code allows for), load learned4, read the counters, and write OUT_DIR/latest.json (schema 1,
0640 root:READ_GROUP): the last KEEP_RUNS runs (bytes up, down and held back by the cap, top upload destinations) and
24-hour totals per address. The dispatch account's SDK canary reads it and alerts (priority 5, email) on a video-like
upload or a telemetry spike. This unit sends nothing itself.

  app_shape.py render-nft --conf FILE      print the table (validates the conf)
  app_shape.py run --conf FILE             one run (root)
  app_shape.py status --conf FILE          a short summary of latest.json
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import grp
import hashlib
import ipaddress
import json
import os
import subprocess
import sys
import time
from pathlib import Path

TABLE = "ctdc_appshape"
SCHEMA = 1
KEYS = {"FAMILY", "CLIENTS", "RANGES", "LEARNED_FILE", "CAP", "CAP_KBYTES", "CAP_BURST_KBYTES", "OUT_DIR", "READ_GROUP",
        "KEEP_RUNS", "MAX_LEARNED", "SET_TIMEOUT_H"}
DEFAULTS = {"FAMILY": "app", "LEARNED_FILE": "/var/lib/corporatetraveldc/app-shape-learned.json", "CAP": "no", "CAP_KBYTES": "64",
            "CAP_BURST_KBYTES": "512", "OUT_DIR": "/var/lib/ctdc-appshape", "READ_GROUP": "root", "KEEP_RUNS": "480",
            "MAX_LEARNED": "256", "SET_TIMEOUT_H": "48"}
NEVER = (ipaddress.ip_network("100.64.0.0/10"),)     # the tailnet; private, loopback, link-local, multicast below


def _never(a) -> bool:
    return (any(a in n for n in NEVER) or a.is_private or a.is_loopback or a.is_link_local or a.is_multicast
            or a.is_reserved or a.is_unspecified)


def _public(a) -> bool:
    return a.is_global


class ConfError(ValueError):
    pass


def _v4_list(text: str, key: str, nets: bool) -> list:
    out = []
    for part in [p.strip() for p in text.split(",") if p.strip()]:
        try:
            v = ipaddress.ip_network(part, strict=False) if nets else ipaddress.ip_address(part)
        except ValueError:
            raise ConfError(f"{key}: {part!r} is not an IPv4 {'network' if nets else 'address'}")
        if v.version != 4:
            raise ConfError(f"{key}: {part!r} is not IPv4 (the app's addresses have no IPv6 today)")
        out.append(v)
    return out


def parse_conf(text: str) -> dict:
    c = dict(DEFAULTS)
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfError(f"line {n}: not KEY=VALUE")
        k, v = (x.strip() for x in line.split("=", 1))
        if k not in KEYS:
            raise ConfError(f"line {n}: unknown key {k}")
        c[k] = v
    c["clients"] = _v4_list(c.get("CLIENTS", ""), "CLIENTS", nets=True)
    c["ranges"] = _v4_list(c.get("RANGES", ""), "RANGES", nets=True)
    if not c["clients"]:
        raise ConfError("CLIENTS: give at least one watched client address")
    if not c["ranges"]:
        raise ConfError("RANGES: give at least one of the app's registered ranges")
    for r in c["ranges"]:
        if r.prefixlen < 12 or not _public(r.network_address):
            raise ConfError(f"RANGES: {r} is too wide or not public")
    if c["CAP"] not in ("yes", "no"):
        raise ConfError("CAP: yes or no")
    for k in ("CAP_KBYTES", "CAP_BURST_KBYTES", "KEEP_RUNS", "MAX_LEARNED", "SET_TIMEOUT_H"):
        if not c[k].isdigit() or int(c[k]) < 1:
            raise ConfError(f"{k}: a whole number above 0")
    return c


def render_nft(c: dict) -> str:
    clients = ", ".join(str(n) for n in c["clients"])
    ranges = ", ".join(str(n) for n in c["ranges"])
    t = f"{int(c['SET_TIMEOUT_H'])}h"
    cap = ""
    if c["CAP"] == "yes":
        cap = "\n".join(
            f"    ip saddr @clients4 ip daddr @{s} meta l4proto {{ tcp, udp }} limit rate over "
            f"{int(c['CAP_KBYTES'])} kbytes/second burst {int(c['CAP_BURST_KBYTES'])} kbytes "
            f'counter name "c_capped" drop' for s in ("ranges4", "learned4")) + "\n"
    return f"""table inet {TABLE} {{
  set clients4 {{ type ipv4_addr; flags interval; elements = {{ {clients} }}; }}
  set ranges4 {{ type ipv4_addr; flags interval; elements = {{ {ranges} }}; }}
  set learned4 {{ type ipv4_addr; size 1024; }}
  set up4 {{ type ipv4_addr . ipv4_addr; size 16384; flags dynamic,timeout; timeout {t}; counter; }}
  set down4 {{ type ipv4_addr . ipv4_addr; size 16384; flags dynamic,timeout; timeout {t}; counter; }}
  counter c_up {{ }}
  counter c_down {{ }}
  counter c_capped {{ }}
  chain shape_forward {{
    type filter hook forward priority -5; policy accept;
{cap}    ip saddr @clients4 ip daddr @ranges4 update @up4 {{ ip saddr . ip daddr }} counter name "c_up"
    ip saddr @clients4 ip daddr @learned4 update @up4 {{ ip saddr . ip daddr }} counter name "c_up"
    ip daddr @clients4 ip saddr @ranges4 update @down4 {{ ip saddr . ip daddr }} counter name "c_down"
    ip daddr @clients4 ip saddr @learned4 update @down4 {{ ip saddr . ip daddr }} counter name "c_down"
  }}
}}
"""


def learned_addresses(path: str, c: dict) -> list:
    """Global unicast IPv4 addresses from the canary's export, not already inside RANGES, at most MAX_LEARNED."""
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(doc, dict) or doc.get("schema") != 1:
        return []
    out = set()
    for fam in (doc.get("families") or {}).values():
        if not isinstance(fam, dict):
            continue
        vals = list(fam.get("addrs") or [])
        for d in (fam.get("decoys") or {}).values():
            if isinstance(d, dict):
                vals += list(d.get("addrs") or [])
        for v in vals:
            try:
                a = ipaddress.ip_address(str(v))
            except ValueError:
                continue
            if (a.version == 4 and _public(a) and not _never(a)
                    and not any(a in r for r in c["ranges"])):
                out.add(str(a))
    return sorted(out, key=lambda s: ipaddress.ip_address(s))[:int(c["MAX_LEARNED"])]


def nft(*args, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["nft", *args], input=stdin, capture_output=True, text=True, timeout=30)


def nft_json(*args) -> dict:
    r = nft("-j", *args)
    if r.returncode != 0:
        return {}
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {}


def parse_counters(doc: dict) -> dict:
    out = {}
    for item in doc.get("nftables", []):
        cnt = item.get("counter") if isinstance(item, dict) else None
        if isinstance(cnt, dict) and "name" in cnt:
            out[cnt["name"]] = (int(cnt.get("packets", 0)), int(cnt.get("bytes", 0)))
    return out


def parse_pair_set(doc: dict) -> dict:
    """{(a, b): bytes} from `nft -j list set` of a concatenated set with counters."""
    out = {}
    for item in doc.get("nftables", []):
        st = item.get("set") if isinstance(item, dict) else None
        if not isinstance(st, dict):
            continue
        for e in st.get("elem", []) or []:
            el = e.get("elem") if isinstance(e, dict) else None
            if not isinstance(el, dict):
                continue
            val = el.get("val")
            cc = val.get("concat") if isinstance(val, dict) else None
            cnt = el.get("counter") or {}
            if isinstance(cc, list) and len(cc) == 2:
                out[(str(cc[0]), str(cc[1]))] = int(cnt.get("bytes", 0))
    return out


def _delta(cur: int, prev) -> int:
    if prev is None:
        return 0                  # first sight: a baseline, not a burst
    return cur - prev if cur >= prev else cur   # a re-created table restarts at 0


def ensure_table(c: dict, state: dict, runner=nft) -> str:
    text = render_nft(c)
    digest = hashlib.sha256(text.encode()).hexdigest()
    present = runner("list", "table", "inet", TABLE).returncode == 0
    if present and state.get("table_digest") == digest:
        return "kept"
    r = runner("-f", "-", stdin=(f"destroy table inet {TABLE}\n" if present else "") + text)
    if r.returncode != 0:
        raise RuntimeError(f"nft load failed: {r.stderr.strip()[:300]}")
    state["table_digest"] = digest
    state.pop("learned", None)
    state.pop("prev", None)
    return "loaded"


def sync_learned(c: dict, state: dict, runner=nft) -> int:
    want = learned_addresses(c["LEARNED_FILE"], c)
    if state.get("learned") == want:
        return len(want)
    cmd = f"flush set inet {TABLE} learned4\n"
    if want:
        cmd += f"add element inet {TABLE} learned4 {{ {', '.join(want)} }}\n"
    r = runner("-f", "-", stdin=cmd)
    if r.returncode != 0:
        raise RuntimeError(f"nft learned4 update failed: {r.stderr.strip()[:300]}")
    state["learned"] = want
    return len(want)


def measure(c: dict, state: dict, now: float, counters: dict, up: dict, down: dict) -> dict:
    prev = state.get("prev")
    pc = (prev or {}).get("counters", {})
    pu = (prev or {}).get("up", {})
    pd = (prev or {}).get("down", {})
    get = lambda name: counters.get(name, (0, 0))
    key = lambda pair: f"{pair[0]}>{pair[1]}"
    run = {"ts": int(now), "utc": dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%d %H:%MZ"),
           "secs": int(now - prev["ts"]) if prev else 0,
           "up_bytes": _delta(get("c_up")[1], pc.get("c_up")),
           "down_bytes": _delta(get("c_down")[1], pc.get("c_down")),
           "capped_bytes": _delta(get("c_capped")[1], pc.get("c_capped")),
           "capped_packets": _delta(get("c_capped")[0], pc.get("c_capped_p"))}
    per_up, per_down = {}, {}
    for pair, b in up.items():
        d = _delta(b, pu.get(key(pair))) if prev else 0
        per_up[pair[1]] = per_up.get(pair[1], 0) + d
    for pair, b in down.items():
        d = _delta(b, pd.get(key(pair))) if prev else 0
        per_down[pair[0]] = per_down.get(pair[0], 0) + d
    run["top_up"] = [[a, b] for a, b in sorted(per_up.items(), key=lambda kv: -kv[1]) if b > 0][:10]
    state["prev"] = {"ts": now, "counters": {"c_up": get("c_up")[1], "c_down": get("c_down")[1],
                                             "c_capped": get("c_capped")[1], "c_capped_p": get("c_capped")[0]},
                     "up": {key(p): b for p, b in up.items()}, "down": {key(p): b for p, b in down.items()}}
    if prev is None:
        return {}
    runs = state.setdefault("runs", [])
    runs.append(run)
    del runs[:-int(c["KEEP_RUNS"])]
    day = state.setdefault("dest_day", {})
    for a, b in per_up.items():
        day.setdefault(a, {}).setdefault("up", []).append([int(now), b])
    for a, b in per_down.items():
        day.setdefault(a, {}).setdefault("down", []).append([int(now), b])
    for a in list(day):
        for k in ("up", "down"):
            day[a][k] = [x for x in day[a].get(k, []) if now - x[0] <= 86400 and x[1] > 0]
        if not day[a]["up"] and not day[a]["down"]:
            del day[a]
    return run


def latest(c: dict, state: dict, now: float, learned_n: int) -> dict:
    dest = [{"addr": a, "up_bytes": sum(x[1] for x in v.get("up", [])),
             "down_bytes": sum(x[1] for x in v.get("down", []))} for a, v in state.get("dest_day", {}).items()]
    return {"schema": SCHEMA, "tool": "app-shape", "generated": int(now), "family": c["FAMILY"],
            "cap": {"on": c["CAP"] == "yes", "kbytes_per_s": int(c["CAP_KBYTES"]),
                    "burst_kbytes": int(c["CAP_BURST_KBYTES"])},
            "ranges": [str(r) for r in c["ranges"]], "learned": learned_n,
            "runs": state.get("runs", []),
            "dest_24h": sorted(dest, key=lambda d: -d["up_bytes"])}


def _write(path: Path, text: str, gid: int, mode: int):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    if os.geteuid() == 0:
        os.chown(tmp, 0, gid)
    os.replace(tmp, path)


@contextlib.contextmanager
def _locked(out: Path):
    with open(out / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def run(c: dict, now: float | None = None, runner=nft, reader=nft_json) -> str:
    now = time.time() if now is None else now
    out = Path(c["OUT_DIR"])
    gid = grp.getgrnam(c["READ_GROUP"]).gr_gid if os.geteuid() == 0 else os.getgid()
    out.mkdir(mode=0o750, parents=True, exist_ok=True)
    if os.geteuid() == 0:
        os.chown(out, 0, gid)
        os.chmod(out, 0o750)
    with _locked(out):
        sp = out / "state.json"
        try:
            state = json.loads(sp.read_text())
        except (OSError, ValueError):
            state = {}
        how = ensure_table(c, state, runner)
        n = sync_learned(c, state, runner)
        counters = parse_counters(reader("list", "counters", "table", "inet", TABLE))
        up = parse_pair_set(reader("list", "set", "inet", TABLE, "up4"))
        down = parse_pair_set(reader("list", "set", "inet", TABLE, "down4"))
        r = measure(c, state, now, counters, up, down)
        _write(sp, json.dumps(state), 0, 0o600)
        _write(out / "latest.json", json.dumps(latest(c, state, now, n), indent=1), gid, 0o640)
    if not r:
        return f"app-shape: table {how}, {n} learned address(es); first run, baseline only"
    return (f"app-shape: table {how}, cap {'on' if c['CAP'] == 'yes' else 'off'}, {n} learned; "
            f"{r['up_bytes'] // 1024} KB up, {r['down_bytes'] // 1024} KB down, "
            f"{r['capped_bytes'] // 1024} KB held back in {r['secs']} s")


def status(c: dict) -> str:
    try:
        doc = json.loads((Path(c["OUT_DIR"]) / "latest.json").read_text())
    except (OSError, ValueError):
        return "app-shape: no report yet"
    runs = doc.get("runs", [])
    day_up = sum(r.get("up_bytes", 0) for r in runs if doc["generated"] - r.get("ts", 0) <= 86400)
    day_cap = sum(r.get("capped_bytes", 0) for r in runs if doc["generated"] - r.get("ts", 0) <= 86400)
    gen = dt.datetime.fromtimestamp(doc["generated"], dt.timezone.utc).strftime("%Y-%m-%d %H:%MZ")
    return (f"app-shape: report {gen}, cap {'on' if doc['cap']['on'] else 'off'} "
            f"({doc['cap']['kbytes_per_s']} KB/s), {doc.get('learned', 0)} learned address(es), {len(runs)} run(s); "
            f"24 h: {day_up // 1024} KB up, {day_cap // 1024} KB held back, {len(doc.get('dest_24h', []))} address(es)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="app_shape.py")
    ap.add_argument("cmd", choices=("render-nft", "run", "status"))
    ap.add_argument("--conf", required=True)
    a = ap.parse_args(argv)
    try:
        c = parse_conf(Path(a.conf).read_text())
    except (OSError, ConfError) as e:
        print(f"app-shape: {e}", file=sys.stderr)
        return 2
    if a.cmd == "render-nft":
        sys.stdout.write(render_nft(c))
        return 0
    if a.cmd == "status":
        print(status(c))
        return 0
    if os.geteuid() != 0:
        print("app-shape: run as root", file=sys.stderr)
        return 2
    try:
        print(run(c))
    except RuntimeError as e:
        print(f"app-shape: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
