"""
tests/scripts/test_long_runner_lock_contract.py

2026-10-04: every Quadlet that takes the box-wide long-runner lock
(/var/lib/corporatetraveldc/llama-pool/long-runner-unit.lock) must bound
its queue wait. The 2026-10-02 second-brain-daily hang (97b9075) was a
bare `flock` with no -w: four ~1h siblings held the lock back-to-back,
the unit queued for 43 min, and systemd killed the flock at
TimeoutStartSec -- the queue wait had eaten the run budget. ops-brief
died the same way the same night. This test is parameterised over the
live set of lock-taking quadlets so a future unit cannot ship with a
bare flock again.

Contract (per unit):
  * Exec= uses `flock ... -w <N>` (bounded wait)
  * `-E 75` + `SuccessExitStatus` containing 75 (97b9075 form); the sh -c
    exit-1 wrapper is no longer accepted (parity audit 2026-10-15: it also
    hid the job's own exit 1)
  * TimeoutStartSec >= wait + run budget, where the run budget is the
    pre-existing figure recorded in the unit's own comment; we assert the
    weaker, mechanical part: TimeoutStartSec > wait.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
QUADLET_DIR = REPO / ".config/containers/systemd"
LOCK = "/var/lib/corporatetraveldc/llama-pool/long-runner-unit.lock"
# 2026-10-20 (operator): the briefs that may be promoted to the hot lane on contention.
# Reports, daily watches and digests stay long-lane only.
OPERATIONAL_BRIEFS = {"corporatetraveldc-ops-brief", "corporatetraveldc-ep-advance"}
# 2026-12-19: units that take the lock inside the skill, around the model call only (not for the whole run), with the
# skill file that does it. The same bounded wait applies, checked in the skill.
IN_SKILL_LOCK = {"corporatetraveldc-transport-pattern-digest": "src/poller/skills/transport_pattern_digest.py"}


def _lock_taking_quadlets() -> list[Path]:
    return sorted(p for p in QUADLET_DIR.glob("*.container") if LOCK in p.read_text())


def _field(text: str, key: str) -> str | None:
    m = re.search(rf"^{re.escape(key)}=(.*)$", text, re.M)
    return m.group(1).strip() if m else None


class LongRunnerLockContract(unittest.TestCase):
    def test_at_least_the_known_set_is_present(self):
        names = {p.stem for p in _lock_taking_quadlets()}
        # If this shrinks, a unit silently stopped taking the lock -- check why.
        self.assertGreaterEqual(len(names), 17, names)
        self.assertIn("corporatetraveldc-second-brain-daily", names)
        self.assertIn("corporatetraveldc-ops-brief", names)

    def test_every_lock_taking_quadlet_bounds_its_wait(self):
        for p in _lock_taking_quadlets():
            with self.subTest(unit=p.stem):
                text = p.read_text()
                exec_line = _field(text, "Exec")
                self.assertIsNotNone(exec_line, "no Exec=")
                if "src/common/brief_lane.py" in exec_line:
                    # 2026-10-20: operational briefs wait in common/brief_lane.py (long lane,
                    # hot-lane promotion on contention); same bounded wait, same exit 75.
                    self.assertIn(p.stem, OPERATIONAL_BRIEFS, "only operational briefs may promote")
                    self.assertTrue(exec_line.startswith("scripts/verified-exec.sh python3 "),
                                    "the src/ integrity check must run before the lane wait")
                    budget = int(float(re.search(r"--budget\s+(\d+(?:\.\d+)?)", exec_line).group(1)))
                    self.assertGreater(int(_field(text, "TimeoutStartSec")), budget)
                    self.assertIn("75", (_field(text, "SuccessExitStatus") or "").split())
                    continue
                if p.stem in IN_SKILL_LOCK:
                    # 2026-12-19: the lock is taken in-skill around the model call. The integrity check runs first,
                    # the wait is bounded in the skill, and the unit limit exceeds that wait.
                    self.assertTrue(exec_line.startswith("scripts/verified-exec.sh python3 "))
                    self.assertNotIn("flock", exec_line)
                    src = (REPO / IN_SKILL_LOCK[p.stem]).read_text()
                    self.assertIn(LOCK, src)
                    self.assertIn("fcntl.LOCK_EX | fcntl.LOCK_NB", src)
                    wait = int(re.search(r"^LANE_WAIT_S = (\d+)", src, re.M).group(1))
                    self.assertGreater(int(_field(text, "TimeoutStartSec")), wait)
                    continue
                m = re.search(r"flock\b[^;']*?-w\s+(\d+)", exec_line)
                self.assertIsNotNone(m, f"bare flock (no -w) in Exec=: {exec_line[:120]}")
                wait = int(m.group(1))
                self.assertGreater(wait, 0)

                timeout = _field(text, "TimeoutStartSec")
                self.assertIsNotNone(timeout, "no TimeoutStartSec=")
                self.assertGreater(int(timeout), wait,
                                   "TimeoutStartSec must exceed the lock wait, else the queue "
                                   "wait alone can trip the start timeout (the 2026-10-02 hang)")

                # (parity audit 2026-10-15) -E 75 is the only accepted form.
                # The sh -c wrapper that mapped flock's exit 1 (gave up) to
                # exit 0 also swallowed the skill's own exit 1 (a real
                # failure) as a "skip" -- transport-pattern-digest, until
                # 2026-10-15.
                self.assertIn("-E 75", exec_line,
                              "lock give-up must exit 75 (flock -E 75), distinct from a "
                              "job's own exit 1")
                ses = _field(text, "SuccessExitStatus") or ""
                self.assertIn("75", ses.split(),
                              "-E 75 without SuccessExitStatus=75: a lock give-up would "
                              "be a unit failure (page) instead of a clean skip")
                self.assertNotIn("1", ses.split(),
                                 "SuccessExitStatus must not include 1: that hides real failures")
                self.assertNotRegex(exec_line, r'\[ "\$rc" -eq 1 \]',
                                    "an exit-1 -> 0 wrapper hides the job's real failures")


if __name__ == "__main__":
    unittest.main()


class TransportPatternDigestBudget(unittest.TestCase):
    """2026-10-06: killed at 28m14s -- TimeoutStartSec=1600 never grew when
    `flock -w 1200` was added, so lock wait + its measured run (mining up to
    ~1000s + 420s gates + 600s digest call) could not fit."""

    def test_timeout_covers_wait_plus_measured_run(self):
        # 2026-12-19: the lane wait is now in-skill and takes only what is left after mining (measured 1,419 s), so the
        # unit limit must cover mining, the model call and the write margin; the wait shrinks to fit.
        text = (QUADLET_DIR / "corporatetraveldc-transport-pattern-digest.container").read_text()
        src = (REPO / "src/poller/skills/transport_pattern_digest.py").read_text()
        model = int(re.search(r"^MODEL_TIMEOUT_S = (\d+)", src, re.M).group(1))
        margin = int(re.search(r"^WRITE_MARGIN_S = (\d+)", src, re.M).group(1))
        self.assertGreaterEqual(int(_field(text, "TimeoutStartSec")), 1419 + model + margin)
