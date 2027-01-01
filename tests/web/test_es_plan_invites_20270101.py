"""
tests/web/test_es_plan_invites_20270101.py -- paid-plan reader invites (operator 2027-01-01): monthly / annual limits
with grace, the hand-validated batch (stage -> review -> approve), renewals that keep the link, the automation seam
apply_plan_event() (idempotent on ext_ref), and the retirement of the members-era readers. Stand-in emails use
example.com only (docs/SYNTHETIC_FIXTURES.md).
"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from common import db  # noqa: E402
from common import es_invites as es  # noqa: E402

ME = "operator"
DAY = 86400


@pytest.fixture(autouse=True)
def clean():
    db.init_db()
    with db.conn() as c:
        es.ensure(c)
        for t in ("es_grants", "es_promos", "es_exchanges", "es_sessions", "es_invite_settings", "es_invite_events",
                  "es_plan_batches", "es_plan_rows", "es_plan_events"):
            c.execute(f"DELETE FROM {t}")
        c.execute("UPDATE exec_standard_sources SET enabled = 1, cap = NULL")


def _sign_in(url):
    x = parse_qs(urlparse(es.claim_invite(url.rsplit("/i/", 1)[1])).query)["x"][0]
    return es.exchange(x)[0]


def _grant(gid):
    with db.conn() as c:
        return dict(c.execute("SELECT * FROM es_grants WHERE id = ?", (gid,)).fetchone())


def test_plan_limits_and_grace():
    t0 = 1_800_000_000.0
    assert es.plan_period("monthly", t0) == (t0 + 31 * DAY, t0 + 34 * DAY)
    assert es.plan_period("annual", t0) == (t0 + 366 * DAY, t0 + 369 * DAY)
    assert es.normalize_plan("Founding") == "annual" and es.normalize_plan("month") == "monthly"
    with pytest.raises(es.InviteError):
        es.normalize_plan("lifetime")


def test_renew_issues_once_then_extends_the_same_link():
    r = es.renew(ME, "reader@example.com", "monthly")
    assert r["action"] == "issued" and r["url"]
    sid = _sign_in(r["url"])
    g = _grant(r["grant"])
    assert g["plan"] == "monthly" and abs(g["expires_at"] - g["paid_until"] - 3 * DAY) < 1
    r2 = es.renew(ME, "reader@example.com", "annual")
    assert r2["action"] == "extended" and r2["grant"] == r["grant"] and r2["url"] is None
    g2 = _grant(r["grant"])
    # extended from the paid end, not from now: 31 + 366 days
    assert abs(g2["paid_until"] - g["paid_until"] - 366 * DAY) < 1 and g2["plan"] == "annual"
    assert es.session_check(sid) == r["grant"]           # devices stay signed in


def test_plan_invite_lapses_after_grace():
    r = es.renew(ME, "reader@example.com", "monthly")
    code = r["url"].rsplit("/i/", 1)[1]
    assert es.claim_invite(code, now=time.time() + 33 * DAY)
    with pytest.raises(es.InviteError):
        es.claim_invite(code, now=time.time() + 35 * DAY)


def test_stage_issues_nothing_and_reports_lines_not_emails():
    text = "email,name,plan\nalice@example.com,Alice,monthly\nnot-an-email,Bob,annual\nalice@example.com,,annual\n" \
           "carol@example.com,Carol,\n"
    r = es.plan_stage(ME, text)
    assert r["total"] == 4 and len(r["problems"]) == 3
    assert all("example.com" not in p for p in r["problems"])
    assert {p.split(":")[0] for p in r["problems"]} == {"line 3", "line 4", "line 5"}
    with db.conn() as c:
        assert c.execute("SELECT count(*) FROM es_grants").fetchone()[0] == 0
    with pytest.raises(es.InviteError, match="nothing issued"):
        es.plan_approve(ME, r["batch"], "checked against the subscriber export")


def test_approve_issues_and_extends_and_is_single_use():
    es.renew(ME, "bob@example.com", "monthly")
    r = es.plan_stage(ME, "alice@example.com,Alice,annual\nbob@example.com,Bob,monthly\ncarol@example.com,,founding\n")
    assert r["by_plan"] == {"annual": 2, "monthly": 1} and r["extend"] == 1 and r["issue"] == 2 and not r["problems"]
    with pytest.raises(es.InviteError, match="reason"):
        es.plan_approve(ME, r["batch"], "")
    a = es.plan_approve(ME, r["batch"], "checked against the subscriber export")
    assert len(a["issued"]) == 2 and a["extended"] == 1
    assert {i["plan"] for i in a["issued"]} == {"annual"}
    with pytest.raises(es.InviteError, match="not staged|approved"):
        es.plan_approve(ME, r["batch"], "again")
    assert es.plan_review(r["batch"])["state"] == "approved"


def test_refuse_blocks_approval():
    r = es.plan_stage(ME, "alice@example.com,Alice,annual\n")
    es.plan_refuse(ME, r["batch"], "wrong list")
    with pytest.raises(es.InviteError):
        es.plan_approve(ME, r["batch"], "checked")


def test_apply_plan_event_is_idempotent_on_ext_ref():
    a = es.apply_plan_event("stripe", "reader@example.com", "monthly", "paid", "evt_test_0001")
    assert a["result"] == "issued" and a["url"]
    again = es.apply_plan_event("stripe", "reader@example.com", "monthly", "paid", "evt_test_0001")
    assert again["replay"] and again["url"] is None and again["grant"] == a["grant"]
    g1 = _grant(a["grant"])["paid_until"]
    es.apply_plan_event("stripe", "reader@example.com", "monthly", "renewed", "evt_test_0002")
    assert abs(_grant(a["grant"])["paid_until"] - g1 - 31 * DAY) < 1
    c = es.apply_plan_event("stripe", "reader@example.com", None, "cancelled", "evt_test_0003")
    assert c["result"] == "runs to the end of the period" and not _grant(a["grant"])["revoked_at"]
    f = es.apply_plan_event("stripe", "reader@example.com", None, "refunded", "evt_test_0004")
    assert f["result"] == "revoked" and _grant(a["grant"])["revoked_at"]
    with db.conn() as cn:
        dump = repr([dict(x) for x in cn.execute("SELECT * FROM es_plan_events").fetchall()])
    assert "reader@example.com" not in dump
    with pytest.raises(es.InviteError):
        es.apply_plan_event("stripe", "reader@example.com", "monthly", "chargeback", "evt_test_0005")
    with pytest.raises(es.InviteError):
        es.apply_plan_event("stripe", "reader@example.com", "monthly", "paid", "bad ref with spaces")


def test_retire_members_readers_keeps_plans_and_promos():
    old = es.invite_issue(ME, "old@example.com", "Old Reader")
    guest = es.invite_issue(ME, None, "a named guest")
    sid = _sign_in(old["url"])
    plan = es.renew(ME, "paid@example.com", "annual")
    promo = es.promo_create(ME, "stand", uses=5)
    assert es.readers_template() == [("old@example.com", "Old Reader")]
    r = es.retire_members_readers(ME)
    assert r == {"revoked": 2, "devices_signed_out": 1}
    assert es.session_check(sid) is None and _grant(guest["grant"])["revoked_at"]
    assert not _grant(plan["grant"])["revoked_at"]
    assert es.redeem_promo(promo["code"])                 # promos keep working
    assert es.retire_members_readers(ME) == {"revoked": 0, "devices_signed_out": 0}   # safe to rerun
    assert es.plan_counts()["members_era"] == 0 and es.plan_counts()["annual"] == 1


def _cli(tmp_path, *args, stdin=None):
    env = dict(os.environ, GOV_EXEC_LOCAL="1", HOME=str(tmp_path), USER="operator", PYTHONPATH=str(REPO / "src"),
               DISPATCH_DB=str(db._db_path()))   # the same isolated file this test uses (conftest)
    return subprocess.run(["bash", str(REPO / "scripts/es-invite.sh"), *args], env=env, input=stdin,
                          capture_output=True, text=True, timeout=60)


def test_cli_stage_review_approve_writes_links_to_a_private_file(tmp_path):
    f = tmp_path / "plans.csv"
    f.write_text("email,name,plan\nalice@example.com,Alice,monthly\nbob@example.com,Bob,annual\n")
    st = _cli(tmp_path, "plan-stage", str(f))
    assert st.returncode == 0, st.stderr
    assert "example.com" not in st.stdout and "monthly 1" in st.stdout
    batch = st.stdout.split()[1].rstrip(":")
    rv = _cli(tmp_path, "plan-review", batch)
    assert rv.returncode == 0 and "2 new link(s)" in rv.stdout and "example.com" not in rv.stdout
    ap = _cli(tmp_path, "plan-approve", batch, "--reason", "checked")
    assert ap.returncode == 0, ap.stderr
    out = [p for p in tmp_path.glob("es-invites-*.csv")]
    assert len(out) == 1 and stat.S_IMODE(out[0].stat().st_mode) == 0o600
    body = out[0].read_text()
    assert body.count("/i/") == 2 and "/i/" not in ap.stdout + ap.stderr


def test_cli_retire_needs_yes_and_template_is_private(tmp_path):
    es.invite_issue(ME, "old@example.com", "Old Reader")
    tp = _cli(tmp_path, "readers-template")
    assert tp.returncode == 0, tp.stderr
    t = list(tmp_path.glob("es-readers-*.csv"))
    assert len(t) == 1 and stat.S_IMODE(t[0].stat().st_mode) == 0o600
    assert "old@example.com,Old Reader," in t[0].read_text() and "example.com" not in tp.stdout + tp.stderr
    no = _cli(tmp_path, "retire-readers")
    assert no.returncode != 0 and "--yes" in no.stderr
    yes = _cli(tmp_path, "retire-readers", "--yes")
    assert yes.returncode == 0 and "1 members-era invite(s) revoked" in yes.stdout


# -- the permanent editor/author invite (operator 2027-01-01) -----------------------------------------------

def test_author_invite_is_permanent_and_signs_in():
    r = es.author_issue(ME, "author@example.com")
    g = _grant(r["grant"])
    assert g["plan"] == es.AUTHOR_PLAN and g["expires_at"] is None and g["paid_until"] is None
    assert g["max_devices"] == es.AUTHOR_DEFAULT_DEVICES
    assert _sign_in(r["url"])
    with pytest.raises(es.InviteError) as e:                # one live author invite per email
        es.author_issue(ME, "author@example.com")
    assert e.value.status == 409


def test_author_invite_survives_retirement_plans_and_payment_events():
    a = es.author_issue(ME, "author@example.com")
    es.invite_issue(ME, "old@example.com")                  # a members-era reader
    r = es.retire_members_readers(ME)
    assert r["revoked"] == 1 and _grant(a["grant"])["revoked_at"] is None
    with pytest.raises(es.InviteError) as e:
        es.renew(ME, "author@example.com", "monthly")
    assert e.value.status == 409
    for kind in ("paid", "refunded"):
        out = es.apply_plan_event(ME, "author@example.com", "annual", kind, f"evt_author_{kind}")
        assert out["result"] == "author invite: unchanged" and out["grant"] == a["grant"]
    g = _grant(a["grant"])
    assert g["revoked_at"] is None and g["expires_at"] is None and g["plan"] == es.AUTHOR_PLAN
    assert es.plan_counts()["author"] == 1 and es.plan_counts()["members_era"] == 0


def test_author_email_in_a_plan_batch_is_a_problem():
    es.author_issue(ME, "author@example.com")
    r = es.plan_stage(ME, "author@example.com,Author,annual\nreader@example.com,Reader,monthly\n")
    assert r["problems"] and "author@example.com" not in " ".join(r["problems"])
    with pytest.raises(es.InviteError):
        es.plan_approve(ME, r["batch"], "test")


def test_author_invite_ends_only_on_an_explicit_revoke():
    a = es.author_issue(ME, "author@example.com")
    _sign_in(a["url"])
    r = es.revoke_grant(ME, a["grant"], "test")
    assert r["devices_signed_out"] == 1 and _grant(a["grant"])["revoked_at"]
