"""The application profile, rule lifecycle, competency questions and external crosswalk (operator 2026-12-31,
after Jessica Talisman on The Ontology Show Ep 2, https://youtu.be/LOv38GaknYw)."""
import copy
import json
import os
import sys
from datetime import date

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from second_brain.semantic import export, metadata as md, profile as prof  # noqa: E402
from second_brain.semantic.scheme import MergedScheme, SchemeError, load_scheme  # noqa: E402
from second_brain.semantic.model import load  # noqa: E402

PROV = "http://www.w3.org/ns/prov#"
PKO = "https://w3id.org/pko#"
SB = "https://example.com/ns/second-brain/"


@pytest.fixture(scope="module")
def profile():
    with open(prof.PROFILE_PATH, encoding="utf-8") as f:
        return json.load(f)


def test_profile_agrees_with_the_code(profile):
    assert prof.validate(profile) == []


def test_every_rule_has_a_lifecycle_and_a_declared_requirement(profile):
    assert set(profile["rules"]) == set(md.RULES)
    frs = {f["id"] for f in profile["functional_requirements"]}
    assert all(e["requirement"] in frs for e in profile["rules"].values())


def test_three_warrants_are_declared(profile):
    assert set(profile["warrants"]) >= {"user", "literary", "organisational"}


def test_every_competency_question_passes_or_is_runtime_only(profile):
    results = prof.run_competency(profile)
    failed = [r for r in results if r["ok"] is False]
    assert failed == []
    assert {r["retrieval"] for r in results} == set(prof.RETRIEVAL), "each retrieval type has a question"
    assert [r["id"] for r in results if r["ok"] is None] == ["CQ-10"]


def test_validator_finds_a_missing_rule_an_unknown_status_and_a_bad_requirement(profile):
    bad = copy.deepcopy(profile)
    rid = sorted(bad["rules"])[0]
    del bad["rules"][rid]
    other = sorted(bad["rules"])[0]
    bad["rules"][other]["status"] = "paused"
    bad["competency_questions"][0]["requirement"] = "FR-99"
    problems = prof.validate(bad)
    assert any(rid in p and "no lifecycle" in p for p in problems)
    assert any(other in p and "paused" in p for p in problems)
    assert any("FR-99" in p for p in problems)


def test_validator_finds_an_undeclared_prefix(profile):
    bad = copy.deepcopy(profile)
    bad["vocabularies"] = [v for v in bad["vocabularies"] if v["prefix"] != "pko"]
    assert any("prefix pko:" in p for p in prof.validate(bad))


def test_stale_lists_every_item_after_the_cadence(profile):
    assert prof.stale(profile, today=date(2026, 12, 31)) == []
    n = len(profile["rules"]) + len(profile["shapes"]) + len(profile["competency_questions"])
    assert len(prof.stale(profile, today=date(2027, 6, 1))) == n


def _write(tmp_path, data):
    p = tmp_path / "profile.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return str(p)


def test_a_deprecated_rule_never_blocks(profile, tmp_path, monkeypatch):
    data = copy.deepcopy(profile)
    data["rules"]["contribution.title.length"]["status"] = "deprecated"
    monkeypatch.setattr(prof, "PROFILE_PATH", _write(tmp_path, data))
    monkeypatch.delenv(md.BLOCKING_ENV, raising=False)
    rules = md.blocking_rules()
    assert "contribution.title.length" not in rules
    assert rules == frozenset(md.CONTRIBUTION_RULES) - {"contribution.title.length"}
    monkeypatch.setenv(md.BLOCKING_ENV, "contribution.title.length,contribution.title.min")
    assert md.blocking_rules() == frozenset({"contribution.title.min"})


def test_a_broken_profile_keeps_every_rule_blocking(tmp_path, monkeypatch):
    p = tmp_path / "profile.json"
    p.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(prof, "PROFILE_PATH", str(p))
    monkeypatch.delenv(md.BLOCKING_ENV, raising=False)
    assert md.blocking_rules() == frozenset(md.CONTRIBUTION_RULES)
    monkeypatch.setattr(prof, "PROFILE_PATH", str(tmp_path / "missing.json"))
    assert md.blocking_rules() == frozenset(md.CONTRIBUTION_RULES)


def test_the_live_profile_makes_no_rule_inactive():
    assert prof.inactive_rules() == frozenset()


def test_relay_is_a_pko_procedure_execution():
    sups = prof.superclasses(SB + "Relay")
    assert {PROV + "Activity", PKO + "ProcedureExecution"} <= sups
    assert prof.disjoint(SB + "Contribution", SB + "Publication")
    assert not prof.disjoint(SB + "Finding", SB + "Source")


def test_external_links_load_and_export():
    s = load_scheme()
    assert len(s.external_links) >= 10
    assert s.stats()["external_links"] == len(s.external_links)
    ttl = export.to_turtle(s.model, s)
    assert f"sb:derives_from skos:relatedMatch <{PROV}wasDerivedFrom> ." in ttl
    assert f"skos:closeMatch <{PKO}ProcedureExecution> ." in ttl


def _scheme_with(external):
    s = load_scheme()
    return MergedScheme(load(), s.glossary, s.crosswalk, external)


def test_external_crosswalk_refuses_bad_links():
    ns = {"prov": PROV}
    ok = {"from": "sb:derives_from", "match": "relatedMatch", "to": PROV + "wasDerivedFrom", "note": "n"}
    assert len(_scheme_with({"namespaces": ns, "matches": [ok]}).external_links) == 1
    for bad in (dict(ok, **{"from": "sb:no_such_concept"}),
                dict(ok, to="http://example.org/x"),
                dict(ok, match="related"),
                dict(ok, note=" "),
                dict(ok, to=PROV + "a b")):
        with pytest.raises(SchemeError):
            _scheme_with({"namespaces": ns, "matches": [bad]})
    with pytest.raises(SchemeError):
        _scheme_with({"namespaces": ns, "matches": [ok, ok]})


def test_write_all_copies_the_profile(tmp_path):
    paths = export.write_all(out_dir=str(tmp_path))
    assert os.path.exists(paths["profile_json"])
    with open(paths["profile_json"], encoding="utf-8") as f:
        assert json.load(f)["version"] == "1.0.0"
