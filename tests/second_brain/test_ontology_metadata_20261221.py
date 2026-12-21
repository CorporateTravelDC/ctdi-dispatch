"""tests/second_brain/test_ontology_metadata_20261221.py -- stage 2 (2026-12-21): the Dublin Core / PROV-O mapping of
front matter, the SHACL shapes against synthetic front matter (valid and invalid), the hand-written twin agreeing with
shapes.ttl on every path and count, and the contribute route calling the check without blocking. Synthetic values
only (docs/SYNTHETIC_FIXTURES.md)."""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from common import turtle_lite as tl  # noqa: E402
from second_brain.semantic import metadata as md  # noqa: E402

SH = "http://www.w3.org/ns/shacl#"
SB = md.PREFIXES["sb"]
CONTENT = "# A synthetic contribution\n\nBody text.\n"


def _fm(**over):
    fm = {"account": ["ctdc-agent-example"], "task": ["council-c00000000aa"], "title": ["A synthetic title"],
          "content_sha256": [hashlib.sha256(CONTENT.encode()).hexdigest()],
          "submitted_at": ["2026-01-01T00:00:00Z"], "status": ["draft -- agents never publish"]}
    for k, v in over.items():
        if v is None:
            fm.pop(k, None)
        else:
            fm[k] = v
    return fm


def _expand(curie: str) -> str:
    p, _, local = curie.partition(":")
    return md.PREFIXES[p] + local


def test_valid_contribution_passes_and_the_hash_is_checked():
    assert md.validate_front_matter(_fm(), body=CONTENT) == []
    bad = md.validate_front_matter(_fm(), body=CONTENT + "changed")
    assert [v.field for v in bad] == ["content_sha256"]


@pytest.mark.parametrize("over,field", [
    ({"title": None}, "title"),
    ({"title": ["a", "b"]}, "title"),
    ({"title": ["x" * 201]}, "title"),
    ({"content_sha256": ["not-hex"]}, "content_sha256"),
    ({"submitted_at": ["2026-01-01 00:00"]}, "submitted_at"),
    ({"status": ["published"]}, "status"),
    ({"account": ["Not An Account"]}, "account"),
    ({"task": ["../x"]}, "task"),
    ({"account": None}, "account"),
])
def test_invalid_contributions_fail_on_the_right_field(over, field):
    got = md.validate_front_matter(_fm(**over))
    assert got and {v.field for v in got} == {field}


def test_note_shape_is_lax_but_checks_counts_and_dates():
    assert md.validate_front_matter({}, "note") == []
    assert md.validate_front_matter({"created": ["2026-01-01"]}, "note") == []
    assert [v.field for v in md.validate_front_matter({"created": ["yesterday"]}, "note")] == ["created"]
    assert [v.field for v in md.validate_front_matter({"title": ["a", "b"]}, "note")] == ["title"]


def test_mapping_to_dublin_core_and_prov():
    triples = md.front_matter_triples(_fm(), "sb:contribution-x", vault_path="Series/contributions/example.md")
    preds = {p for _s, p, _o in triples}
    for p in ("dct:creator", "prov:wasAttributedTo", "dct:isPartOf", "sb:partOfCouncil", "dct:title",
              "dct:identifier", "dct:created", "prov:generatedAtTime", "bibo:status", "dct:bibliographicCitation"):
        assert p in preds, p
    assert ("sb:account-ctdc-agent-example", "a", "prov:SoftwareAgent") in triples
    assert ("sb:account-operator-example", "a", "prov:Person") in md.front_matter_triples(
        _fm(account=["operator-example"]), "sb:c")
    ttl = md.triples_to_turtle(triples)
    parsed, _ = tl.parse(ttl)
    assert any(p == "http://www.w3.org/ns/prov#generatedAtTime" and o.datatype.endswith("dateTime")
               for _s, p, o in parsed if isinstance(o, tl.Literal))
    assert all(f not in ttl for f in md.NOT_EXPORTED)


def _shape_props(triples, shape: str) -> dict[str, dict]:
    out = {}
    node_props = [o for s, p, o in triples if s == SB + shape and p == SH + "property"]
    for bn in node_props:
        d = {p: o for s, p, o in triples if s == bn}
        path = d[SH + "path"]
        out[path] = {"min": int(d[SH + "minCount"].value) if SH + "minCount" in d else 0,
                     "max": int(d[SH + "maxCount"].value) if SH + "maxCount" in d else None,
                     "field": d.get("http://www.w3.org/2000/01/rdf-schema#comment")}
    return out


@pytest.mark.parametrize("kind,shape", [("contribution", "ContributionShape"), ("note", "NoteShape")])
def test_shapes_file_and_the_python_twin_agree(kind, shape):
    triples, _ = tl.parse((REPO / "src/second_brain/semantic/shapes.ttl").read_text(encoding="utf-8"))
    props = _shape_props(triples, shape)
    want: dict[str, tuple] = {}
    for name, (curies, lo, hi) in md.FRONT_MATTER_MAP[kind].items():
        for c in curies:
            want[_expand(c)] = (name, lo, hi)
    for path, (name, lo, hi) in want.items():
        assert path in props, f"{shape} has no property shape for {path} ({name})"
        assert props[path]["field"].value == name
        assert (props[path]["min"], props[path]["max"]) == (lo, hi), path
    extra = set(props) - set(want) - {SB + "partOfCouncil"}
    assert extra == set(), extra


def test_contribute_route_checks_before_the_write():
    # 2026-12-21 (operator): the route and the agent-gateway tool share governance.prepare_contribution, which runs
    # the check and the per-rule blocking (every rule by default) before the write.
    src = (REPO / "src/web/main.py").read_text(encoding="utf-8")
    block = src.split("async def workspace_contribute_route", 1)[1].split("\n@app.", 1)[0]
    assert "_gov.prepare_contribution(" in block
    assert block.index("prepare_contribution") < block.index("put_create_only")
    gov_src = (REPO / "src/common/governance.py").read_text(encoding="utf-8")
    prep = gov_src.split("def prepare_contribution", 1)[1].split("\ndef ", 1)[0]
    assert "check_contribution_doc(doc, content=content, where=where)" in prep
    assert "_meta.blocking_violations(" in prep


def test_record_counts_and_never_logs_values(caplog):
    before = dict(md.COUNTS)
    secret_title = "x" * 300
    v = md.check_contribution_doc("---\naccount: ctdc-agent-example\ntitle: " + secret_title + "\n---\nbody\n")
    assert v and md.COUNTS["checked"] == before["checked"] + 1
    assert md.COUNTS["with_violations"] == before["with_violations"] + 1
    assert secret_title not in caplog.text
