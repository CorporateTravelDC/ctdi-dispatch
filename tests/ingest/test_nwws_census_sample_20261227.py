"""2026-12-27: the census keeps one NWWS sample per product family per UTC day, so a family can be read.

All station and product values are synthetic stand-ins.
"""
from __future__ import annotations

import os
import xml.etree.ElementTree as ET

import pytest

from ingest import census
from ingest import nwws


@pytest.fixture(autouse=True)
def _store(tmp_path, monkeypatch):
    monkeypatch.setattr(census, "SAMPLE_DIR", str(tmp_path / "samples"))
    monkeypatch.setattr(census, "_samples", {})
    monkeypatch.setattr(census, "_samples_disabled", False)
    return tmp_path / "samples"


def _files(root):
    out = []
    for d, _, fs in os.walk(root):
        out += [os.path.join(d, f) for f in fs]
    return sorted(out)


def _x(**attrs):
    x = ET.Element("{nwws-oi}x", attrs)
    x.text = "000\nNTXX98 QQAA 270151\nSYNTHETIC TEXT LINE\n"
    return x


def test_sample_text_carries_every_attribute_and_the_body():
    x = _x(cccc="QQAA", ttaaii="NTXX98", issue="2026-12-27T01:51:00Z", id="1.2")
    t = nwws.nwws_sample_text(x, x.text)
    assert 'cccc="QQAA"' in t and 'ttaaii="NTXX98"' in t and 'awipsid=""' in t
    assert "SYNTHETIC TEXT LINE" in t


def test_sample_text_is_cut_at_the_body_limit():
    x = _x(cccc="QQAA", ttaaii="NTXX98")
    t = nwws.nwws_sample_text(x, "A" * (nwws.NWWS_SAMPLE_BODY_CHARS + 500))
    assert t.split("-->\n", 1)[1].count("A") == nwws.NWWS_SAMPLE_BODY_CHARS


def test_one_sample_per_family_per_day(_store):
    now = 1_800_000_000.0
    for _ in range(4):
        census.sample("nwws", "?/NTXX", "<!-- nwws -->\nbody\n", now=now)
    census.sample("nwws", "TAF/FTUS", "<!-- nwws -->\nbody\n", now=now)
    names = [os.path.basename(f) for f in _files(_store)]
    assert len(names) == 2
    assert any(n.startswith("TAF_FTUS") for n in names)


def test_a_new_day_gets_a_new_sample(_store):
    census.sample("nwws", "?/NTXX", "a", now=1_800_000_000.0)
    census.sample("nwws", "?/NTXX", "b", now=1_800_000_000.0 + 86400)
    assert len(_files(_store)) == 2


def test_sample_never_raises_when_the_store_is_unwritable(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setattr(census, "SAMPLE_DIR", str(blocker / "under-a-file"))
    census.sample("nwws", "?/NTXX", "a", now=1_800_000_000.0)
    assert census._samples_disabled is True


def test_record_still_samples_unhandled_types_up_to_the_old_cap(_store):
    for _ in range(census.SAMPLES_PER_TYPE_PER_DAY + 3):
        census.record("tfms", "SomeUnmappedType", False, sample="<a/>", now=1_800_000_000.0)
    assert len(_files(_store)) == census.SAMPLES_PER_TYPE_PER_DAY
