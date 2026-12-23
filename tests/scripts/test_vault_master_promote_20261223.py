"""2026-12-23 (operator: "make sure all scheduled tasks are reconciled not just that one"): the vault master promoter
and its sentinel (scripts/vault-master-promote.py). Why: the backing ledger stopped at its 10-21 entries with nine
filed batches waiting, and the casebook at G29/D19/P42 with contributions to G60/D31/P78; a promoter spec waited on a
decision for two weeks while nothing reported the gap. These tests use synthetic entries only (no network, no vault)."""
from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("vmp", ROOT / "scripts/vault-master-promote.py")
vmp = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(vmp)
ET = ZoneInfo("America/New_York")

FM = "---\naccount: example-agent\ntask: example\n---\n---\nauthor: example-agent\n---\n\n"
LEDGER_MASTER = """# Ledger

## Entries

### 2026-01-05 · [backs: Example A] · standing
- **Item:** an old entry already in the master.
- **Surfaced in:** weekly digest 2026-01-05.
"""
BATCH_1 = FM + """### 2026-01-12 · [backs: Example B] · standing
- **Item:** first new entry.
- **Surfaced in:** weekly digest 2026-01-12.

### 2026-01-12 · [backs: Example C] · pre-pub
- **Item:** second new entry.
- **Surfaced in:** weekly digest 2026-01-12.
"""
BATCH_OLD = FM + """### 2026-01-05 · [backs: Example A] · standing
- **Item:** an old entry already in the master.
- **Surfaced in:** weekly digest 2026-01-05.
"""
CASE_MASTER = """# Casebook

## A. Guardrails

**G1. A first guardrail (2026-01-01).** Text.
*Lesson:* one.

## C. Pitfalls

**P1. A first pitfall (2026-01-02).** Text.
*Lesson:* two.
"""
CASE_BOLD = FM + """# Supplement

| No. | Title |
|---|---|
| **G2** | indexed only |

## A. Guardrails

**G2. Second guardrail (2026-01-10).** Body line.
*Lesson:* keep.

### B. Development examples

**D1. First development (2026-01-10).** Body.

## C. Pitfalls

**P2. Second pitfall (2026-01-10).** Body.
"""
CASE_HEADING = FM + """# Entries numbered 2026-01-11

## G3. Third guardrail, heading style

**What happened.** Something.

- a list line

## P3 (pitfall): heading style with a colon

Body.
"""
CASE_PROOF = FM + "# Guardrail proof\n\nA proof of an existing rule, with no number yet.\n"


def c(name, text):
    return {"name": name, "text": text, "submitted": vmp.stamp_of(name)}


def test_front_matter_blocks_are_stripped():
    assert vmp.strip_front_matter(FM + "body\n") == "body\n"


def test_ledger_ids_are_stable_and_change_with_text():
    a = vmp.split_dated(BATCH_1)
    b = vmp.split_dated(BATCH_1.replace("\n", "\n\n"))      # whitespace only
    assert [i for i, _ in a] == [i for i, _ in b]
    assert len(a) == 2 and all(i.startswith("BL-2026-01-12-") for i, _ in a)
    assert a[0][0] != a[1][0]
    changed = vmp.split_dated(BATCH_1.replace("first new", "edited"))
    assert changed[0][0] != a[0][0]


def test_ledger_plan_skips_entries_already_in_the_master():
    p = vmp.plan_master(LEDGER_MASTER, [c("20260112T130000Z-b1.md", BATCH_1), c("20260105T130000Z-old.md", BATCH_OLD)],
                        "dated-heading")
    assert len(p["pending"]) == 2
    assert p["sources"] == ["20260112T130000Z-b1.md"]


def test_apply_is_append_only_and_rerun_safe():
    p = vmp.plan_master(LEDGER_MASTER, [c("20260112T130000Z-b1.md", BATCH_1)], "dated-heading")
    block = vmp.compose_block("backing-ledger", p, "dated-heading", "2026-01-20 14:00Z")
    new = LEDGER_MASTER.rstrip("\n") + "\n" + block
    assert new.startswith(LEDGER_MASTER.rstrip("\n"))          # existing text unchanged, not reordered
    assert new.count("<!-- promoted-id: BL-2026-01-12-") == 2
    again = vmp.plan_master(new, [c("20260112T130000Z-b1.md", BATCH_1)], "dated-heading")
    assert again["pending"] == []                              # a second run appends nothing


def test_casebook_splitter_reads_bold_and_heading_entries_and_skips_tables():
    ids = [i for i, _ in vmp.split_casebook(CASE_BOLD)]
    assert ids == ["G2", "D1", "P2"]                          # the table row `| **G2** |` is not an entry
    g2 = dict(vmp.split_casebook(CASE_BOLD))["G2"]
    assert "### B." not in g2 and "*Lesson:* keep." in g2
    h = dict(vmp.split_casebook(CASE_HEADING))
    assert list(h) == ["G3", "P3"]
    assert "a list line" in h["G3"] and "P3" not in h["G3"]


def test_casebook_plan_orders_by_section_and_number_and_reports_unnumbered():
    p = vmp.plan_master(CASE_MASTER, [c("20260111T000000Z-h.md", CASE_HEADING), c("20260110T000000Z-b.md", CASE_BOLD),
                                      c("20260112T000000Z-proof.md", CASE_PROOF)], "casebook-number")
    assert [e["id"] for e in p["pending"]] == ["G2", "G3", "D1", "P2", "P3"]
    assert p["unnumbered"] == ["20260112T000000Z-proof.md"]
    block = vmp.compose_block("casebook", p, "casebook-number", "2026-01-20 14:00Z")
    assert block.index("### A. Guardrails") < block.index("### B. Development") < block.index("### C. Pitfalls")
    assert "#### G3. Third guardrail" in block                 # its heading moved down two levels
    new = CASE_MASTER.rstrip("\n") + "\n" + block
    assert vmp.plan_master(new, [c("20260110T000000Z-b.md", CASE_BOLD)], "casebook-number")["pending"] == []


def test_casebook_later_file_wins_for_a_repeated_number():
    v1 = FM + "**G2. Draft wording (2026-01-10).** Old.\n"
    v2 = FM + "**G2. As built (2026-01-11).** New.\n"
    p = vmp.plan_master(CASE_MASTER, [c("20260111T000000Z-v2.md", v2), c("20260110T000000Z-v1.md", v1)],
                        "casebook-number")
    assert len(p["pending"]) == 1 and "As built" in p["pending"][0]["text"]
    assert p["superseded"] == [("G2", "20260110T000000Z-v1.md", "20260111T000000Z-v2.md")]


def test_lag_rule_is_seven_days_from_filing():
    p = vmp.plan_master(LEDGER_MASTER, [c("20260112T130000Z-b1.md", BATCH_1)], "dated-heading")
    filed = datetime(2026, 1, 12, 13, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    assert vmp.lagging(p, filed + 6.9 * 86400, 7) == []
    assert len(vmp.lagging(p, filed + 7.1 * 86400, 7)) == 2


def test_registry_gaps_match_full_or_short_timer_names():
    text = "corporatetraveldc-backup-freshness.timer every 6 h\nvault-master-sentinel: every 3 h\n"
    timers = ["corporatetraveldc-backup-freshness.timer", "corporatetraveldc-vault-master-sentinel.timer",
              "corporatetraveldc-example-unlisted.timer"]
    assert vmp.registry_gaps(timers, text) == ["corporatetraveldc-example-unlisted.timer"]


def test_push_once_a_day_and_never_in_a_quiet_window():
    quiet = vmp.load_quiet_window()
    def et(y, mo, d, h, mi=0):
        return datetime(y, mo, d, h, mi, tzinfo=ET).timestamp()
    # EDT date and EST date: 21:00-22:00 and 05:00-06:00 local are held
    for day in ((2026, 7, 15), (2026, 1, 15)):
        assert not vmp.push_due({}, et(*day, 21, 30), quiet)
        assert not vmp.push_due({}, et(*day, 5, 30), quiet)
        assert vmp.push_due({}, et(*day, 22, 5), quiet)
        assert vmp.push_due({}, et(*day, 6, 5), quiet)
    t = et(2026, 1, 15, 12)
    assert not vmp.push_due({"last_push": t - 3600}, t, quiet)
    assert vmp.push_due({"last_push": t - 25 * 3600}, t, quiet)


def test_lag_kind_is_registered():
    from common import push_policy_registry as reg
    assert reg.resolve("platform_ops", "vault_master_lag") is not None


def test_sentinel_units_exist_and_never_catch_up_a_storm():
    unit = (ROOT / ".config/systemd/user/corporatetraveldc-vault-master-sentinel.service").read_text()
    timer = (ROOT / ".config/systemd/user/corporatetraveldc-vault-master-sentinel.timer").read_text()
    assert "vault-master-promote.py sentinel" in unit and "OnFailure=" in unit
    assert "Persistent=false" in timer
