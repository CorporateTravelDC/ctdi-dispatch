"""Automatic promotion of operator-approved lane spec changes (2026-12-25): second_brain/spec_promote.py holds the
rules, scripts/vault-master-promote.py `spec` does the work. Synthetic documents; no network, no vault."""
from __future__ import annotations

import contextlib
import importlib.util
import json
from pathlib import Path

import pytest

from second_brain import spec_promote as sp

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("vmp_spec", ROOT / "scripts/vault-master-promote.py")
vmp = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(vmp)

WHEN = "2026-12-25 18:00Z"
DOC = "# Spec\n\n## 1. Logic\n\nOne rule.\n\n## 2. Lanes\n\n**A. First.** Text.\n\n## 4. Hard\n\nNever.\n"
TARGET = {"path": "x/SPEC.md", "auto": True, "protected": ["## 4. Hard"]}
OK = "transcript 2026-12-25 'yes, let's add that'"


def block(text="**B. Second.** New.", id="lane-b", approval=OK, section="## 2. Lanes", mode="add", extra=""):
    return (f'<!-- spec-change: id={id} target=spec section="{section}" mode={mode}\n     approval="{approval}" {extra} -->\n'
            f"{text}\n<!-- /spec-change -->\n")


def run(text, auto=True, done=None, target=TARGET, doc=DOC):
    return sp.plan(sp.parse_changes(text, "f.md"), {"spec": target}, {"spec": doc}, done or {}, WHEN, auto)


def test_an_approved_addition_lands_at_the_end_of_its_section_with_its_receipt():
    new = run(block())["docs"]["spec"]
    assert new.index("**A. First.**") < new.index("**B. Second.** New.") < new.index("## 4. Hard")
    assert f"approval: {OK}" in new and "promoted-id: lane-b" in new
    assert new.replace(new[new.index("<!-- promoted"):new.index("## 4. Hard")], "") == DOC      # nothing else moved


def test_replace_needs_the_old_text_exactly_once():
    good = run(block("One rule.\n<!-- with -->\nTwo rules.", section="## 1. Logic", mode="replace"))
    assert "Two rules." in good["docs"]["spec"] and "One rule." not in good["docs"]["spec"]
    bad = run(block("Other.\n<!-- with -->\nTwo rules.", section="## 1. Logic", mode="replace"))
    assert bad["docs"] == {} and bad["waiting"][0][1] == "refused"


@pytest.mark.parametrize("approval,why", [
    ("", "no approval receipt"),
    ("the operator agreed", "incomplete"),
    ("transcript 2026-12-25", "incomplete"),
    ("transcript 2026-12-26 'yes, add that'", "future"),
    ("board 2026-12-25 'yes, add that'", "brd- id"),
])
def test_no_complete_receipt_means_queued(approval, why):
    r = run(block(approval=approval))
    assert r["promoted"] == [] and r["docs"] == {}
    assert r["waiting"][0][1] == "queued" and why in r["waiting"][0][2]


@pytest.mark.parametrize("kw", [
    {"section": "## 4. Hard"}, {"section": "## 9. None"}, {"text": ""}, {"text": "## New section\ntext"},
    {"text": "a <!-- b --> c"}, {"id": "Bad Id"}, {"mode": "delete"}, {"text": "x" * 9000},
])
def test_refused_even_with_a_receipt(kw):
    r = run(block(**kw))
    assert r["docs"] == {} and r["waiting"][0][1] == "refused"


def test_a_target_that_is_not_auto_waits_for_the_operators_own_run():
    t = {**TARGET, "auto": False}
    assert run(block(), target=t)["waiting"][0][1] == "operator"
    assert run(block(), target=t, auto=False)["promoted"]


def test_promoted_once_never_again_even_after_the_operator_removes_it():
    sha = sp.parse_changes(block())[0]["sha"]
    assert run(block(), done={"lane-b": sha}) == {"promoted": [], "waiting": [], "docs": {}}
    assert run(block("Other text."), done={"lane-b": sha})["waiting"][0][1] == "refused"
    first = run(block())["docs"]["spec"]
    assert run(block(), doc=first)["docs"] == {}


def test_an_example_in_a_code_fence_is_not_a_change():
    assert sp.parse_changes("```\n" + block() + "```\n") == []
    assert [c["id"] for c in sp.parse_changes("```html\n" + block() + "```\n\n" + block(id="real-one"))] == ["real-one"]


def test_rss_context_uses_an_existing_category_and_only_suggests_a_new_one():
    ch = sp.parse_changes(block(extra='genre=known terms="coach carrier"') + block(id="lane-c", extra="genre=new")
                          + block(id="lane-d", extra='terms="odd term"') + block(id="lane-e"))
    ctx = {}
    lines = sp.add_lane_context(ctx, ch, lambda g: {"id": g} if g == "known" else None, lambda t: "", WHEN)
    assert list(ctx) == ["known"] and ctx["known"][0]["terms"] == ["coach carrier"]
    assert len(lines) == 2 and "suggested new RSS category 'new'" in lines[0] and "lane-d" in lines[1]


# -- the command -------------------------------------------------------------------------------------------------------

BOX = "ctdc-agent-example"


@pytest.fixture
def vault(monkeypatch, tmp_path):
    monkeypatch.setenv("NEXTCLOUD_ADMIN_USER", "test-placeholder")   # import-time guard only; no request is made
    import second_brain.index_db as idx
    from shared import news_lanes
    files = {"m/SPEC.md": DOC, "m/RULES.md": "# R\n\n## Style\n\nA.\n"}
    contribs, sent = [], []

    class Dav:
        def put_create_only(self, p, text):
            assert p not in files
            files[p] = text
    monkeypatch.setattr(vmp, "SPEC_STATE", tmp_path / "state.json")
    monkeypatch.setenv("SPEC_PROMOTE_REPORT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(vmp, "_wd", Dav)
    monkeypatch.setattr(vmp, "rel", lambda p: p)
    monkeypatch.setattr(vmp, "get_with_etag", lambda p: (files[p], "e"))
    monkeypatch.setattr(vmp, "get_text", files.get)
    monkeypatch.setattr(vmp, "put_if_match", lambda p, t, e: files.__setitem__(p, t))
    monkeypatch.setattr(vmp, "read_contributions", lambda p: contribs)
    monkeypatch.setattr(idx, "get_conn", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(idx, "index_note", lambda *a, **k: None)
    monkeypatch.setattr(news_lanes, "CONTEXT_PATH", tmp_path / "ctx.json")
    cfg = {"spec": {"contributions": "c/lanes", "accounts": [BOX], "since": "20261225T000000Z", "report_dir": "unused",
                    "targets": {"spec": {**TARGET, "path": "m/SPEC.md"},
                                "rules": {"path": "m/RULES.md", "auto": False, "protected": []}}}}

    def file(text, account=BOX, submitted="20261225T100000Z", name="n.md"):
        contribs.append({"path": f"c/lanes/{account}/{name}", "name": name, "submitted": submitted, "text": text})

    def go(**kw):
        return vmp.cmd_spec(cfg, alert=lambda key, title, msg, **k: sent.append((title, msg)), **kw)
    return type("V", (), {"files": files, "file": staticmethod(file), "go": staticmethod(go), "sent": sent,
                          "tmp": tmp_path})


def test_the_scheduled_run_promotes_reports_and_pushes_once(vault):
    vault.file(block(extra='genre=industry_legal terms="coach carrier"') + block(id="no-receipt", approval=""))
    assert vault.go() == 0
    assert "**B. Second.**" in vault.files["m/SPEC.md"]
    assert [t for p, t in vault.files.items() if p.startswith("m/history/SPEC-")] == [DOC]
    assert len(vault.sent) == 1 and "1 promoted, 1 waiting" in vault.sent[0][0]
    assert "no-receipt" in (vault.tmp / "out/CURRENT.md").read_text()
    assert "industry_legal" in json.loads((vault.tmp / "ctx.json").read_text())
    after = dict(vault.files)
    assert vault.go() == 0 and vault.files == after and len(vault.sent) == 1     # a second run is silent


def test_other_accounts_and_earlier_files_are_not_read(vault):
    vault.file(block(), account="ctdc-agent-other")
    vault.file(block(), submitted="20261224T100000Z")
    assert vault.go() == 0 and vault.files["m/SPEC.md"] == DOC and vault.sent == []


def test_one_blocked_change_does_not_stop_the_others(vault, monkeypatch):
    from second_brain import scrub_gate

    def gate(text, *, source="unknown"):
        if "BLOCKME" in text:
            raise scrub_gate.ScrubGateBlocked(["test"])
        return text
    monkeypatch.setattr(scrub_gate, "gate", gate)
    vault.file(block("BLOCKME", id="bad-one") + block())
    assert vault.go() == 0
    assert "**B. Second.**" in vault.files["m/SPEC.md"] and "BLOCKME" not in vault.files["m/SPEC.md"]
    assert "scrub gate" in (vault.tmp / "out/CURRENT.md").read_text()


def test_the_platform_rules_change_only_in_an_operator_run(vault):
    rules = block(section="## Style").replace("target=spec", "target=rules")
    vault.file(rules)
    vault.go()
    assert "**B. Second.**" not in vault.files["m/RULES.md"]
    f = vault.tmp / "seed.md"
    f.write_text(rules)
    assert vault.go(file=str(f), plan_only=True) == 0 and "**B. Second.**" not in vault.files["m/RULES.md"]
    assert vault.go(file=str(f)) == 0 and "**B. Second.**" in vault.files["m/RULES.md"]


def test_config_only_the_lane_spec_is_automatic_and_hard_rules_are_protected():
    spec = json.loads((ROOT / "config/vault-masters.json").read_text())["spec"]
    assert [n for n, t in spec["targets"].items() if t.get("auto")] == ["spec"]
    assert all(any("ard rules" in p for p in t["protected"]) for t in spec["targets"].values())
    assert spec["accounts"] == ["ctdc-agent-anthropic-cowork"]


# -- feeds named by a promoted change (2026-12-26) ----------------------------------------------------------------------

FEED = "https://feeds.example.test/a?x=1;y=2"


def test_the_feeds_attribute_is_split_on_entries_and_not_inside_an_address():
    ch = sp.parse_changes(block(extra=f'feeds="One|{FEED}; Two|https://b.test/rss"'))[0]
    assert ch["feeds"] == [("One", FEED), ("Two", "https://b.test/rss")]
    assert ch["sha"] == sp.parse_changes(block())[0]["sha"]                     # the text decides the id, not the feeds
    assert sp.parse_changes(block())[0]["feeds"] == []


@pytest.mark.parametrize("name,url,want", [
    ("One", FEED, None), ("", FEED, "Name|"), ("One", "http://a.test/rss", "https"), ("One", "https://a$(id).test/", "https"),
    ("One", "https://u@a.test/", "no login"), ("One", "https://a.test:8443/", "no port"), ("One", "https://[x/", "https"),
    ("One", "https://www.reddit.com/r/x/.rss", "Reddit"), ("One", "https://notreddit.com/rss", None),
])
def test_feed_fault(name, url, want):
    got = sp.feed_fault(name, url)
    assert got is None if want is None else want in got


@pytest.fixture
def pool(vault, monkeypatch):
    from shared import rss_catalog
    path = vault.tmp / "feeds.json"
    monkeypatch.setattr(rss_catalog, "USER_FEEDS_PATH", str(path))
    monkeypatch.setattr(rss_catalog, "USER_CATEGORIES_PATH", str(vault.tmp / "cats.json"))
    net = {"addr": {"192.0.2.1"}, "items": 3}
    monkeypatch.setattr(vmp, "_host_addresses", lambda host: net["addr"])

    def items(url):
        if isinstance(net["items"], Exception):
            raise net["items"]
        return net["items"]
    monkeypatch.setattr(vmp, "_feed_items", items)
    return type("P", (), {"net": net, "path": path, "saved": staticmethod(
        lambda: json.loads(path.read_text()) if path.exists() else [])})


def feed_block(feeds=f"One|{FEED}", genre="gig_economy", **kw):
    return block(extra=f'genre={genre} feeds="{feeds}"', **kw)


def test_a_feed_of_a_promoted_change_is_added_once_and_stays_removed_when_the_operator_removes_it(vault, pool):
    vault.file(feed_block())
    assert vault.go(plan_only=True) == 0 and pool.saved() == []
    assert vault.go() == 0
    assert [(f["name"], f["url"], f["category"], f["scope"]) for f in pool.saved()] == [("One", FEED, "gig_economy", "company")]
    assert "One (feeds.example.test) added" in vault.sent[0][1]
    pool.path.write_text("[]")
    assert vault.go() == 0 and pool.saved() == [] and len(vault.sent) == 1


def test_a_feed_of_a_change_that_waits_is_not_added(vault, pool):
    vault.file(feed_block(approval=""))
    assert vault.go() == 0 and pool.saved() == []


def test_a_blocked_host_waits_with_the_exact_command_and_is_added_after_the_operator_allows_it(vault, pool):
    pool.net["addr"] = {"0.0.0.0", "::"}
    vault.file(feed_block())
    vault.go()
    assert pool.saved() == [] and vault.sent[0][1].startswith("allow feeds.example.test in Pi-hole")
    assert 'sudo pihole allow --comment "ctdc-research-feed:lane-b" feeds.example.test' in (vault.tmp / "out/CURRENT.md").read_text()
    vault.go()
    assert len(vault.sent) == 1                                                 # still blocked: silent
    pool.net["addr"] = {"192.0.2.1"}
    vault.go()
    assert len(pool.saved()) == 1 and len(vault.sent) == 2


def test_a_feed_that_fails_is_tried_again_and_given_up_after_14_days(vault, pool):
    pool.net["items"] = RuntimeError("HTTP 503")
    vault.file(feed_block())
    vault.go(); vault.go()
    assert len(vault.sent) == 1 and "HTTP 503" in vault.sent[0][1]
    st = json.loads(vmp.SPEC_STATE.read_text())
    st["feeds"][FEED]["since"] -= vmp.FEED_GIVE_UP_S + 60
    vmp.SPEC_STATE.write_text(json.dumps(st))
    vault.go()
    assert "given up after 14 days" in vault.sent[1][1] and json.loads(vmp.SPEC_STATE.read_text())["feeds"] == {}


def test_refused_feeds_are_named_and_a_private_key_never_reaches_the_report(vault, pool):
    vault.file(feed_block("Sub|https://www.reddit.com/r/x/.rss; Priv|https://p.test/private/SYNTHETICKEY/rss"))
    vault.go()
    text = (vault.tmp / "out/CURRENT.md").read_text() + vault.sent[0][1]
    assert pool.saved() == [] and "Reddit refuses" in text and "private key" in text and "SYNTHETICKEY" not in text


def test_an_unknown_genre_and_a_known_feed_are_not_added(vault, pool):
    from shared.rss_catalog import _RSS_CATALOG
    known = _RSS_CATALOG["gig_economy"][0]["url"]
    vault.file(feed_block(genre="no_such_genre") + feed_block(f"Known|{known}", id="lane-c"))
    vault.go()
    text = (vault.tmp / "out/CURRENT.md").read_text()
    assert pool.saved() == [] and "no RSS category fits" in text and "has it already" in text


def test_a_feed_list_that_cannot_be_read_is_never_overwritten(vault, pool):
    pool.path.write_text("{broken")
    vault.file(feed_block())
    vault.go()
    assert pool.path.read_text() == "{broken" and "cannot be read" in vault.sent[0][1]


def test_the_sentinel_promotes_only_when_switched_on():
    s = (ROOT / "scripts/vault-master-promote.py").read_text()
    assert 'os.environ.get("SPEC_PROMOTE_ENABLED"' in s
