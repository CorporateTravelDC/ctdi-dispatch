"""tests/second_brain/test_title_and_shapes_default_20261221.py -- 2026-12-21 (operator): every contribution has a
title, and every contribution shape rule blocks by default.

- CONTRIBUTION_SHAPES_BLOCKING unset or empty means all; "0" or "none" (or a narrower list) overrides it.
- A missing or blank title becomes the placeholder draft.<task>.<UTC stamp>, marked title_generated: true, when the
  content has nothing to derive a title from (2026-12-23: otherwise the title comes from the content, see
  tests/common/test_frontmatter_20261223.py). It passes every rule. A real title is never replaced.
- Any other blocking violation is a 422 that names the rule id.
- The signed route and the agent-gateway tool share governance.prepare_contribution.
- The gateway tool schema keeps title optional and names the placeholder.
- scripts/workspace-contribute.sh without --title prints a note and sends no title.
Synthetic values only (docs/SYNTHETIC_FIXTURES.md)."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from common import governance as gov  # noqa: E402
from second_brain.semantic import metadata as md  # noqa: E402

NOW = 1798000000.0                                   # a fixed time, so the stamp is known
STAMP = "20261223T042640Z"
ACCOUNT = "ctdc-agent-example"


def test_stamp_constant_matches_now():
    import time
    assert time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(NOW)) == STAMP


# ── the default ───────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", [None, "", "  ", "all", "ALL", "1"])
def test_default_and_all_block_every_contribution_rule(value):
    assert md.parse_blocking(value) == frozenset(md.CONTRIBUTION_RULES)


@pytest.mark.parametrize("value", ["0", " 0 ", "none", "NONE"])
def test_zero_or_none_overrides_the_default(value):
    assert md.parse_blocking(value) == frozenset()


def test_narrower_list_overrides_the_default():
    assert md.parse_blocking("contribution.status.draft") == frozenset({"contribution.status.draft"})


def test_unset_env_means_all(monkeypatch):
    monkeypatch.delenv(md.BLOCKING_ENV, raising=False)
    assert md.blocking_rules() == frozenset(md.CONTRIBUTION_RULES)
    monkeypatch.setenv(md.BLOCKING_ENV, "")
    assert md.blocking_rules() == frozenset(md.CONTRIBUTION_RULES)
    monkeypatch.setenv(md.BLOCKING_ENV, "none")
    assert md.blocking_rules() == frozenset()


def test_rule_counts_unchanged():
    assert len(md.RULES) == 22 and len(md.CONTRIBUTION_RULES) == 19


NO_TITLE_BODY = "| synthetic | table |\n"   # nothing a title can be derived from (2026-12-23)


# ── the placeholder title ─────────────────────────────────────────────────────────────────────────

def test_placeholder_format():
    assert gov.placeholder_title("substack-notes", NOW) == f"draft.substack-notes.{STAMP}"
    assert gov.placeholder_title("", NOW) == f"draft.untitled.{STAMP}"
    assert gov.placeholder_title(None, NOW) == f"draft.untitled.{STAMP}"


@pytest.mark.parametrize("title", ["", "   ", None])
def test_missing_or_blank_title_gets_the_placeholder_and_passes_every_rule(monkeypatch, title):
    monkeypatch.delenv(md.BLOCKING_ENV, raising=False)            # the default: every rule blocks
    prep = gov.prepare_contribution(ACCOUNT, "general", title, NO_TITLE_BODY, "agent-gateway:example", now=NOW)
    assert prep["title"] == f"draft.general.{STAMP}" and prep["title_generated"] is True
    fields, _ = md.parse_front_matter(prep["doc"])
    assert fields["title"] == [f"draft.general.{STAMP}"]
    assert fields["title_generated"] == ["true"]
    assert fields["submitted_at"] == ["2026-12-23T04:26:40Z"]      # the stamp is submitted_at
    assert md.validate_front_matter(fields, "contribution", body=NO_TITLE_BODY) == []
    assert prep["path"].endswith(f"{STAMP}-draft-general-{STAMP.lower()}.md")


def test_longest_task_placeholder_fits_the_title_length():
    task = "a" * 64
    prep = gov.prepare_contribution(ACCOUNT, task, "", NO_TITLE_BODY, "sig", now=NOW)
    assert len(prep["title"]) <= md.TITLE_MAX
    assert md.validate_front_matter(md.parse_front_matter(prep["doc"])[0], body=NO_TITLE_BODY) == []


def test_real_title_is_never_replaced():
    prep = gov.prepare_contribution(ACCOUNT, "general", "A synthetic title", "synthetic body\n", "sig", now=NOW)
    assert prep["title"] == "A synthetic title" and prep["title_generated"] is False
    fields, _ = md.parse_front_matter(prep["doc"])
    assert fields["title"] == ["A synthetic title"] and "title_generated" not in fields


def test_title_generated_is_not_exported():
    assert "title_generated" in md.NOT_EXPORTED
    ttl = (REPO / "src/second_brain/semantic/shapes.ttl").read_text(encoding="utf-8")
    assert "title_generated" not in ttl


# ── other violations are still a 422 that names the rule ─────────────────────────────────────────

def _bad_render(*_a, **_k):
    return ("---\naccount: ctdc-agent-example\ntask: general\ncontent_sha256: " + "0" * 64
            + "\nsubmitted_at: 2026-12-21T00:00:00Z\nstatus: draft\n---\nx\n")


def test_other_violation_is_a_422_naming_the_rule(monkeypatch):
    monkeypatch.delenv(md.BLOCKING_ENV, raising=False)
    with patch.object(gov, "render_contribution", _bad_render), pytest.raises(gov.GovernanceError) as e:
        gov.prepare_contribution(ACCOUNT, "general", "A synthetic title", "x\n", "sig", now=NOW)
    assert e.value.status == 422
    assert "contribution.title.min" in e.value.detail and "contribution.content_sha256.hash" in e.value.detail


def test_none_lets_the_same_violation_through(monkeypatch):
    monkeypatch.setenv(md.BLOCKING_ENV, "none")
    with patch.object(gov, "render_contribution", _bad_render):
        prep = gov.prepare_contribution(ACCOUNT, "general", "A synthetic title", "x\n", "sig", now=NOW)
    assert prep["doc"] == _bad_render()


def test_shadow_log_still_written_in_every_mode(monkeypatch, tmp_path):
    for env in (None, "0", "contribution.status.draft"):
        if env is None:
            monkeypatch.delenv(md.BLOCKING_ENV, raising=False)
        else:
            monkeypatch.setenv(md.BLOCKING_ENV, env)
        gov.prepare_contribution(ACCOUNT, "general", "", "synthetic body\n", "sig", now=NOW)
    lines = [ln for f in (tmp_path / "shapes-shadow").glob("*.jsonl") for ln in f.read_text().splitlines()]
    assert len(lines) == 3 and all(json.loads(ln) == {"t": json.loads(ln)["t"], "rules": [], "refused": []}
                                   for ln in lines)


# ── the signed route ──────────────────────────────────────────────────────────────────────────────

def _route_call(title, render=None):
    import web.main as web_main

    payload = {"task": "general", "content": NO_TITLE_BODY}
    if title is not None:
        payload["title"] = title
    body = web_main.ContributionIn(**payload)
    raw = json.dumps(payload).encode()

    async def _body():
        return raw
    req = SimpleNamespace(body=_body, headers={"X-Board-Signature": "agent-gateway:example"})

    async def _auth(*_a, **_k):
        return ACCOUNT
    extra = patch.object(gov, "render_contribution", render) if render else patch.object(gov, "CONTRIB_ROOT",
                                                                                           gov.CONTRIB_ROOT)
    with patch.object(web_main, "_board_auth", _auth), patch.object(gov, "check_contribution", lambda *a, **k: None), \
            patch.object(web_main, "_scrub_gate", lambda *a, **k: None), extra, \
            patch("second_brain.webdav_client.put_create_only") as put:
        try:
            resp = asyncio.run(web_main.workspace_contribute_route(body, req))
            return resp.status_code, json.loads(resp.body), put
        except web_main.HTTPException as e:
            return e.status_code, e.detail, put


@pytest.mark.parametrize("title", [None, "", "  "])
def test_route_writes_a_placeholder_title(monkeypatch, title):
    monkeypatch.delenv(md.BLOCKING_ENV, raising=False)
    status, out, put = _route_call(title)
    assert status == 201 and put.called
    assert out["title"].startswith("draft.general.") and out["title_generated"] is True
    assert "title_generated: true" in put.call_args[0][1]


def test_route_keeps_a_real_title(monkeypatch):
    monkeypatch.delenv(md.BLOCKING_ENV, raising=False)
    status, out, put = _route_call("A synthetic title")
    assert status == 201 and out["title"] == "A synthetic title" and out["title_generated"] is False
    assert "title_generated" not in put.call_args[0][1]


def test_route_refuses_another_violation_by_default_with_the_rule_id(monkeypatch):
    monkeypatch.delenv(md.BLOCKING_ENV, raising=False)
    status, detail, put = _route_call("A synthetic title", render=_bad_render)
    assert status == 422 and not put.called
    assert "contribution.title.min" in detail


def test_route_and_gateway_share_one_step():
    main = (REPO / "src/web/main.py").read_text(encoding="utf-8")
    block = main.split("async def workspace_contribute_route", 1)[1].split("\n@app.", 1)[0]
    assert "_gov.prepare_contribution(" in block
    assert block.index("prepare_contribution") < block.index("put_create_only")
    gw = (REPO / "src/web/routes/agent_gateway.py").read_text(encoding="utf-8")
    tool = gw.split('if name == "workspace_contribute":', 1)[1].split("\n    if name ==", 1)[0]
    assert "governance.prepare_contribution(" in tool
    assert tool.index("prepare_contribution") < tool.index("put_create_only")
    assert "render_contribution" not in tool and "contribution_path" not in tool


# ── the agent-gateway tool ────────────────────────────────────────────────────────────────────────

def test_gateway_schema_keeps_title_optional_and_names_the_placeholder():
    from web.routes import agent_gateway as ag
    tool = next(t for t in ag.TOOLS if t["name"] == "workspace_contribute")
    schema = tool["inputSchema"]
    assert schema["required"] == ["content"]
    assert "title" in schema["properties"]
    assert "draft.<task>.<time>" in schema["properties"]["title"]["description"]
    assert "when omitted" in schema["properties"]["title"]["description"]


def test_gateway_call_writes_a_placeholder_title(monkeypatch):
    from web.routes import agent_gateway as ag
    import web.main as web_main
    monkeypatch.delenv(md.BLOCKING_ENV, raising=False)
    cx = {"account": ACCOUNT, "id": "example", "slug": "example"}
    with patch.object(gov, "check_contribution", lambda *a, **k: None), \
            patch.object(web_main, "_scrub_gate", lambda *a, **k: None), \
            patch("second_brain.webdav_client.put_create_only") as put:
        out = ag._call("workspace_contribute", {"task": "general", "content": NO_TITLE_BODY}, cx)
    assert out["title"].startswith("draft.general.") and out["title_generated"] is True
    assert put.call_args[0][0].endswith(out["path"]) and "title_generated: true" in put.call_args[0][1]


def test_gateway_call_refuses_another_violation(monkeypatch):
    from web.routes import agent_gateway as ag
    import web.main as web_main
    monkeypatch.delenv(md.BLOCKING_ENV, raising=False)
    cx = {"account": ACCOUNT, "id": "example", "slug": "example"}
    with patch.object(gov, "check_contribution", lambda *a, **k: None), \
            patch.object(web_main, "_scrub_gate", lambda *a, **k: None), \
            patch.object(gov, "render_contribution", _bad_render), \
            patch("second_brain.webdav_client.put_create_only") as put, pytest.raises(gov.GovernanceError) as e:
        ag._call("workspace_contribute", {"task": "general", "title": "A synthetic title", "content": "x\n"}, cx)
    assert e.value.status == 422 and "contribution.title.min" in e.value.detail and not put.called


# ── the script ────────────────────────────────────────────────────────────────────────────────────

def _script_tree(tmp_path) -> Path:
    """A copy of the script beside a stub board-sign.sh that prints the request body (no network, no key)."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(REPO / "scripts/workspace-contribute.sh", tmp_path / "scripts/workspace-contribute.sh")
    stub = tmp_path / "scripts/board-sign.sh"
    stub.write_text('#!/usr/bin/env bash\ncat "$3"\n', encoding="utf-8")
    stub.chmod(0o755)
    (tmp_path / "draft.md").write_text("synthetic body\n", encoding="utf-8")
    return tmp_path


def _run(tree: Path, *args) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "BASH_ENV"}
    return subprocess.run(["bash", str(tree / "scripts/workspace-contribute.sh"), *args], capture_output=True,
                          text=True, env=env, stdin=subprocess.DEVNULL, timeout=30)


def test_script_without_title_notes_the_placeholder_and_sends_no_title(tmp_path):
    tree = _script_tree(tmp_path)
    r = _run(tree, "--task", "general", str(tree / "draft.md"))
    assert r.returncode == 0, r.stderr
    assert "placeholder draft.general.<UTC time>" in r.stderr and len(r.stderr.strip().splitlines()) == 1
    assert json.loads(r.stdout)["title"] == ""


def test_script_with_title_sends_it_and_prints_no_note(tmp_path):
    tree = _script_tree(tmp_path)
    r = _run(tree, "--title", "A synthetic title", str(tree / "draft.md"))
    assert r.returncode == 0, r.stderr
    assert r.stderr == "" and json.loads(r.stdout)["title"] == "A synthetic title"


def test_script_without_a_file_prints_usage(tmp_path):
    tree = _script_tree(tmp_path)
    r = _run(tree, "--title", "A synthetic title")
    assert r.returncode == 64 and "--title" in r.stdout and "draft.<task>.<UTC time>" in r.stdout


# ── rule text for every agent ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("rel", ["scripts/agent-segmentation/onboarding-template.md", "config/platform-context.md"])
def test_rule_text_for_every_agent(rel):
    text = " ".join((REPO / rel).read_text(encoding="utf-8").split()).casefold()
    for phrase in ("every contribution has a title. send a real one.", "draft.<task>.<time>",
                   "all 22 contribution shape rules block", "read the 422, fix the front matter",
                   "never strip the check"):
        assert phrase in text, (rel, phrase)


def test_missing_title_is_derived_from_the_content_first(monkeypatch):
    """2026-12-23: the placeholder is the last resort; a body with a usable sentence gives the title."""
    monkeypatch.delenv(md.BLOCKING_ENV, raising=False)
    prep = gov.prepare_contribution(ACCOUNT, "general", "", "synthetic body\n", "sig", now=NOW)
    assert prep["title"] == "synthetic body" and prep["title_generated"] is True
    assert md.validate_front_matter(md.parse_front_matter(prep["doc"])[0], body="synthetic body\n") == []
