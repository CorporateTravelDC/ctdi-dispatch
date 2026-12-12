"""tests/scripts/test_dns_repo_sync.py -- scripts/dns-repo-sync.py copies the DNS mechanics into the DNS repo as a
carbon copy with stand-ins, refuses deployment values and vendor names, and its check mode catches drift (2026-12-11)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("dns_repo_sync", REPO / "scripts" / "dns-repo-sync.py")
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


@pytest.fixture(scope="module")
def dest(tmp_path_factory):
    d = tmp_path_factory.mktemp("dnsrepo")
    assert sync.main(["write", "--dest", str(d), "--source-rev", "test"]) == 0
    return d


def test_every_file_is_written_with_its_manifest_and_check_passes(dest):
    m = json.loads((dest / "SYNCED.json").read_text())
    assert m["source_rev"] == "test" and len(m["files"]) == len(sync.FILES)
    for rel, sha in m["files"].items():
        assert hashlib.sha256((dest / rel).read_bytes()).hexdigest() == sha
    assert sync.main(["check", "--dest", str(dest)]) == 0


def test_check_catches_drift(dest, tmp_path):
    rel = sync.dest_of(sync.FILES[0])
    p = dest / rel
    old = p.read_bytes()
    try:
        p.write_bytes(old + b"\n# edited in the DNS repo\n")
        assert sync.main(["check", "--dest", str(dest)]) == 1
    finally:
        p.write_bytes(old)


def test_user_units_move_to_the_dns_repo_layout():
    assert sync.dest_of(".config/systemd/user/x.service") == "systemd/user/x.service"
    assert sync.dest_of("config/dns-lock/apply.sh") == "config/dns-lock/apply.sh"


def test_deployment_specific_and_left_out_files_are_not_copied():
    for left_out in ("scripts/cf-dns-record.sh", "unbound/unbound-tailscale-forward.conf"):
        assert left_out not in sync.FILES
    # the endpoint watch and the app-allow rule files are this deployment's lists: the DNS repo has its own,
    # config-driven equivalents, so no copied path may carry them
    assert not [f for f in sync.FILES if "anomaly" in f or f.endswith(".allow") or "app-allow/README" in f
                or "test_app_allow" in f]


def test_substitutions_are_applied(dest):
    for src, pairs in sync.FILE_SUBS.items():
        text = (dest / sync.dest_of(src)).read_text()
        for a, b in pairs:
            assert a not in text and b in text, src
    for a, b in sync.SUBS:
        for src in sync.FILES:
            assert a not in (dest / sync.dest_of(src)).read_text(), (src, a[:40])


def test_a_stale_file_substitution_refuses(monkeypatch):
    src = next(iter(sync.FILE_SUBS))
    monkeypatch.setitem(sync.FILE_SUBS, src, [("a string that is not in the source file", "x")])
    with pytest.raises(SystemExit, match="no longer matches"):
        sync.render(src)


def test_dropped_tests_are_gone(dest):
    for src, names in sync.DROP_TESTS.items():
        text = (dest / sync.dest_of(src)).read_text()
        for n in names:
            assert f"def {n}(" not in text


# Assembled at run time: the source holds no real-shaped address or tailnet name (docs/SYNTHETIC_FIXTURES.md) and
# no key-block literal (the pre-commit credential hook), while the guard still sees the real shapes.
@pytest.mark.parametrize("text", ["host " + ".".join(("100", "94", "1", "2")), "x." + "tail" + "0a1b2c" + ".ts.net",
                                  "/opt/corporatetraveldc/private/x", "-" * 5 + "BEGIN OPENSSH PRIVATE KEY" + "-" * 5])
def test_forbidden_values_are_found(text):
    assert sync.forbidden_hits("f", text.encode())



def test_vendor_names_are_found_by_hash(monkeypatch):
    probe = "examplevendor"   # a reserved stand-in, hashed into the set for this test only
    monkeypatch.setattr(sync, "VENDOR_SHA256", sync.VENDOR_SHA256 | {hashlib.sha256(probe.encode()).hexdigest()})
    assert sync.forbidden_hits("f", rb"(\.|^)api\.examplevendor\.example$")
    assert not sync.forbidden_hits("f", b"examplevendors.example")


def test_write_refuses_when_a_forbidden_value_survives(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "SUBS", [])
    monkeypatch.setattr(sync, "FILE_SUBS", {})
    rc = sync.main(["write", "--dest", str(tmp_path), "--source-rev", "t"])
    assert rc == 1 and not (tmp_path / "SYNCED.json").exists()
