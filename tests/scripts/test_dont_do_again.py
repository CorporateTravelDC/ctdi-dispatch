"""Don't Do Again (operator 2026-12-10): the list, its signatures, the recurrence scan/render/add tool, the
pamphlet highlight and delivery of the list beside the pamphlet. Isolated: tmp logs, tmp ledger, fake homes."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts/dont-do-again.py"
DOCS = REPO / "docs/DONT_DO_AGAIN.md"
SIGS = REPO / "config/dont-do-again-signatures.yaml"
FIELDS = ["First seen", "Repeated", "What it cost", "Root cause", "The rule", "Check before acting", "Guardrail",
          "Sources"]


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def dda(tmp_path, monkeypatch):
    state, ctx, digest = tmp_path / "state", tmp_path / "ctx/DONT_DO_AGAIN.md", tmp_path / "handoff/dda-digest"
    registry = tmp_path / "accounts"
    registry.write_text("ctdc-agent-fixture-ea agent claude 0\n")
    env = dict(DDA_STATE=str(state), DDA_CONTEXT_OUT=str(ctx), DDA_DIGEST_DIR=str(digest),
               DDA_REPORTS_GLOB=str(tmp_path / "handoff/dont-do-again-from-*/reports.jsonl"),
               CTDC_ACCOUNTS_FILE=str(registry), DDA_SINCE="2026-12-10T00:00:00Z")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    mod = _load(SCRIPT, "dont_do_again_fixture")
    return SimpleNamespace(m=mod, state=state, ctx=ctx, digest=digest, tmp=tmp_path, env=env)


def _plant_log(tmp_path, name="rexample-20261211T0600Z.log"):
    folder = tmp_path / "srv/ctdc-ea"
    folder.mkdir(parents=True, exist_ok=True)
    log = folder / name
    # DDA-060's signature, twice (one recurrence per entry per log), plus DDA-058's, plus noise
    log.write_text("start\nline two\nREPO: unbound variable\n[DRIFT] fixture unit not installed\n"
                   "REPO: unbound variable\nend\n")
    return log


def _ledger(d):
    path = d.state / "recurrences.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


# --- the list and its signatures --------------------------------------------------------------------------------
def test_docs_have_70_entries_each_with_every_field():
    text = DOCS.read_text()
    parts = re.split(r"(?m)^### (DDA-\d{3})\. ", text)[1:]
    ids = parts[0::2]
    assert ids and sorted(ids) == ["DDA-%03d" % i for i in range(1, 71)]
    for eid, body in zip(ids, parts[1::2]):
        body = body.split("\n## ")[0]
        found = re.findall(r"(?m)^- \*\*([^*]+):\*\*", body)
        for field in FIELDS:
            assert field in found, (eid, field)
    for section in ("## Read this first", "## Most repeated", "## No guardrail yet", "## How this list stays current"):
        assert section in text
    assert "## Recurrences" not in text            # the render appends it; the signed text never carries it


def test_read_first_block_is_ten_one_line_rules_naming_entries():
    m = _load(SCRIPT, "dda_rf")
    block = m.read_first(DOCS.read_text())
    lines = block.strip().splitlines()
    assert len(lines) == 10
    for i, line in enumerate(lines, 1):
        assert line.startswith(f"{i}. ") and re.search(r"\(DDA-\d{3}\)\.$", line)


def test_docs_carry_no_addresses_hostnames_or_device_names():
    text = DOCS.read_text()
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text)
    assert not re.search(r"\b[a-z0-9-]+\.(com|net|org|lan|ts\.net)\b", text)
    assert "cse-phone" not in text and "graph.json" not in text
    assert "/home/" not in text


def test_signatures_load_and_every_regex_compiles():
    m = _load(SCRIPT, "dda_sigs")
    entries = m.load_signatures(SIGS)
    assert [e["id"] for e in entries] == ["DDA-%03d" % i for i in range(1, 71)]
    assert sum(1 for e in entries if e["compiled"]) == 26
    import yaml
    data = yaml.safe_load(SIGS.read_text())
    for row in data["verified"]:
        re.compile(row["regex"])
        assert isinstance(row["logs"], int)
        assert re.fullmatch(r"[A-Za-z0-9._-]+\.log:\d+", row["example"])   # a file name and line, never log text
    docs = DOCS.read_text()
    for e in entries:
        assert f"### {e['id']}. " in docs and e["title"]


# --- scan ---------------------------------------------------------------------------------------------------------
def test_scan_finds_a_planted_recurrence_and_is_idempotent(dda):
    log = _plant_log(dda.tmp)
    args = ["scan", "--logs", str(dda.tmp / "srv/ctdc-ea/*.log")]
    assert dda.m.main(args) == 0
    rows = _ledger(dda)
    by_id = {r["id"]: r for r in rows}
    assert set(by_id) == {"DDA-058", "DDA-060"}              # one per entry per log, first matching line
    r = by_id["DDA-060"]
    assert (r["date"], r["account"], r["file"], r["line"]) == ("2026-12-11", "ctdc-agent-fixture-ea", log.name, 3)
    assert dda.m.main(args) == 0 and _ledger(dda) == rows    # a rerun adds nothing


def test_scan_never_stores_matched_text(dda):
    _plant_log(dda.tmp)
    dda.m.main(["scan", "--logs", str(dda.tmp / "srv/ctdc-ea/*.log")])
    raw = (dda.state / "recurrences.jsonl").read_text()
    assert raw and "unbound" not in raw and "fixture unit" not in raw and "DRIFT" not in raw


def test_scan_skips_logs_before_since(dda):
    _plant_log(dda.tmp, "rold-20261201T0100Z.log")
    dda.m.main(["scan", "--logs", str(dda.tmp / "srv/ctdc-ea/*.log"), "--since", "2026-12-05T00:00:00Z"])
    assert _ledger(dda) == []


def test_scan_load_gate_skips_above_the_bar(dda, monkeypatch):
    _plant_log(dda.tmp)
    monkeypatch.setattr(dda.m, "load_bar", lambda: 1.0)
    monkeypatch.setattr(dda.m.os, "getloadavg", lambda: (5.0, 5.0, 5.0))
    assert dda.m.main(["scan", "--load-gate", "--logs", str(dda.tmp / "srv/ctdc-ea/*.log")]) == 0
    assert _ledger(dda) == []


def test_account_comes_from_a_handoff_folder_name(dda):
    folder = dda.tmp / "handoff/rexample-from-ctdc-agent-fixture-codex/sub"
    folder.mkdir(parents=True)
    assert dda.m.account_for(folder / "x-20261211T0101Z.log") == "ctdc-agent-fixture-codex"


# --- add ----------------------------------------------------------------------------------------------------------
def test_add_writes_the_ledger_and_refuses_bad_input(dda):
    args = ["add", "--id", "DDA-046", "--date", "2026-12-11", "--account", "ctdc-agent-fixture-ea",
            "--note", "summary said complete after a FAILED step"]
    assert dda.m.main(args) == 0
    rows = _ledger(dda)
    assert len(rows) == 1 and rows[0]["id"] == "DDA-046" and rows[0]["source"] == "report"
    for bad in (["--id", "DDA-999"], ["--date", "11-12-2026"], ["--note", "host 192.0.2.10 failed"],
                ["--note", "KEY=value leaked"], ["--account", "Not An Account"]):
        trial = list(args)
        trial[trial.index(bad[0]) + 1] = bad[1]
        with pytest.raises(SystemExit):
            dda.m.main(trial)
    assert len(_ledger(dda)) == 1


def test_agent_report_is_ingested_only_from_its_own_folder(dda, monkeypatch):
    import pwd
    me = pwd.getpwuid(os.getuid()).pw_name
    ok = dda.tmp / f"handoff/dont-do-again-from-{me}"
    ok.mkdir(parents=True)
    (ok / "reports.jsonl").write_text(json.dumps(dict(id="DDA-014", date="2026-12-11", account=me,
                                                      note="assumed a flag existed")) + "\n"
                                      + json.dumps(dict(id="DDA-014", date="2026-12-11", account="ctdc-agent-fixture-other",
                                                        note="claimed for someone else")) + "\n")
    other = dda.tmp / "handoff/dont-do-again-from-ctdc-agent-fixture-other"
    other.mkdir(parents=True)
    (other / "reports.jsonl").write_text(json.dumps(dict(id="DDA-014", date="2026-12-11",
                                                         account="ctdc-agent-fixture-other", note="x")) + "\n")
    dda.m.main(["scan", "--logs", str(dda.tmp / "none/*.log")])
    rows = _ledger(dda)
    assert [(r["id"], r["account"], r["line"]) for r in rows] == [("DDA-014", me, 1)]


def test_add_without_ledger_access_files_a_report_in_the_own_drop(dda, monkeypatch):
    import pwd
    me = pwd.getpwuid(os.getuid()).pw_name
    drop = dda.tmp / "drop"
    monkeypatch.setenv("DDA_REPORT_DIR", str(drop))
    monkeypatch.setattr(dda.m.os, "access", lambda p, mode: False)
    assert dda.m.main(["add", "--id", "DDA-014", "--date", "2026-12-11", "--account", me,
                       "--note", "assumed a unit name"]) == 0
    row = json.loads((drop / "reports.jsonl").read_text())
    assert row["id"] == "DDA-014" and row["account"] == me and not _ledger(dda)


# --- render / compose ---------------------------------------------------------------------------------------------
def test_render_writes_the_shared_copy_and_one_weekly_digest(dda, monkeypatch):
    _plant_log(dda.tmp)
    dda.m.main(["scan", "--logs", str(dda.tmp / "srv/ctdc-ea/*.log")])
    import datetime as dt
    fixed = dt.datetime(2026, 12, 14, 5, 50, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(dda.m, "utcnow", lambda: fixed)
    assert dda.m.main(["render"]) == 0
    text = dda.ctx.read_text()
    signed = DOCS.read_text()
    assert text.startswith(signed) and text[len(signed):].startswith("\n## Recurrences\n")
    recent = text.split("### Repeated since last week")[1].split("### All recorded")[0]
    assert "**DDA-060**" in recent and "2026-12-11" in recent
    added = text[len(signed):]
    assert "| DDA-060 |" in added and "unbound" not in added and "fixture unit" not in added
    digests = sorted(dda.digest.glob("DDA-RECURRENCES-*.md"))
    assert [p.name for p in digests] == ["DDA-RECURRENCES-2026-12-14.md"]
    assert "DDA-060" in digests[0].read_text()
    monkeypatch.setattr(dda.m, "utcnow", lambda: fixed + dt.timedelta(days=2))
    dda.m.main(["render"])
    assert len(list(dda.digest.glob("DDA-RECURRENCES-*.md"))) == 1     # once per ISO week
    monkeypatch.setattr(dda.m, "utcnow", lambda: fixed + dt.timedelta(days=7))
    dda.m.main(["render"])
    assert len(list(dda.digest.glob("DDA-RECURRENCES-*.md"))) == 2
    assert dda.m.compose(signed, text) == text
    assert dda.m.compose(signed, "# tampered\n" + text) == signed
    assert dda.m.compose(signed, signed + "\n## Something else\n") == signed


def test_cli_runs_as_a_script(dda):
    run = subprocess.run([sys.executable, str(SCRIPT), "read-first"], capture_output=True, text=True,
                         env=dict(os.environ, **dda.env), timeout=30)
    assert run.returncode == 0 and run.stdout.count("(DDA-") == 10
    assert os.access(SCRIPT, os.X_OK)


# --- units --------------------------------------------------------------------------------------------------------
def test_units_daily_0550_utc_persistent_scan_then_render():
    units = REPO / ".config/systemd/user"
    svc = (units / "corporatetraveldc-dont-do-again.service").read_text()
    timer = (units / "corporatetraveldc-dont-do-again.timer").read_text()
    assert "OnCalendar=*-*-* 05:50:00 UTC" in timer and "Persistent=true" in timer
    assert not re.search(r"(?m)^(Requires|Wants)=", timer)
    assert "Type=oneshot" in svc and "Nice=19" in svc
    execs = re.findall(r"(?m)^ExecStart=(.*)$", svc)
    assert len(execs) == 2 and execs[0].endswith("dont-do-again.py scan --load-gate")
    assert execs[1].endswith("dont-do-again.py render")


# --- pamphlet highlight -------------------------------------------------------------------------------------------
def test_template_highlights_the_list_near_the_top():
    tpl = (REPO / "scripts/agent-segmentation/onboarding-template.md").read_text()
    head = tpl.split("## What you may touch")[0]
    assert "## Don't Do Again (operator 2026-12-10)" in head
    assert head.index("## Team roles") < head.index("## Don't Do Again")
    section = head.split("## Don't Do Again (operator 2026-12-10)")[1]
    assert tpl.count("{{DDA_READ_FIRST}}") == 1 and "{{DDA_READ_FIRST}}" in section
    for phrase in ("DONT_DO_AGAIN.md", "before any relay, patch, deletion, watch add", "scripts/dont-do-again.py add",
                   "corporatetraveldc-dont-do-again.timer", "If you repeat an entry, say so",
                   "Series/agents/{{NAME}}/DONT_DO_AGAIN.md"):
        assert phrase in section, phrase
    sh = (REPO / "scripts/agent-segmentation/render-onboarding.sh").read_text()
    assert '"DDA_READ_FIRST": dda_read_first' in sh and "dont-do-again.py\" read-first" in sh


def test_vault_publisher_puts_the_list_beside_the_pamphlet():
    pub = (REPO / "scripts/agent-segmentation/publish-pamphlet-to-vault.sh").read_text()
    assert "dont-do-again.py\" compose" in pub and "/DONT_DO_AGAIN.md" in pub
    assert 'gate(dda, source="agent-dont-do-again")' in pub


def test_public_mirror_drops_the_private_record():
    scrub = (REPO / "scripts/scrub-public-tree.py").read_text()
    assert '"docs/DONT_DO_AGAIN.md"' in scrub and '"config/dont-do-again-signatures.yaml"' in scrub


# --- delivery to a fake home --------------------------------------------------------------------------------------
@pytest.fixture
def installer(tmp_path, monkeypatch):
    m = _load(REPO / "scripts/agent-pamphlet-install.py", "dda_installer_fixture")
    root = tmp_path / "mirrors"
    root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    u = SimpleNamespace(pw_name="ctdc-agent-fixture", pw_uid=os.getuid(), pw_gid=os.getgid(), pw_dir=str(home),
                        pw_shell="/bin/sh")
    op = SimpleNamespace(pw_name="operator-fixture", pw_uid=os.getuid(), pw_gid=os.getgid(), pw_dir=str(tmp_path),
                         pw_shell="/bin/sh")
    monkeypatch.setattr(m, "ROOT", root)
    o_open, o_check, o_atomic, o_match, o_text = (m.open_directory, m.check_target, m.atomic_markdown,
                                                  m.output_matches, m.trusted_text)
    monkeypatch.setattr(m, "open_directory", lambda p, uid: o_open(p, os.getuid()))
    monkeypatch.setattr(m, "check_target", lambda fd, name, account, owner_uid=0: o_check(fd, name, account, os.getuid()))
    monkeypatch.setattr(m, "atomic_markdown",
                        lambda fd, name, data, gid, account: o_atomic(fd, name, data, gid, account, os.getuid()))
    monkeypatch.setattr(m, "output_matches", lambda fd, name, digest: o_match(fd, name, digest, os.getuid()))
    monkeypatch.setattr(m, "trusted_text", lambda p, owner_uid=0: o_text(p, os.getuid()))
    monkeypatch.setattr(m.os, "chown", lambda *a: None)
    monkeypatch.setattr(m.os, "fchown", lambda *a: None)
    calls = []

    def render(account, operator):
        calls.append(account)
        return ("# " + account + " -- onboarding pamphlet\n").encode()
    monkeypatch.setattr(m, "render", render)
    return SimpleNamespace(m=m, root=root, home=home, u=u, op=op, calls=calls, tmp=tmp_path)


def test_installer_delivers_the_list_beside_the_pamphlet_idempotently(installer):
    i = installer
    data = DOCS.read_bytes()
    i.m.deliver(i.u.pw_name, "claude", i.u, i.op, {"manifest_sha256": "one"}, data)
    home_copy = i.home / "DONT_DO_AGAIN.md"
    assert home_copy.read_bytes() == data and home_copy.stat().st_mode & 0o777 == 0o444
    assert (i.root / i.u.pw_name / "DONT_DO_AGAIN.md").read_bytes() == data
    receipt = json.loads((i.root / i.u.pw_name / "receipt.json").read_text())
    assert receipt["dont_do_again_sha256"] == hashlib.sha256(data).hexdigest()
    first = home_copy.stat().st_mtime_ns
    i.m.deliver(i.u.pw_name, "claude", i.u, i.op, {"manifest_sha256": "one"}, data)
    assert home_copy.stat().st_mtime_ns == first and len(i.calls) == 1   # list and pamphlet both unchanged
    newer = data + b"\n## Recurrences\n\n- none recorded\n"
    i.m.deliver(i.u.pw_name, "claude", i.u, i.op, {"manifest_sha256": "one"}, newer)
    assert home_copy.read_bytes() == newer and len(i.calls) == 1           # a new list does not re-render the pamphlet
    i.m.deliver(i.u.pw_name, "claude", i.u, i.op, {"manifest_sha256": "one"})
    assert home_copy.read_bytes() == newer                                 # no list this pass: nothing removed


def test_installer_refuses_to_replace_an_unrelated_file(installer):
    i = installer
    target = i.home / "DONT_DO_AGAIN.md"
    target.write_text("my own notes\n")
    target.chmod(0o444)
    with pytest.raises(ValueError):
        i.m.deliver(i.u.pw_name, "claude", i.u, i.op, {"manifest_sha256": "one"}, DOCS.read_bytes())
    assert target.read_text() == "my own notes\n"


def test_installer_document_is_signed_text_plus_only_an_exact_recurrence_extension(installer, monkeypatch):
    i = installer
    repo = i.tmp / "repo"
    (repo / "docs").mkdir(parents=True)
    signed = DOCS.read_text()
    (repo / "docs/DONT_DO_AGAIN.md").write_text(signed)
    rendered = i.tmp / "ctx.md"
    monkeypatch.setattr(i.m, "REPO", repo)
    monkeypatch.setattr(i.m, "DDA_RENDERED", rendered)
    digest = hashlib.sha256(signed.encode()).hexdigest()
    manifest = f"{digest}  docs/DONT_DO_AGAIN.md\n"
    assert i.m.dont_do_again_document(i.op, "") is None                    # not signed yet: nothing to deliver
    assert i.m.dont_do_again_document(i.op, manifest) == signed.encode()   # no rendered copy
    rendered.write_text(signed + "\n## Recurrences\n\n- none recorded\n")
    rendered.chmod(0o640)
    assert i.m.dont_do_again_document(i.op, manifest).endswith(b"- none recorded\n")
    rendered.write_text("# Don't Do Again -- edited\n" + signed + "\n## Recurrences\n")
    assert i.m.dont_do_again_document(i.op, manifest) == signed.encode()   # not an exact extension: signed only
    (repo / "docs/DONT_DO_AGAIN.md").write_text(signed + "unsigned edit\n")
    with pytest.raises(ValueError):
        i.m.dont_do_again_document(i.op, manifest)
