#!/usr/bin/env python3
"""dns_latency_guard.py -- keep this box's own DNS answers fast under load (2026-11-28, operator; docs/DNS_LATENCY.md).

The target: the worst cached lookup through Pi-hole stays within BUDGET_MS of the quiet baseline, and never above CAP_MS
(10 and 20 ms). Two parts:
  static   Pi-hole and Unbound run in their own dns.slice, weighted far above system.slice and user.slice, so they
           win the CPU whenever they want it (they want very little). apply.sh installs that.
  dynamic  this guard, every INTERVAL_S: PROBE_N timed lookups of PROBE_NAMES through PROBE_SERVER. If the window's
           worst lookup is over the target in VIOLATE_N windows in a row, it steps the TARGET cgroups (the local model
           server) one rung down a ladder of CPU weight and quota; after HEALTHY_N healthy windows it steps back up.
           It never stops anything, only re-weights and caps CPU, and restores the original values when it exits.
           At the lowest rung, still over target: a quiet notice (at most once an hour).
The baseline is learned: the median worst-lookup of windows taken while load is below QUIET_LOAD.

  dns_latency_guard.py run    --conf FILE   the loop (the unit runs this)
  dns_latency_guard.py probe  --conf FILE   one window, printed (before/after checks)
  dns_latency_guard.py status --conf FILE   the last report
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import signal
import socket
import struct
import sys
import time
from pathlib import Path

KEYS = {"PROBE_SERVER", "PROBE_NAMES", "PROBE_N", "INTERVAL_S", "BUDGET_MS", "CAP_MS", "QUIET_LOAD", "BASELINE_MS",
        "VIOLATE_N", "HEALTHY_N", "TARGETS", "LADDER", "STATE", "REPORT", "READ_GROUP", "NTFY_URL", "NTFY_TOPIC",
        "NTFY_TOKEN_FILE", "TIMEOUT_MS"}
DEFAULTS = {"PROBE_SERVER": "127.0.0.1#53", "PROBE_NAMES": "example.com,google.com,cloudflare.com", "PROBE_N": "20",
            "INTERVAL_S": "15", "BUDGET_MS": "10", "CAP_MS": "20", "QUIET_LOAD": "6", "BASELINE_MS": "3",
            "VIOLATE_N": "2", "HEALTHY_N": "20",
            "TARGETS": "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/production.slice/corporatetraveldc-llama.service",
            # rung 1..n: cpu.weight, and cpu.max as "QUOTA PERIOD" ('-' = leave as it is)
            "LADDER": "100,-;10,150000 100000;10,100000 100000",
            "STATE": "/var/lib/ctdc-dnslat/state.json", "REPORT": "/var/lib/ctdc-dnslat/report.json",
            "READ_GROUP": "root", "NTFY_URL": "", "NTFY_TOPIC": "", "NTFY_TOKEN_FILE": "", "TIMEOUT_MS": "500"}
INT_KEYS = {"PROBE_N": (1, 200), "INTERVAL_S": (5, 3600), "BUDGET_MS": (1, 1000), "CAP_MS": (1, 1000),
            "BASELINE_MS": (0, 1000), "VIOLATE_N": (1, 100), "HEALTHY_N": (1, 1000), "TIMEOUT_MS": (50, 5000)}


class ConfError(ValueError):
    pass


def parse_conf(text: str) -> dict:
    c = dict(DEFAULTS)
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfError(f"line {n}: not key=value")
        k, v = (s.strip() for s in line.split("=", 1))
        if k not in KEYS:
            raise ConfError(f"line {n}: unknown key {k}")
        c[k] = v
    for k, (lo, hi) in INT_KEYS.items():
        if not re.fullmatch(r"\d{1,5}", c[k]) or not lo <= int(c[k]) <= hi:
            raise ConfError(f"{k}: {lo}-{hi}")
        c[k] = int(c[k])
    try:
        c["QUIET_LOAD"] = float(c["QUIET_LOAD"])
    except ValueError:
        raise ConfError("QUIET_LOAD: a number") from None
    m = re.fullmatch(r"(\d{1,3}(?:\.\d{1,3}){3}|::1)#(\d{1,5})", c["PROBE_SERVER"])
    if not m:
        raise ConfError("PROBE_SERVER: ADDRESS#PORT on this box")
    c["PROBE_SERVER"] = (m.group(1), int(m.group(2)))
    c["PROBE_NAMES"] = [n for n in re.split(r"[,\s]+", c["PROBE_NAMES"]) if n]
    if not c["PROBE_NAMES"] or any(not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", n) for n in c["PROBE_NAMES"]):
        raise ConfError("PROBE_NAMES: host names, comma-separated")
    c["TARGETS"] = [t for t in re.split(r"[,\s]+", c["TARGETS"]) if t]
    for t in c["TARGETS"]:
        if not t.startswith("/sys/fs/cgroup/") or ".." in t.split("/"):
            raise ConfError("TARGETS: cgroup directories under /sys/fs/cgroup")
    c["LADDER"] = parse_ladder(c["LADDER"])
    for k in ("STATE", "REPORT"):
        if not c[k].startswith("/") or ".." in c[k].split("/"):
            raise ConfError(f"{k}: an absolute path")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", c["READ_GROUP"]):
        raise ConfError("READ_GROUP: a group name")
    return c


def parse_ladder(s: str) -> list[dict]:
    out = []
    for rung in [r for r in s.split(";") if r.strip()]:
        w, _, mx = rung.partition(",")
        w, mx = w.strip(), mx.strip()
        if not re.fullmatch(r"\d{1,5}", w) or not 1 <= int(w) <= 10000:
            raise ConfError(f"LADDER: weight 1-10000 in {rung!r}")
        if mx != "-" and not re.fullmatch(r"\d{4,7} \d{4,7}", mx):
            raise ConfError(f"LADDER: cpu.max 'QUOTA PERIOD' or '-' in {rung!r}")
        out.append({"weight": int(w), "max": None if mx == "-" else mx})
    if not out:
        raise ConfError("LADDER: at least one rung")
    return out


# ---------------------------------------------------------------------------------------------- probe --
def dns_query(name: str, qid: int) -> bytes:
    q = b"".join(bytes([len(p)]) + p.encode() for p in name.rstrip(".").split(".")) + b"\0"
    return struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0) + q + struct.pack(">HH", 1, 1)


def timed_lookup(server: tuple, name: str, timeout_ms: int) -> float:
    """Milliseconds for one A lookup of NAME (any answer counts, even NXDOMAIN); TIMEOUT_MS when it never answers."""
    qid = random.randrange(1, 65535)
    fam = socket.AF_INET6 if ":" in server[0] else socket.AF_INET
    with socket.socket(fam, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout_ms / 1000)
        t0 = time.perf_counter()
        s.sendto(dns_query(name, qid), server)
        try:
            while True:
                data, _ = s.recvfrom(4096)
                if len(data) >= 2 and struct.unpack(">H", data[:2])[0] == qid:
                    return (time.perf_counter() - t0) * 1000
        except (socket.timeout, OSError):
            return float(timeout_ms)


def window(c: dict, lookup=None) -> dict:
    """One probe window: PROBE_N lookups spread over about a second."""
    lk = lookup or (lambda n: timed_lookup(c["PROBE_SERVER"], n, c["TIMEOUT_MS"]))
    ms = []
    for i in range(c["PROBE_N"]):
        ms.append(lk(c["PROBE_NAMES"][i % len(c["PROBE_NAMES"])]))
        if lookup is None:
            time.sleep(0.05)
    ms.sort()
    pct = lambda p: ms[min(len(ms) - 1, int(len(ms) * p))]
    return {"n": len(ms), "p50": round(pct(0.5), 2), "p95": round(pct(0.95), 2), "max": round(ms[-1], 2)}



# 2026-12-07 (operator: every load gate follows the measured load baseline). The same rule as the repo's
# src/common/load_baseline.py, inlined because this engine is installed on its own under /usr/local/libexec and
# cannot import the repo: max(default, 24 h median + headroom), never above max(cap, default), read from
# LOAD_BASELINE_STATE (default /var/lib/corporatetraveldc/load-baseline.json, world-readable, written every 5 min by
# scripts/load-baseline.py) at each use. Missing, stale (> 2 h), thin (< 12 samples), unreadable or corrupt -> the
# configured value, unchanged. LOAD_BASELINE_DISABLE=1 pins it. Never raises.
def baseline_bar(default: float, headroom: float, cap: float, now: float | None = None) -> float:
    try:
        if (os.environ.get("LOAD_BASELINE_DISABLE") or "").strip().lower() in ("1", "true", "yes", "on"):
            return default
        st = json.loads(Path(os.environ.get("LOAD_BASELINE_STATE",
                                            "/var/lib/corporatetraveldc/load-baseline.json")).read_text())
        med, upd = st.get("median_24h"), st.get("updated_at")
        t = time.time() if now is None else now
        if med is None or upd is None or t - float(upd) > 7200 or int(st.get("count", 0)) < 12:
            return default
        return round(min(max(float(cap), float(default)), max(float(default), float(med) + headroom)), 1)
    except Exception:
        return default


# --------------------------------------------------------------------------------------------- policy --
def target_ms(c: dict, baseline: float) -> float:
    return min(baseline + c["BUDGET_MS"], c["CAP_MS"])


def learn_baseline(st: dict, w: dict, load1: float, c: dict, quiet_load: float | None = None) -> float:
    """Median worst-lookup of up to 40 quiet windows; BASELINE_MS until there is one.

    Quiet (2026-12-07): load below max(QUIET_LOAD, the box's measured 24 h median load) -- "quiet" means at or
    below normal. With the local model resident the box idles at 25-29, so a fixed QUIET_LOAD of 6 never saw a
    quiet window and the target stayed on BASELINE_MS for good."""
    q = st.setdefault("quiet", [])
    ql = baseline_bar(c["QUIET_LOAD"], 0.0, 34.0) if quiet_load is None else quiet_load
    if load1 < ql:
        q.append(w["max"])
        del q[:-40]
    if not q:
        return float(c["BASELINE_MS"])
    s = sorted(q)
    return s[len(s) // 2]


def step(st: dict, w: dict, c: dict, baseline: float) -> tuple[int, str]:
    """(new rung, why). Rung 0 = the targets' original values; 1..len(LADDER) = tighter."""
    rung, top = st.get("rung", 0), len(c["LADDER"])
    over = w["max"] > target_ms(c, baseline)
    st["over_n"] = st.get("over_n", 0) + 1 if over else 0
    st["ok_n"] = 0 if over else st.get("ok_n", 0) + 1
    if over and st["over_n"] >= c["VIOLATE_N"] and rung < top:
        st["over_n"] = 0
        return rung + 1, f"worst lookup {w['max']} ms > target {target_ms(c, baseline):.1f} ms"
    if not over and st["ok_n"] >= c["HEALTHY_N"] and rung > 0:
        st["ok_n"] = 0
        return rung - 1, f"{c['HEALTHY_N']} healthy windows"
    return rung, ""


# ---------------------------------------------------------------------------------------------- apply --
def _read(p: Path) -> str:
    try:
        return p.read_text().strip()
    except OSError:
        return ""


def apply_rung(c: dict, st: dict, rung: int, writer=None) -> list[str]:
    """Write RUNG's cpu.weight / cpu.max to every target; remember each target's original values first. Returns
    the targets it could not write (gone, or not root)."""
    wr = writer or (lambda p, v: p.write_text(v + "\n"))
    orig = st.setdefault("orig", {})
    bad = []
    for t in c["TARGETS"]:
        d = Path(t)
        if not d.is_dir():
            bad.append(t)
            continue
        if t not in orig:
            orig[t] = {"weight": _read(d / "cpu.weight"), "max": _read(d / "cpu.max")}
        want = orig[t] if rung == 0 else {"weight": str(c["LADDER"][rung - 1]["weight"]),
                                           "max": c["LADDER"][rung - 1]["max"] or orig[t]["max"]}
        try:
            for f, v in (("cpu.weight", want["weight"]), ("cpu.max", want["max"])):
                if v and _read(d / f) != v:
                    wr(d / f, v)
        except OSError:
            bad.append(t)
    return bad


def push(c: dict, title: str, msg: str) -> None:
    if not (c["NTFY_URL"] and c["NTFY_TOPIC"]):
        return
    import urllib.request
    h = {"Title": title, "Priority": "2"}
    if c["NTFY_TOKEN_FILE"]:
        try:
            h["Authorization"] = "Bearer " + Path(c["NTFY_TOKEN_FILE"]).read_text().strip()
        except OSError:
            pass
    try:
        urllib.request.urlopen(urllib.request.Request(f"{c['NTFY_URL'].rstrip('/')}/{c['NTFY_TOPIC']}",
                                                      data=msg.encode()[:1000], headers=h), timeout=10)
    except Exception:
        pass


def _write_json(p: Path, obj: dict, group: str, mode: int) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1))
    os.chmod(tmp, mode)
    if os.geteuid() == 0:
        import grp
        os.chown(tmp, 0, grp.getgrnam(group).gr_gid)
    os.replace(tmp, p)


def once(c: dict, st: dict, now: float, lookup=None, load=None, writer=None, notify=None) -> dict:
    """One window, one decision. Returns the report."""
    w = window(c, lookup)
    load1 = (load or (lambda: os.getloadavg()[0]))()
    base = learn_baseline(st, w, load1, c)
    rung, why = step(st, w, c, base)
    bad = []
    if rung != st.get("rung", 0):
        bad = apply_rung(c, st, rung, writer)
        st.setdefault("changes", []).append({"at": now, "from": st.get("rung", 0), "to": rung, "why": why})
        del st["changes"][:-50]
        st["rung"] = rung
    elif rung > 0:
        bad = apply_rung(c, st, rung, writer)     # re-assert: a reload of the target's own unit may have reset it
    if st.get("rung", 0) == 0:
        st.pop("orig", None)                      # at rung 0 the targets hold their own values: capture fresh next time
    over = w["max"] > target_ms(c, base)
    if (over and rung == len(c["LADDER"]) and st.get("over_n", 0) >= 4
            and ("noticed" not in st or now - st["noticed"] >= 3600)):
        st["noticed"] = now
        (notify or push)(c, "DNS latency over target at the lowest rung",
                         f"worst cached lookup {w['max']} ms > target {target_ms(c, base):.1f} ms (baseline {base} ms) "
                         f"at load {load1:.1f}, with the model server already at the tightest CPU rung")
    st["last"] = {"at": now, "load1": round(load1, 2), "window": w, "baseline_ms": base,
                  "target_ms": round(target_ms(c, base), 2), "rung": st.get("rung", 0), "over": over, "unwritable": bad}
    return st["last"]


def run(c: dict) -> int:
    sp, rp = Path(c["STATE"]), Path(c["REPORT"])
    try:
        st = json.loads(sp.read_text())
    except (OSError, ValueError):
        st = {}
    stop = {"now": False}
    signal.signal(signal.SIGTERM, lambda *a: stop.update(now=True))
    signal.signal(signal.SIGINT, lambda *a: stop.update(now=True))
    try:
        while not stop["now"]:
            rep = once(c, st, time.time())
            _write_json(sp, st, "root", 0o600)
            _write_json(rp, {**rep, "changes": st.get("changes", [])[-10:]}, c["READ_GROUP"], 0o640)
            for _ in range(c["INTERVAL_S"]):
                if stop["now"]:
                    break
                time.sleep(1)
    finally:
        apply_rung(c, st, 0)                     # the targets get their own values back, whatever happened
        st["rung"] = 0
        _write_json(sp, st, "root", 0o600)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("run", "probe", "status"))
    ap.add_argument("--conf", default="/etc/ctdc-dnslat/dnslat.conf")
    a = ap.parse_args(argv)
    try:
        c = parse_conf(Path(a.conf).read_text())
    except (OSError, ConfError) as e:
        print(f"dns-latency: config: {e}", file=sys.stderr)
        return 2
    if a.cmd == "status":
        p = Path(c["REPORT"])
        print(p.read_text() if p.exists() else "dns-latency: no report yet")
        return 0
    if a.cmd == "probe":
        w = window(c)
        print(f"dns-latency: load {os.getloadavg()[0]:.1f}  n={w['n']}  p50={w['p50']}  p95={w['p95']}  max={w['max']} ms")
        return 0
    return run(c)


if __name__ == "__main__":
    sys.exit(main())
