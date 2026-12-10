"""tests/scripts/test_demo_retired_20261210.py -- operator 2026-12-10: the standing demo stack is retired.

No live unit file under .config/containers/systemd or .config/systemd/user names a retired demo unit (as its
own file or in a dependency line), the retired folders hold them under a `.retired` suffix, the public demo and
client-preview hostnames answer 404 at the tunnel, and the scrubber the operator runs by hand stays live.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
QUADLETS = REPO / ".config/containers/systemd"
USER_UNITS = REPO / ".config/systemd/user"
Q_RETIRED = QUADLETS / "retired-20261210"
U_RETIRED = USER_UNITS / "retired-20261210"
S_RETIRED = REPO / "scripts/retired-20261210"

RETIRED_QUADLETS = (
    "corporatetraveldc-demo", "corporatetraveldc-demo-api", "corporatetraveldc-runner-demo",
    "corporatetraveldc-pgsql-demo", "corporatetraveldc-demo-portal-client", "corporatetraveldc-demo-portal-personal",
    "corporatetraveldc-client-demo@", "corporatetraveldc-second-brain-demo-archiver-daily",
)
RETIRED_USER_UNITS = (
    "corporatetraveldc-demo-archive.service", "corporatetraveldc-demo-archive.timer",
    "corporatetraveldc-demo-portals-boot.service",
    "corporatetraveldc-demo-source-refresh.service", "corporatetraveldc-demo-source-refresh.timer",
    "corporatetraveldc-second-brain-demo-archiver-daily.timer",
    "corporatetraveldc-client-demo-webdev-expiry@.service", "corporatetraveldc-client-demo-webdev-expiry@.timer",
)
# every systemd unit name the retired files defined (Quadlet X.container -> X.service)
RETIRED_UNIT_NAMES = tuple(q + ".service" for q in RETIRED_QUADLETS) + RETIRED_USER_UNITS
DEP_KEYS = ("After", "Before", "Wants", "Requires", "BindsTo", "PartOf", "Upholds", "Requisite", "OnFailure",
            "OnSuccess", "WantedBy", "RequiredBy", "Unit")


def _live_unit_files() -> list[Path]:
    out = [p for p in QUADLETS.iterdir() if p.is_file()]
    out += [p for d in QUADLETS.iterdir() if d.is_dir() and d.name.endswith(".d") for p in d.iterdir()]
    out += [p for p in USER_UNITS.iterdir() if p.is_file()]
    out += [p for d in USER_UNITS.iterdir() if d.is_dir() and d.name.endswith(".d") for p in d.iterdir()]
    return sorted(out)


def test_no_live_unit_file_is_a_retired_demo_unit():
    live = {p.name for p in _live_unit_files()}
    for q in RETIRED_QUADLETS:
        assert f"{q}.container" not in live, q
    assert not (QUADLETS / "corporatetraveldc-second-brain-demo-archiver-daily.container.d").exists()
    for u in RETIRED_USER_UNITS:
        assert u not in live, u


def test_no_live_unit_file_depends_on_a_retired_demo_unit():
    pat = re.compile(r"^\s*(%s)\s*=(.*)$" % "|".join(DEP_KEYS))
    for p in _live_unit_files():
        for line in p.read_text(errors="replace").splitlines():
            m = pat.match(line)
            if not m:
                continue
            names = m.group(2).split()
            for gone in RETIRED_UNIT_NAMES:
                assert gone not in names, f"{p.relative_to(REPO)}: {line.strip()}"


def test_the_retired_folders_hold_them_unloadable():
    for q in RETIRED_QUADLETS:
        assert (Q_RETIRED / f"{q}.container.retired").is_file(), q
    assert (Q_RETIRED / "corporatetraveldc-second-brain-demo-archiver-daily.container.d.retired"
            / "90-heavy-job-policy.conf").is_file()
    for u in RETIRED_USER_UNITS:
        assert (U_RETIRED / f"{u}.retired").is_file(), u
    # nothing in a retired folder keeps a name systemd or Quadlet would load
    for d in (Q_RETIRED, U_RETIRED):
        for p in d.rglob("*"):
            if p.is_file() and p.name != "README.md" and p.parent == d:
                assert p.name.endswith(".retired"), p
    for d in (Q_RETIRED, U_RETIRED, S_RETIRED):
        assert (d / "README.md").is_file(), d
    assert "Rebuild spec" in (S_RETIRED / "README.md").read_text()
    for t in S_RETIRED.glob("*test*.py"):
        assert t.name.startswith("retired_test_"), t


def test_retired_code_is_gone_and_the_scrubber_stays():
    for rel in ("src/demo/recorder.py", "src/demo/demo_api.py", "src/demo/promoted_archive.py",
                "src/poller/skills/second_brain_demo_archiver_daily.py", "scripts/backup/demo_archive.py",
                "Containerfile.demo", "scripts/demo-portal.sh", "scripts/new-client-demo.sh"):
        assert not (REPO / rel).exists(), rel
        assert (S_RETIRED / Path(rel).name).is_file(), rel
    for rel in ("scripts/scrub-demo-source.py", "src/demo/scrub_rules.py", "src/demo/ladd_timing.py",
                "src/demo/db.py", "src/demo/profiles.py", "src/common/pg_schema_demo/0001_demo_core.sql",
                "src/common/pg_schema/0099_demo_archive_days.sql", "scripts/demo-isolation-check.sh"):
        assert (REPO / rel).is_file(), rel


def test_demo_readiness_no_longer_reads_the_archive_table():
    src = (REPO / "src/demo/db.py").read_text()
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    assert "FROM demo_archive_days" not in code
    assert "def seed_status(seed_target: int, retention_days: int) -> dict:" in src


def test_public_demo_hostnames_answer_404_at_the_tunnel():
    cf = (REPO / "cloudflared/config.yml").read_text().splitlines()
    services = {}
    for i, line in enumerate(cf):
        m = re.match(r"^\s*-\s*hostname:\s*(\S+)", line)
        if m:
            services[m.group(1)] = cf[i + 1].split("service:", 1)[1].strip()
    runner = [h for h in services if h.startswith("dispatch-runner.")]
    preview = [h for h in services if h.startswith("client-preview.")]
    assert runner and preview
    for h in runner + preview:
        assert services[h] == "http_status:404", h


def test_dispatch_env_example_never_activates_demo_isolation():
    """Moved from the retired test_demo_quadlets_isolation.py: the flag would make production refuse itself."""
    dispatch = (REPO / "config/dispatch.env.example").read_text()
    assert "\nDISPATCH_DEMO_ISOLATION=1" not in dispatch
