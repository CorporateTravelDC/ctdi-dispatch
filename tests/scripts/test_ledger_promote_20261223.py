"""2026-12-23 (operator): the ledger-promote approval kind and publish auto-promotion for the vault master promoter
(scripts/vault-master-promote.py), the deferred half of the 12-09 spec. A batch of filed entries reaches a master only
through a signed ledger-promote request (one per master and batch, reused while pending, never expiring, pushed with
the quiet windows held) or a signed publish that cites the entries; nothing is auto-approved and the requester can
never approve. Synthetic entries and keys only; no network, no vault."""
from __future__ import annotations

import importlib.util
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from common import board_sign as bs
from common import db
from common import governance as gov
from common import reconcile_alert as ra

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("vmp_lp", ROOT / "scripts/vault-master-promote.py")
vmp = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(vmp)
ET = ZoneInfo("America/New_York")


def et(y, mo, d, h, mi=0) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=ET).timestamp()


def entry(day: str, word: str) -> str:
    return f"### 2026-01-{day} · [backs: Example {word}] · standing\n- **Item:** {word} entry.\n"


def plan_of(*entries):
    pend = []
    for i, (day, word) in enumerate(entries):
        t = entry(day, word)
        pend.append({"id": f"BL-2026-01-{day}-{vmp.sha8(t)}", "text": t, "source": f"2026010{i}T120000Z-x.md"})
    return {"name": "backing-ledger", "pending": pend, "sources": sorted({p["source"] for p in pend})}


class FakeApprovals:
    def __init__(self):
        self.made, self.st, self.withdrawn = [], {}, []

    def create(self, pattern, command, reasoning):
        rid = f"req-{len(self.made) + 1}"
        self.made.append((pattern, command))
        self.st[rid] = "pending"
        return rid

    def status(self, rid):
        return self.st.get(rid, "missing")

    def withdraw(self, rid):
        self.withdrawn.append(rid)
        self.st[rid] = "withdrawn"


def fresh_state():
    return {"batches": {}, "dropped": [], "published": {}}


# ── one request per batch, reused while pending ──────────────────────────────────────────────────────────────

def test_one_request_per_batch_lists_ids_and_headings_and_is_reused_while_pending():
    st, ap = fresh_state(), FakeApprovals()
    p = plan_of(("12", "B"), ("12", "C"))
    r1 = vmp.raise_batch(st, "backing-ledger", p, ap, 1.0)
    assert r1["new"] and r1["count"] == 2 and r1["pattern"].startswith("ledger-promote-backing-ledger-")
    pattern, command = ap.made[0]
    for e in p["pending"]:
        assert e["id"] in command and vmp.heading(e["text"]) in command
    p2 = plan_of(("12", "B"), ("12", "C"), ("19", "D"))           # a new entry arrives while the batch waits
    r2 = vmp.raise_batch(st, "backing-ledger", p2, ap, 2.0)
    assert not r2["new"] and r2["request_id"] == r1["request_id"] and len(ap.made) == 1


def test_after_an_allow_the_next_batch_holds_only_the_new_entries():
    st, ap = fresh_state(), FakeApprovals()
    r1 = vmp.raise_batch(st, "backing-ledger", plan_of(("12", "B")), ap, 1.0)
    ap.st[r1["request_id"]] = "allowed"
    p2 = plan_of(("12", "B"), ("19", "D"))
    r2 = vmp.raise_batch(st, "backing-ledger", p2, ap, 2.0)
    assert r2["new"] and r2["count"] == 1
    assert p2["pending"][1]["id"] in ap.made[1][1] and p2["pending"][0]["id"] not in ap.made[1][1]


# ── allow promotes only its batch; deny keeps entries out ────────────────────────────────────────────────────

def test_an_allowed_batch_approves_only_its_own_entries():
    st, ap = fresh_state(), FakeApprovals()
    p1 = plan_of(("12", "B"))
    r1 = vmp.raise_batch(st, "backing-ledger", p1, ap, 1.0)
    ap.st[r1["request_id"]] = "allowed"
    vmp.refresh(st, ap)
    vmp.raise_batch(st, "backing-ledger", plan_of(("12", "B"), ("19", "D")), ap, 2.0)   # D waits, pending
    ok = vmp.approved(st, "backing-ledger")
    assert set(ok) == {p1["pending"][0]["id"]} and ok[p1["pending"][0]["id"]] == f"approval {r1['request_id']}"
    block = vmp.compose_block("backing-ledger", p1, "dated-heading", "2026-01-20 12:00Z", ok)
    assert f"promoted-id: {p1['pending'][0]['id']}" in block and f"approval {r1['request_id']}" in block
    vmp.mark_promoted(st, "backing-ledger", set(ok))
    assert st["batches"][r1["pattern"]]["status"] == "promoted" and vmp.approved(st, "backing-ledger") == {}


def test_a_denied_batch_stays_out_and_is_not_asked_again():
    st, ap = fresh_state(), FakeApprovals()
    p = plan_of(("12", "B"))
    r = vmp.raise_batch(st, "backing-ledger", p, ap, 1.0)
    ap.st[r["request_id"]] = "denied"
    assert vmp.raise_batch(st, "backing-ledger", p, ap, 2.0) is None and len(ap.made) == 1
    assert vmp.approved(st, "backing-ledger") == {}


def test_drop_withdraws_the_open_batch_and_the_next_one_leaves_the_entry_out():
    st, ap = fresh_state(), FakeApprovals()
    p = plan_of(("12", "B"), ("12", "C"))
    r = vmp.raise_batch(st, "backing-ledger", p, ap, 1.0)
    gone = p["pending"][0]["id"]
    assert vmp.drop(st, gone, ap) == r["pattern"] and ap.withdrawn == [r["request_id"]]
    r2 = vmp.raise_batch(st, "backing-ledger", p, ap, 2.0)
    assert r2["new"] and r2["count"] == 1 and gone not in ap.made[1][1]


def test_the_operator_catch_up_closes_a_pending_batch_and_names_its_request():
    st, ap = fresh_state(), FakeApprovals()
    p = plan_of(("12", "B"))
    r = vmp.raise_batch(st, "backing-ledger", p, ap, 1.0)
    stale = vmp.mark_promoted(st, "backing-ledger", {p["pending"][0]["id"]})
    assert stale == [r["request_id"]] and st["batches"][r["pattern"]]["status"] == "promoted"


# ── publish auto-promotion ──────────────────────────────────────────────────────────────────────────────────

def post(draft: bool, ids: list[str], inline: bool = True) -> str:
    cite = f"backing: [{', '.join(ids)}]\n" if inline else "backing:\n" + "".join(f"  - {i}\n" for i in ids)
    return f"---\ntitle: \"Example post\"\ndraft: {'true' if draft else 'false'}\n{cite}---\n\n# Example post\n"


def test_front_matter_backing_reads_both_list_forms_and_skips_drafts():
    a, b = "BL-2026-01-12-0123abcd", "BL-2026-01-19-89abcdef"
    assert vmp.front_matter_backing(post(False, [a, b])) == (True, sorted([a, b]))
    assert vmp.front_matter_backing(post(False, [a], inline=False)) == (True, [a])
    assert vmp.front_matter_backing(post(True, [a])) == (False, [])
    assert vmp.front_matter_backing("# no front matter\n") == (False, [])


def test_a_signed_publish_promotes_only_the_cited_waiting_entries(tmp_path):
    p = plan_of(("12", "B"), ("12", "C"), ("19", "D"))
    cited, other = p["pending"][0]["id"], p["pending"][1]["id"]
    md = tmp_path / "_md"; md.mkdir()
    (md / "example-post.md").write_text(post(False, [cited, "BL-2026-01-05-ffffffff"]))   # second id is not waiting
    (md / "draft-post.md").write_text(post(True, [other]))
    (md / "unsigned-post.md").write_text(post(False, [other]))
    verify = lambda repo, f: None if f.stem == "unsigned-post" else "0" * 40
    cites = vmp.publish_citations(tmp_path, verify)
    assert set(cites) == {cited, "BL-2026-01-05-ffffffff"}
    st, ap = fresh_state(), FakeApprovals()
    vmp.approval_round({}, [p], st, ap, 1.0, None, None, cites)
    assert set(st["published"]) == {cited}                         # only an entry that actually waits
    ok = vmp.approved(st, "backing-ledger")
    assert set(ok) == {cited} and ok[cited].startswith("approved-by-publish example-post ")
    assert cited not in ap.made[0][1] and other in ap.made[0][1]   # the request asks only for the rest


# ── the push: once a day per batch, quiet windows held, push + email ───────────────────────────────────────

def test_the_request_push_is_held_through_a_quiet_window_and_sent_after(tmp_path, monkeypatch):
    monkeypatch.setenv("RECONCILE_ALERT_STATE", str(tmp_path / "alerts.json"))
    sent = []
    monkeypatch.setattr(ra, "SENDER", lambda n: sent.append(n) or True, raising=False)
    st, ap = fresh_state(), FakeApprovals()
    p = plan_of(("12", "B"))
    vmp.approval_round({}, [p], st, ap, et(2026, 12, 23, 21, 30), ra.alert, ra.resolve)    # inside 21:00-22:00 ET
    assert sent == []
    assert ra.flush(et(2026, 12, 23, 22, 5)) == 1 and sent[0]["kind"] == "ledger_promote_request"
    assert "scripts/approve.sh list" in sent[0]["message"]
    vmp.approval_round({}, [p], st, ap, et(2026, 12, 23, 23, 0), ra.alert, ra.resolve)     # same day: no repeat
    assert len(sent) == 1
    ap.st[next(iter(st["batches"].values()))["request_id"]] = "allowed"
    vmp.approval_round({}, [p], st, ap, et(2026, 12, 24, 9, 0), ra.alert, ra.resolve)      # resolved notice
    assert sent[-1]["kind"] == ra.KIND_RESOLVED


# ── governance: never expires, and the requester can never approve ────────────────────────────────────────

def _key(tmp_path, name):
    k = tmp_path / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"{name}@x", "-f", str(k)], check=True)
    return str(k), (tmp_path / f"{name}.pub").read_text().strip()


@pytest.fixture
def g(tmp_path):
    db.init_db()
    gov._ensure_approvals()
    with db.conn() as c:
        c.execute("DELETE FROM approval_requests"); c.execute("DELETE FROM approval_signers")
    priv, pub = _key(tmp_path, "appr")
    db.board_signer_upsert("op", _key(tmp_path, "op")[1], "op@x", role="admin", kind="human")
    gov.approval_signer_upsert("op", pub)
    return {"priv": priv}


def _sign(g, rid, action, signer="op"):
    with db.conn() as c:
        row = dict(c.execute("SELECT * FROM approval_requests WHERE id = ?", (rid,)).fetchone())
    sig = bs.sign_with_ssh_keygen(g["priv"], gov.approval_canonical(row, action), gov.NAMESPACE_APPROVAL)
    return gov.resolve_signed(rid, action, signer, sig)


def test_a_ledger_promote_request_never_expires_and_an_operator_signature_allows_it(g):
    assert "ledger-promote" in gov.APPROVAL_KINDS and "ledger-promote" in gov.NO_EXPIRY_KINDS
    rid = vmp.Approvals().create("ledger-promote-backing-ledger-0123abcd", "append BL-2026-01-12-0123abcd", "x")
    with db.conn() as c:
        row = dict(c.execute("SELECT created_at, expires_at, kind, requester FROM approval_requests WHERE id = ?",
                             (rid,)).fetchone())
    assert row["expires_at"] - row["created_at"] >= 10 * 365 * 86400 - 1
    assert row["kind"] == "ledger-promote" and row["requester"] == vmp.REQUESTER
    assert _sign(g, rid, "allow")["status"] == "allowed" and vmp.Approvals().status(rid) == "allowed"


def test_the_requester_can_never_approve_its_own_request(g):
    r = gov.create_approval("ledger-promote-casebook-0123abcd", "append G1", kind="ledger-promote",
                            requester="op", ttl_seconds=gov.approval_ttl("ledger-promote"))
    with pytest.raises(gov.GovernanceError) as e:
        _sign(g, r["id"], "allow")
    assert e.value.status == 403 and "own request" in e.value.detail
    assert gov.approval_view(r["id"])["status"] == "pending"
    rid = vmp.Approvals().create("ledger-promote-casebook-89abcdef", "append G2", "x")
    with pytest.raises(gov.GovernanceError):                         # the box is never a human approval signer
        _sign(g, rid, "allow", signer=vmp.REQUESTER)
