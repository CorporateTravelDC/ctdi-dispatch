#!/usr/bin/env python3
"""scripts/ladd_intake_report.py -- the ntfy text for the LADD intake watcher (operator 2026-12-22).

scripts/ladd-intake-watch.sh calls this file for every alert it sends. Every message is built here from fixed text
and integers only. A file name, an identifier or a hash never goes into a message or the journal.

  ladd_intake_report.py report --rc RC --out FILE --intake N --hold-cmd CMD
      Parse the output of scripts/import-ladd.sh (FILE: the watcher's private tmpfs copy) and send the success or
      the failure alert. Print one line of counts for the journal.
  ladd_intake_report.py notice CODE [--count N] [--hold-cmd CMD]
      Send one of the fixed notices (CODES below).

Only the import's own summary lines are read ("[import-ladd-filter] ...", "[ladd-lookaside] ...", "ledger: ...",
"== N." step lines, "!!" stop lines). The parser keeps integers and fixed labels, never the text of a line.

Delivery: common.ntfy_push.send (config.ntfy_url(): the hard-set address, 2026-12-21) on the ops topic
(NTFY_OPS_TOPIC, default ops-health), registered push-policy kinds platform_ops/ladd_intake_*. Run it through
scripts/with-dispatch-env.sh so the token is loaded. Test hook: LADD_INTAKE_OUTBOX=DIR writes each message as a
JSON file in DIR instead of sending it.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

MAX_BODY = 1000          # far under ntfy_push's 60000-byte cap; a phone screen, not a log

# Step names from scripts/import-ladd.sh's own "== N." lines (fixed text; the lines themselves are not forwarded).
STEPS = {
    "0": "home-folder copies to the RAM intake",
    "1": "encrypt the intake",
    "2": "stamp-only comparison and import",
    "3": "look-aside check",
    "4": "crypto-erase",
    "5": "ledger of the home-folder copies and fstrim",
}

# Known stop causes: (pattern on a line of the import output, fixed label). The label is sent, never the line.
CAUSES = [
    (re.compile(r"REFUSED"), "the import refused before it wrote anything"),
    (re.compile(r"LOOK-ASIDE CHECK FAILED|\[ladd-lookaside\] LOOK-ASIDE CHECK FAILED"),
     "the look-aside check failed (the intake is crypto-erased; supply the files again)"),
    (re.compile(r"did not come back within"), "the poller container did not come back in time"),
    (re.compile(r"relay-wait-load: .*stop"), "the load wait timed out"),
    (re.compile(r"intake not empty after the erase"), "the intake was not empty after the erase"),
    (re.compile(r"is not on tmpfs"), "the intake folder is not on tmpfs"),
    (re.compile(r"cannot tell the role of"), "a file name has no role (Industry, Source or remove)"),
    (re.compile(r"no \.txt files in"), "the intake held no .txt file"),
    (re.compile(r"ledger entry for the ~/ copies was NOT written"), "the ledger entry for the home-folder copies failed"),
    (re.compile(r"import ledger chain: BROKEN"), "the import ledger chain is BROKEN"),
]

NOTICES = {
    # code: (kind, title, body template)
    "wait-filter": ("wait", "LADD intake: waiting for a filter file",
                    "The RAM intake holds {count} file(s), but none is an Industry or Source filter file. "
                    "A remove-only drop waits. Copy the filter file in, and the import starts."),
    "refuse-names": ("fail", "LADD intake: not imported",
                     "The RAM intake holds {count} file(s) that the import cannot take: a name without .txt, or a "
                     ".txt name with no role (Industry, Source or remove). Nothing was imported or erased. "
                     "Rename or remove those files, then copy the set in again."),
    "refuse-home": ("fail", "LADD intake: not imported",
                    "{count} LADD_* file(s) from the last 2 days are in the home folder. The import would take them "
                    "too, and that step needs sudo and a terminal. Nothing was imported. Run it by hand: "
                    "bash /srv/ctdc-ea/rl"),
    "settle-timeout": ("fail", "LADD intake: copy did not settle",
                       "The RAM intake kept changing for {count} min. Nothing was imported. When the copy is "
                       "complete, start the import: {hold_cmd}"),
    "guard": ("fail", "LADD intake: not imported",
              "The checkout's scripts/import-ladd.sh is missing, lacks the relist rule, or does not match the "
              "signed manifest. Nothing was imported; the {count} file(s) stay in the RAM intake. "
              "Check the checkout, then: {hold_cmd}"),
    "load": ("fail", "LADD intake: load too high",
             "The load stayed above the relay gate for {count} min. Nothing was imported; the files stay in the "
             "RAM intake. Start it again later: {hold_cmd}"),
    "held": ("wait", "LADD intake: held",
             "New files arrived, but auto-import is held after a failed run. The intake holds {count} file(s). "
             "Clear the hold and import: {hold_cmd}"),
    "crashed": ("fail", "LADD intake watcher stopped",
                "The watcher stopped during the import (exit {count}): a timeout or a signal. Auto-import is "
                "HELD. Check the intake before you run it again. Clear the hold and import: {hold_cmd}"),
}

PRIORITY = {"ok": 3, "fail": 4, "wait": 3}


def _last(pattern: str, text: str):
    m = None
    for m in re.finditer(pattern, text, flags=re.M):
        pass
    return m


def parse(text: str) -> dict:
    """Integers and fixed labels from the import's own summary lines. Never a name or a hash."""
    d: dict = {}
    m = _last(r"\[import-ladd-filter\] faa_ladd_aircraft: (\d+) -> (\d+) entries", text)
    if m:
        d["before"], d["after"] = int(m.group(1)), int(m.group(2))
    m = _last(r"\[import-ladd-filter\] vs loaded table: \+(\d+) new", text)
    if m:
        d["added"] = int(m.group(1))
    m = _last(r"\[import-ladd-filter\] removals: (\d+) recorded, (\d+) deleted from faa_ladd_aircraft this run", text)
    d["removed"] = int(m.group(2)) if m else 0
    m = _last(r"\[import-ladd-filter\] relisted after a removal: (\d+) \(pending (\d+), confirmed (\d+), "
              r"cautionary (\d+)\); removed again after a relist: (\d+)", text)
    if m:
        d["relisted"], d["pending"], d["confirmed"], d["cautionary"], d["removed_again"] = map(int, m.groups())
    m = _last(r"\[import-ladd-filter\] removed, then listed again in a later week: \d+ \(.*?\); "
              r"same-week clashes (\d+) \((fail|protect)\)", text)
    if m:
        d["same_week"], d["same_week_mode"] = int(m.group(1)), m.group(2)
    m = _last(r"\[ladd-lookaside\] LOOK-ASIDE CHECK (PASSED|FAILED)", text)
    if m:
        d["lookaside"] = m.group(1)
    m = _last(r"^\[import-ladd-filter\] ledger: seq (\d+) ", text)
    if m:
        d["import_seq"] = int(m.group(1))
    m = _last(r"ledger: ladd-source-deleted seq (\d+) for import seq (\d+)", text)
    if m:
        d["deletion_seq"] = int(m.group(1))
    m = _last(r"import ledger chain: (intact|BROKEN)", text)
    if m:
        d["chain"] = m.group(1)
    d["erased"] = bool(re.search(r"^== 4\. Crypto-erase", text, flags=re.M)) and "import-ladd.sh complete" in text
    d["complete"] = "import-ladd.sh complete" in text
    m = _last(r"^== (\d)\.", text)
    d["step"] = m.group(1) if m else None
    causes = [label for rx, label in CAUSES if rx.search(text)]
    if re.search(r"^!! ", text, flags=re.M) and not causes:
        causes.append("a stop line (!!) in the import output")
    d["causes"] = causes
    return d


def _n(d: dict, k: str) -> str:
    return str(d[k]) if isinstance(d.get(k), int) else "?"


def _held(d: dict):
    """Aircraft a removal file named that stay protected: cautionary (same-week protect included) plus pending."""
    if isinstance(d.get("cautionary"), int) and isinstance(d.get("pending"), int):
        return d["cautionary"] + d["pending"]
    return None


def success(d: dict, intake: int, replay: bool = False) -> tuple[str, str]:
    # operator 2026-12-29: the numbers lead, in the title too, so the alert stands out among the other pushes
    held = _held(d)
    held_s = str(held) if held is not None else "?"
    tag = f" (replay of import seq {_n(d, 'import_seq')})" if replay else ""
    title = (f"LADD import OK{tag}: {_n(d, 'before')} -> {_n(d, 'after')} "
             f"(+{_n(d, 'added')} -{_n(d, 'removed')}, {held_s} held)")
    lines = [
        f"Previous list: {_n(d, 'before')}. Current list: {_n(d, 'after')}.",
        f"Added: {_n(d, 'added')}. Removed: {_n(d, 'removed')}.",
    ]
    sw = _n(d, "same_week")
    lines.append(f"Held (named by a removal file, still protected): {held_s}. Cautionary: {_n(d, 'cautionary')}, "
                 f"of which same-week protect: {sw}. Pending a second import week: {_n(d, 'pending')}.")
    if "relisted" in d:
        lines.append(f"Relisted after a removal: {d['relisted']} (confirmed {d['confirmed']}). "
                     f"Removed again after a relist: {d['removed_again']}.")
    lines.append(f"Look-aside check: {d.get('lookaside', 'NOT SEEN')}.")
    lines.append(f"Crypto-erase: {'done' if d.get('erased') else 'NOT SEEN'}. Intake now holds {intake} file(s).")
    lines.append(f"Ledger: import seq {_n(d, 'import_seq')}, deletion seq {_n(d, 'deletion_seq')}, "
                 f"chain {d.get('chain', 'NOT SEEN')}.")
    lines.append("Delete the phone copies yourself.")
    return title, _cap("\n".join(lines))


def failure(d: dict, rc: int, intake: int, hold_cmd: str, same_week: str = "protect") -> tuple[str, str]:
    step = d.get("step")
    where = f"step {step} ({STEPS.get(step, 'unknown step')})" if step is not None else "before step 1"
    lines = [f"LADD import FAILED: exit {rc} at {where}."]
    if rc == 3 and same_week == "protect":
        # operator 2026-12-29: the watcher runs with --same-week protect, so a same-week clash no longer stops it
        lines.append("One file in two roles, or one file under two dates: nothing was written. "
                     "The files are back in the RAM intake. Replace the wrong file, then clear the hold.")
    elif rc == 3:
        lines.append("Same-week removal and listing, or one file in two roles: nothing was written. "
                     "The files are back in the RAM intake.")
    for c in d.get("causes", []):
        lines.append(f"Cause: {c}.")
    lines.append(f"Intake now holds {intake} file(s).")
    lines.append("Auto-import is HELD: new files do not start a run.")
    lines.append(f"Clear the hold and import: {hold_cmd}")
    lines.append("Or run it by hand (a success clears the hold): bash /srv/ctdc-ea/rl"
                 + (" --same-week protect (keeps those aircraft protected)" if rc == 3 and same_week != "protect"
                    else ""))
    return f"LADD import FAILED: exit {rc}, auto-import HELD", _cap("\n".join(lines))


def notice(code: str, count: int, hold_cmd: str) -> tuple[str, str, str]:
    kind, title, body = NOTICES[code]
    return kind, title, _cap(body.format(count=count, hold_cmd=hold_cmd))


def _cap(s: str) -> str:
    b = s.encode("utf-8")
    return s if len(b) <= MAX_BODY else b[:MAX_BODY - 3].decode("utf-8", errors="ignore") + "..."


def deliver(kind: str, title: str, body: str) -> bool:
    run = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.getpid()}"
    outbox = os.environ.get("LADD_INTAKE_OUTBOX")
    if outbox:
        p = Path(outbox) / f"{run}-{kind}.json"
        p.write_text(json.dumps({"kind": kind, "title": title, "body": body, "priority": PRIORITY[kind]}))
        return True
    try:
        from common import config, ntfy_push
        topic = config.get("NTFY_OPS_TOPIC", "ops-health") or "ops-health"
        return bool(ntfy_push.send(topic=topic, message=body, title=title, priority=PRIORITY[kind],
                                   tags="lock" if kind == "ok" else "warning",
                                   kind=f"ladd_intake_{kind}", vertical="platform_ops", entity="ladd-intake",
                                   detail={"state": kind, "run": run}))
    except Exception as e:  # noqa: BLE001 -- report the class only; the alert must never take the watcher down
        print(f"ladd-intake: ntfy send failed ({type(e).__name__})")
        return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="LADD intake watcher alerts (counts only)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report")
    r.add_argument("--rc", type=int, required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--intake", type=int, required=True)
    r.add_argument("--hold-cmd", required=True)
    r.add_argument("--same-week", choices=("protect", "fail"), default="protect")
    r.add_argument("--replay", action="store_true",
                   help="resend the alert of a finished run from its log (operator 2026-12-29); the title says so")
    n = sub.add_parser("notice")
    n.add_argument("code", choices=sorted(NOTICES))
    n.add_argument("--count", type=int, default=0)
    n.add_argument("--hold-cmd", default="")
    a = ap.parse_args(argv)
    if a.cmd == "report":
        text = Path(a.out).read_text(errors="replace")
        d = parse(text)
        ok = a.rc == 0 and d["complete"]
        title, body = success(d, a.intake, a.replay) if ok else failure(d, a.rc, a.intake, a.hold_cmd, a.same_week)
        sent = deliver("ok" if ok else "fail", title, body)
        print(f"ladd-intake: {'OK' if ok else 'FAILED'}{' replay' if a.replay else ''} rc={a.rc} step={d.get('step')} "
              f"before={_n(d, 'before')} after={_n(d, 'after')} added={_n(d, 'added')} removed={_n(d, 'removed')} "
              f"relisted={_n(d, 'relisted')} cautionary={_n(d, 'cautionary')} pending={_n(d, 'pending')} "
              f"same_week={_n(d, 'same_week')} lookaside={d.get('lookaside', '-')} "
              f"erased={'yes' if d.get('erased') else 'no'} import_seq={_n(d, 'import_seq')} "
              f"intake_files={a.intake} alert={'sent' if sent else 'NOT sent'}")
        return 0 if ok else 1
    kind, title, body = notice(a.code, a.count, a.hold_cmd)
    sent = deliver(kind, title, body)
    print(f"ladd-intake: notice {a.code} count={a.count} alert={'sent' if sent else 'NOT sent'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
