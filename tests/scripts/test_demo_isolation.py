"""tests/scripts/test_demo_isolation.py -- 2026-10-16 demo/production database
split, relay 1: the tracked-file guards.

Operator rule (hard): the public demo is fed ONLY by a scrub from production
into a logically and physically separate database. These tests hold the
boundary in the tracked tree: quadlet mounts and env files, the production
hba rejects (before the catch-alls), the demo instance's own quadlet, the
backup exclusion, the boot order and rollout list, the sweep wiring, the env
examples, and scripts/demo-isolation-check.sh's logic against a fake podman.
Nothing here opens a socket or reads a secret value.

2026-12-10 (operator: the standing demo stack is retired, the demo is off by
default): the demo quadlets, the demo instance's quadlet and configs, the
refresh timer and the env examples moved to the retired folders
(.config/containers/systemd/retired-20261210/, scripts/retired-20261210/).
Their tracked-file tests went with them (git history at 9124fcc6 holds them).
What stays here is live: no live quadlet is a demo process or touches the demo
socket, the production hba rejects, the backup exclusion, the sweep wiring, the
retired units are out of the boot order and rollout list, and
scripts/demo-isolation-check.sh's logic (it still guards production).
"""
from __future__ import annotations

import os
import stat
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
QUADLETS = REPO / ".config/containers/systemd"
DEMO_SOCK = "corporatetraveldc-pgsql-demo-sock"
DEMO_DATA = "corporatetraveldc-pgsql-demo-data"
DEMO_APP = {"corporatetraveldc-demo-api", "corporatetraveldc-runner-demo"}


def active(p: Path) -> list[str]:
    return [l.strip() for l in p.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]


def demo_quadlets() -> list[Path]:
    out = []
    for p in sorted(QUADLETS.glob("*.container")):
        lines = active(p)
        if p.stem in DEMO_APP or "Environment=DISPATCH_ROLE=demo" in lines:
            out.append(p)
    return out


class NoLiveDemoQuadlets(unittest.TestCase):
    def test_no_live_quadlet_is_a_demo_process_or_touches_the_demo_instance(self):
        """2026-12-10: nothing under the live Quadlet directory is a demo app (by name or by
        DISPATCH_ROLE=demo), mounts the demo socket/data volumes, or is the demo instance."""
        self.assertEqual(demo_quadlets(), [])
        for p in sorted(QUADLETS.glob("*.container")):
            lines = active(p)
            with self.subTest(unit=p.name):
                self.assertFalse(any(DEMO_SOCK in l or DEMO_DATA in l for l in lines), p.name)
                self.assertNotEqual(p.stem, "corporatetraveldc-pgsql-demo")
                self.assertFalse(any("DISPATCH_DEMO_ISOLATION=1" in l for l in lines), p.name)


class ProductionHba(unittest.TestCase):
    def test_demo_rejects_precede_the_catch_alls(self):
        rows = [l.split() for l in active(REPO / "config/pg_hba.conf")]
        first_catch_all = next(i for i, r in enumerate(rows) if r[1] == "all" and r[2] == "all")
        rejects = [(i, r) for i, r in enumerate(rows) if r[-1] == "reject"]
        self.assertTrue(rejects, "no reject rows")
        self.assertTrue(all(i < first_catch_all for i, _ in rejects), "a reject row sits after a catch-all (never matched)")
        shapes = {tuple(r[:3]) for _, r in rejects}
        self.assertIn(("local", "all", "demo"), shapes)
        self.assertIn(("host", "all", "demo"), shapes)
        self.assertIn(("local", "corporatetraveldc_demo", "all"), shapes)
        self.assertTrue(all(r[-1] == "scram-sha-256" for r in rows if r[-1] != "reject"))


class Wiring(unittest.TestCase):
    def test_retired_demo_units_are_out_of_the_boot_order_and_rollout(self):
        """2026-12-10: pgsql-demo, demo (recorder), demo-api and runner-demo left the boot order and
        the rollout list with the standing demo stack."""
        text = (REPO / "scripts/stack-boot-ctl.sh").read_text()
        order = text[text.index("ORDER=("):]
        order = order[:order.index("\n)")]
        names = [l.strip().split(":")[0] for l in order.splitlines()[1:] if l.strip() and not l.strip().startswith("#")]
        for gone in ("pgsql-demo", "demo", "demo-api", "runner-demo"):
            self.assertNotIn(gone, names)
            self.assertNotIn(f'[{gone}]="${{UNIT_PREFIX}}{gone}"', text)
        so = (REPO / "scripts/serialized-rollout.sh").read_text()
        rows = [l.strip() for l in so.splitlines() if l.strip().startswith('"')]
        for gone in ("corporatetraveldc-pgsql-demo|", "corporatetraveldc-demo|", "corporatetraveldc-demo-api|",
                     "corporatetraveldc-runner-demo|"):
            self.assertFalse(any(r.startswith('"' + gone) for r in rows), gone)
        self.assertNotIn("Containerfile.demo", "\n".join(rows))

    def test_backup_excludes_the_demo_instance_and_says_so(self):
        bk = (REPO / "scripts/backup/ctdi-backup.sh").read_text()
        self.assertIn("BACKUP_EXCLUDED_INSTANCES=(corporatetraveldc-pgsql-demo)", bk)
        self.assertIn("rebuildable", bk.lower())
        self.assertNotIn('pg_dump_in "corporatetraveldc-pgsql-demo"', bk)
        self.assertNotIn("DEMO_PG=", bk)
        doc = (REPO / "docs/BACKUP.md").read_text()
        self.assertIn("corporatetraveldc-pgsql-demo", doc)

    def test_sweep_runs_the_live_check_and_pages_p4(self):
        sweep = (REPO / "scripts/scheduled-integrity-sweep.sh").read_text()
        self.assertIn('scripts/demo-isolation-check.sh" --quiet', sweep)
        i = sweep.index('ntfy_send "DEMO ISOLATION CHECK FAILED"')
        self.assertRegex(sweep[i:i + 400], r'\n\s+4\n')
        self.assertIn("${demo_iso_rc} -eq 0", sweep)
        self.assertIn("DEMO ISOLATION CHECK FAILED", (REPO / "docs/ALERT_REFERENCE.md").read_text())


# -- scripts/demo-isolation-check.sh against a fake podman ----------------------

FAKE_PODMAN = r'''#!/usr/bin/env bash
# fake podman for tests: answers ps / inspect / exec from the FAKE_* env.
cmd="$1"; shift
case "$cmd" in
  ps) printf '%s\n' $FAKE_RUNNING ;;
  inspect)
    name="$1"; fmt="$3"
    base="${name#systemd-}"
    if [[ "$fmt" == *Mounts* ]]; then
      var="FAKE_MOUNTS_${base//-/_}"; printf '%b' "${!var:-}"
    else
      var="FAKE_ENV_${base//-/_}"; printf '%b' "${!var:-}"
    fi ;;
  exec)
    # exec -i <container> sh -c '<script>' sh "<sql>"
    container="$2"; sql="${@: -1}"
    case "$sql" in
      *"/etc/corporatetraveldc/dispatch"*) [[ -n "${FAKE_ETC_VISIBLE:-}" ]] && exit 1; exit 0 ;;
      *"0002_demo_grants"*) echo "${FAKE_DEMO_0002-1}" ;;
      *role_table_grants*) printf '%s\n' ${FAKE_DEMO_GRANTS:-} ;;
      *rolbypassrls*) echo "${FAKE_DEMO_ATTRS:-false,false,false}" ;;
      *pg_stat_activity*) echo "${FAKE_PROD_SESSIONS:-0}" ;;
      *"rolname IN ('demo', 'demo_owner')"*) echo "${FAKE_PROD_DEMO_ROLES:-0}" ;;
      *rolsuper*) echo "${FAKE_DEMO_SUPERS:-}" ;;
      *"rolname = 'dispatch'"*) echo "${FAKE_DEMO_DISPATCH:-0}" ;;
      *pg_tables*) printf '%s\n' ${FAKE_DEMO_TABLES:-} ;;
      *) echo "" ;;
    esac ;;
  *) exit 0 ;;
esac
'''


def run_check(tmp_path: Path, **env) -> subprocess.CompletedProcess:
    bindir = tmp_path / "bin"; bindir.mkdir(exist_ok=True)
    fake = bindir / "podman"; fake.write_text(FAKE_PODMAN); fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    e = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    e.update({k: v for k, v in env.items()})
    return subprocess.run(["bash", str(REPO / "scripts/demo-isolation-check.sh")], capture_output=True, text=True, env=e)


CLEAN = dict(
    FAKE_RUNNING="corporatetraveldc-pgsql corporatetraveldc-pgsql-demo systemd-corporatetraveldc-demo-api systemd-corporatetraveldc-web",
    FAKE_MOUNTS_corporatetraveldc_demo_api="- /var/lib/corporatetraveldc-demo-source /var/lib/corporatetraveldc-demo-source\ncorporatetraveldc-pgsql-demo-sock /home/x/.local/share/containers/storage/volumes/corporatetraveldc-pgsql-demo-sock/_data /var/run/postgresql-demo\n",
    FAKE_ENV_corporatetraveldc_demo_api="DISPATCH_ROLE=demo\nDEMO_PG_USER=demo\nDEMO_PG_PASSWORD=not-a-real-value\n",
    FAKE_MOUNTS_corporatetraveldc_web="corporatetraveldc-pgsql-sock /x /var/run/postgresql\n- /var/lib/corporatetraveldc /var/lib/corporatetraveldc\n",
    FAKE_ENV_corporatetraveldc_web="DISPATCH_PG_PASSWORD=not-a-real-value\n",
    FAKE_PROD_SESSIONS="0", FAKE_PROD_DEMO_ROLES="0", FAKE_DEMO_SUPERS="", FAKE_DEMO_DISPATCH="0",
    FAKE_DEMO_TABLES="snapshots brief_archive meta demo_profiles chat_messages scrub_ledger schema_migrations",
    # 2026-10-19: the audited grant set after 0002 (unsorted on purpose: the check sorts)
    FAKE_DEMO_GRANTS="snapshots:SELECT meta:SELECT brief_archive:SELECT scrub_ledger:SELECT demo_profiles:SELECT "
                     "demo_profiles:INSERT demo_profiles:UPDATE chat_messages:SELECT chat_messages:INSERT chat_messages:DELETE",
)


class LiveCheckLogic(unittest.TestCase):
    def test_clean_system_passes_and_prints_no_values(self):
        r = run_check(Path(self._tmp()), **CLEAN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("clean", r.stdout)
        self.assertNotIn("not-a-real-value", r.stdout + r.stderr)

    def test_demo_container_with_production_socket_fails(self):
        env = dict(CLEAN, FAKE_MOUNTS_corporatetraveldc_demo_api="corporatetraveldc-pgsql-sock /x /var/run/postgresql\n")
        r = run_check(Path(self._tmp()), **env)
        self.assertEqual(r.returncode, 1); self.assertIn("production Postgres socket", r.stdout)

    def test_demo_container_with_live_tree_or_svc_or_prod_password_fails(self):
        env = dict(CLEAN, FAKE_MOUNTS_corporatetraveldc_demo_api="- /var/lib/corporatetraveldc /var/lib/corporatetraveldc\n- /etc/corporatetraveldc/svc /svc\n",
                   FAKE_ENV_corporatetraveldc_demo_api="DISPATCH_ROLE=demo\nDISPATCH_PG_PASSWORD=not-a-real-value\n")
        r = run_check(Path(self._tmp()), **env)
        self.assertEqual(r.returncode, 1)
        for s in ("live state tree", "scoped secret directory", "DISPATCH_PG_PASSWORD"):
            self.assertIn(s, r.stdout)
        self.assertNotIn("not-a-real-value", r.stdout + r.stderr)

    def test_role_detected_by_env_not_only_by_name(self):
        env = dict(CLEAN, FAKE_RUNNING=CLEAN["FAKE_RUNNING"] + " systemd-corporatetraveldc-other",
                   FAKE_MOUNTS_corporatetraveldc_other="corporatetraveldc-pgsql-sock /x /var/run/postgresql\n",
                   FAKE_ENV_corporatetraveldc_other="DISPATCH_ROLE=demo\n")
        r = run_check(Path(self._tmp()), **env)
        self.assertEqual(r.returncode, 1); self.assertIn("corporatetraveldc-other mounts the production", r.stdout)

    def test_production_instance_findings(self):
        r = run_check(Path(self._tmp()), **dict(CLEAN, FAKE_PROD_SESSIONS="2"))
        self.assertEqual(r.returncode, 1); self.assertIn("demo application name on the PRODUCTION", r.stdout)
        r = run_check(Path(self._tmp()), **dict(CLEAN, FAKE_PROD_DEMO_ROLES="1"))
        self.assertEqual(r.returncode, 1); self.assertIn("demo role exists on the PRODUCTION", r.stdout)

    def test_demo_instance_findings_and_not_running_is_info(self):
        r = run_check(Path(self._tmp()), **dict(CLEAN, FAKE_DEMO_SUPERS="postgres"))
        self.assertEqual(r.returncode, 1); self.assertIn("superuser role(s) other than demo_owner", r.stdout)
        r = run_check(Path(self._tmp()), **dict(CLEAN, FAKE_DEMO_TABLES=CLEAN["FAKE_DEMO_TABLES"] + " flight_events"))
        self.assertEqual(r.returncode, 1); self.assertIn("outside the demo set: flight_events", r.stdout)
        r = run_check(Path(self._tmp()), **dict(CLEAN, FAKE_DEMO_DISPATCH="1"))
        self.assertEqual(r.returncode, 1); self.assertIn("'dispatch' role exists on the demo", r.stdout)
        r = run_check(Path(self._tmp()), **dict(CLEAN, FAKE_RUNNING="corporatetraveldc-pgsql systemd-corporatetraveldc-web"))
        self.assertEqual(r.returncode, 0, r.stdout); self.assertIn("is not running (standing demo retired", r.stdout)

    def test_flipped_container_with_production_names_or_files_fails(self):
        """2026-10-19 relay 2: a DISPATCH_ROLE=demo container carrying any
        DISPATCH_PG_* name (dispatch.env loaded), mounting /etc/corporatetraveldc,
        or seeing dispatch.env inside is a finding; names only, never values."""
        env = dict(CLEAN, FAKE_ENV_corporatetraveldc_demo_api="DISPATCH_ROLE=demo\nDISPATCH_PG_DB=x\nDISPATCH_PG_USER=not-a-real-value\n")
        r = run_check(Path(self._tmp()), **env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("DISPATCH_PG_DB DISPATCH_PG_USER", r.stdout)
        self.assertNotIn("not-a-real-value", r.stdout + r.stderr)
        r = run_check(Path(self._tmp()), **dict(CLEAN, FAKE_ETC_VISIBLE="1"))
        self.assertEqual(r.returncode, 1); self.assertIn("visible inside the container", r.stdout)
        env = dict(CLEAN, FAKE_MOUNTS_corporatetraveldc_demo_api="- /etc/corporatetraveldc/demo.env /etc/x\n")
        r = run_check(Path(self._tmp()), **env)
        self.assertEqual(r.returncode, 1); self.assertIn("mounts from /etc/corporatetraveldc", r.stdout)
        # an UNflipped container (no DISPATCH_ROLE) is not held to 1b
        env = dict(CLEAN, FAKE_ENV_corporatetraveldc_demo_api="DISPATCH_PG_DB=x\n", FAKE_ETC_VISIBLE="1")
        r = run_check(Path(self._tmp()), **env)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_demo_role_grants_compared_after_0002(self):
        r = run_check(Path(self._tmp()), **CLEAN)
        self.assertEqual(r.returncode, 0, r.stdout); self.assertIn("demo role grants match the audited set", r.stdout)
        extra = dict(CLEAN, FAKE_DEMO_GRANTS=CLEAN["FAKE_DEMO_GRANTS"] + " snapshots:INSERT")
        r = run_check(Path(self._tmp()), **extra)
        self.assertEqual(r.returncode, 1); self.assertIn("grants differ from the audited set", r.stdout)
        missing = dict(CLEAN, FAKE_DEMO_GRANTS="snapshots:SELECT")
        self.assertEqual(run_check(Path(self._tmp()), **missing).returncode, 1)
        r = run_check(Path(self._tmp()), **dict(CLEAN, FAKE_DEMO_ATTRS="false,false,true"))
        self.assertEqual(r.returncode, 1); self.assertIn("TEMP", r.stdout)
        r = run_check(Path(self._tmp()), **dict(CLEAN, FAKE_DEMO_0002="0", FAKE_DEMO_GRANTS="snapshots:INSERT"))
        self.assertEqual(r.returncode, 0, r.stdout); self.assertIn("not applied yet", r.stdout)
        r = run_check(Path(self._tmp()), **dict(CLEAN, FAKE_DEMO_0002=""))
        self.assertEqual(r.returncode, 1); self.assertIn("could not read schema_migrations", r.stdout)

    def _tmp(self) -> str:
        import tempfile
        return tempfile.mkdtemp()


if __name__ == "__main__":
    unittest.main()
