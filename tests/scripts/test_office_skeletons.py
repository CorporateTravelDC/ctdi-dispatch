"""
tests/scripts/test_office_skeletons.py

(operator 2026-10-20) Office skeletons for the CFO, Executive Assistant and
Chief of Staff profiles: Firefly III, Paperless-ngx, Valkey, optional Vikunja,
on a third Postgres instance (corporatetraveldc-pgsql-office). TEMPLATES,
disabled until after the feature freeze. What these tests hold:

  * every skeleton quadlet: no [Install] section, a pinned tag (no :latest, no
    AutoUpdate), its own /etc/corporatetraveldc/<svc>-secrets.env (never the
    platform env files), a memory cap, Slice=production.slice,
    NoNewPrivileges, the office networks only, tailnet-only publishes;
  * no SQLite anywhere: Paperless PAPERLESS_DBENGINE=postgresql, Vikunja
    VIKUNJA_DATABASE_TYPE=postgres, Firefly DB_CONNECTION=pgsql, set in the
    tracked quadlet and never overridable from a secrets example;
  * absent from every boot / stack / rollout / backup script and every timer;
  * the office instance's hba, config and init SQL; production hba rejects the
    office roles by name;
  * scripts/office-skeleton-ctl.py: fill generates and is rerun-safe, check
    finds the bad states, nothing secret is printed or put on argv;
  * the split profiles, their glossary slices and the crossover composition.
(operator 2026-11-27) The vertical skeletons (VERTICAL-SKELETONS.md): FreshRSS and whisper.cpp
ENABLED -- started after boot, with the office database, by corporatetraveldc-office-enabled.timer
(office-skeleton-ctl.py start-enabled), still with no [Install] and outside every stack script --
and Umami, the Firefly III data importer and Twenty (server + worker) as disabled templates.
Offline; never touches /etc, podman or the network.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SKEL = REPO / ".config/containers/systemd/office-skeletons"
QUADLETS = REPO / ".config/containers/systemd"
UNITS = {
    "corporatetraveldc-pgsql-office": "pgsql-office",
    "corporatetraveldc-valkey-office": "valkey-office",
    "corporatetraveldc-firefly": "firefly",
    "corporatetraveldc-paperless": "paperless",
    "corporatetraveldc-vikunja": "vikunja",
    "corporatetraveldc-umami": "umami",
    "corporatetraveldc-firefly-importer": "firefly-importer",
    "corporatetraveldc-freshrss": "freshrss",
    "corporatetraveldc-whisper": "whisper",
    "corporatetraveldc-twenty": "twenty",
    "corporatetraveldc-twenty-worker": "twenty",
}
ENABLED = ("corporatetraveldc-pgsql-office", "corporatetraveldc-freshrss", "corporatetraveldc-whisper")
NO_SECRETS = {"corporatetraveldc-whisper"}          # stateless, no credential, tailnet-only
# 2026-12-21 (operator: every image on Debian 13 trixie): whisper is built locally from Containerfile.whisper (pinned
# base digest, APT_SNAPSHOT pin, pinned upstream commit + sha256), so its quadlet names the local image, not a registry
# tag. tests/scripts/test_trixie_rebase_whisper_rssbridge_20261221.py holds the Containerfile pins.
LOCAL_BUILD = {"corporatetraveldc-whisper": ("localhost/corporatetraveldc-whisper:latest", "Containerfile.whisper")}
STARTER = ("corporatetraveldc-office-enabled.service", "corporatetraveldc-office-enabled.timer")
BACKEND = {"corporatetraveldc-pgsql-office", "corporatetraveldc-valkey-office"}
TAILNET = "100.x.x.x"


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def active(path: Path) -> list[str]:
    return [l.strip() for l in path.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]


def keys(path: Path, key: str) -> list[str]:
    return [l.split("=", 1)[1] for l in active(path) if l.startswith(key + "=")]


def env_of(path: Path) -> dict[str, str]:
    """Environment= read the way systemd reads it (2026-12-24): a line holds space-separated assignments, and a
    value with spaces survives only inside quotes. An unquoted FRESHRSS_INSTALL therefore yields its first word
    alone, which is exactly what the container received during the 12-02..12-24 crash loop."""
    import shlex
    out: dict[str, str] = {}
    for line in keys(path, "Environment"):
        for assign in shlex.split(line):
            if "=" in assign:
                k, v = assign.split("=", 1)
                out[k] = v
    return out


# ------------------------------------------------------------------ quadlets
def test_the_skeleton_set_is_exactly_these_files():
    names = sorted(p.name for p in SKEL.iterdir())
    assert names == sorted([f"{u}.container" for u in UNITS] + ["office-db.network", "office-web.network"])


@pytest.mark.parametrize("unit", sorted(UNITS))
def test_no_install_section_and_no_boot_hooks(unit):
    lines = active(SKEL / f"{unit}.container")
    assert "[Install]" not in lines
    assert not any(l.startswith(("WantedBy=", "RequiredBy=", "UpheldBy=", "Alias=")) for l in lines)
    for net in ("office-db.network", "office-web.network"):
        assert "[Install]" not in active(SKEL / net)


@pytest.mark.parametrize("unit", sorted(UNITS))
def test_image_is_pinned_and_never_auto_updates(unit):
    q = SKEL / f"{unit}.container"
    (image,) = keys(q, "Image")
    if unit in LOCAL_BUILD:
        want, cf = LOCAL_BUILD[unit]
        assert image == want and (REPO / cf).is_file(), (image, cf)
        assert not keys(q, "AutoUpdate"), "a locally built office image changes only by a signed rebuild"
        return
    assert image.startswith(("docker.io/", "ghcr.io/")) and not image.startswith("localhost/")
    image, _, digest = image.partition("@")
    assert not digest or re.fullmatch(r"sha256:[0-9a-f]{64}", digest), digest
    repo_part, _, tag = image.rpartition(":")
    assert repo_part and tag and "/" not in tag, image
    assert tag != "latest" and not tag.startswith(("latest", "develop", "dev", "unstable", "nightly")), image
    assert not keys(q, "AutoUpdate"), "a dormant template never changes underneath"


def test_pins_are_the_verified_tags():
    images = {u: keys(SKEL / f"{u}.container", "Image")[0] for u in UNITS}
    assert images == {
        "corporatetraveldc-pgsql-office": "docker.io/library/postgres:16-alpine",   # the production line (canary path)
        "corporatetraveldc-valkey-office": "docker.io/valkey/valkey:8.1.10-alpine",
        "corporatetraveldc-firefly": "docker.io/fireflyiii/core:version-6.7.9",
        "corporatetraveldc-paperless": "docker.io/paperlessngx/paperless-ngx:3.3.3",
        "corporatetraveldc-vikunja": "docker.io/vikunja/vikunja:2.7.0",
        # 2026-11-27, arm64 manifest digests resolved read-only that day (skopeo inspect --raw)
        "corporatetraveldc-umami": "ghcr.io/umami-software/umami:3.5.0@sha256:b4d5eb12d9ee8503ef9c70538c7fd2babd037ae660c5fbef39c728dc8f4ed398",
        "corporatetraveldc-firefly-importer": "docker.io/fireflyiii/data-importer:version-2.3.5@sha256:382dc6d4e71e21ad4117406e043bf4a221820e9a67b9f0e43725881f345b61dc",
        "corporatetraveldc-freshrss": "docker.io/freshrss/freshrss:1.31.0@sha256:97d4bd1ac3a00eaa7ff9b759d98490e149e6d4fa9619c982c345268f1921a660",
        "corporatetraveldc-whisper": "localhost/corporatetraveldc-whisper:latest",   # 2026-12-21: built on trixie
        "corporatetraveldc-twenty": "docker.io/twentycrm/twenty:v2.64.1@sha256:8e4ed75db13d96d1e378e1ee508a66ba22fe2ba11a6d5777a74b377b52ede29c",
        "corporatetraveldc-twenty-worker": "docker.io/twentycrm/twenty:v2.64.1@sha256:8e4ed75db13d96d1e378e1ee508a66ba22fe2ba11a6d5777a74b377b52ede29c",
    }


def test_moving_tags_are_pinned_by_digest():
    for unit in ("corporatetraveldc-umami", "corporatetraveldc-twenty",
                 "corporatetraveldc-twenty-worker", "corporatetraveldc-freshrss", "corporatetraveldc-firefly-importer"):
        assert "@sha256:" in keys(SKEL / f"{unit}.container", "Image")[0], unit


@pytest.mark.parametrize("unit,svc", sorted(UNITS.items()))
def test_own_secrets_file_only(unit, svc):
    files = keys(SKEL / f"{unit}.container", "EnvironmentFile")
    if unit in NO_SECRETS:
        assert files == [], f"{unit} holds no credential"
        return
    assert files == [f"/etc/corporatetraveldc/{svc}-secrets.env"]
    assert (REPO / f"config/{svc}-secrets.env.example").is_file()
    text = (SKEL / f"{unit}.container").read_text()
    for forbidden in ("dispatch.env", "dispatch-secrets.env", "/svc/", "pgsql-secrets.env", "pgsql-demo-secrets.env",
                      "demo.env", "demo-secrets.env"):
        assert not any(forbidden in f for f in files), forbidden
    assert not re.search(r"^EnvironmentFile=.*dispatch", text, re.M)


@pytest.mark.parametrize("unit", sorted(UNITS))
def test_resource_caps_slice_and_hardening(unit):
    q = SKEL / f"{unit}.container"
    assert re.fullmatch(r"\d+m", keys(q, "Memory")[0])
    assert keys(q, "Slice") == ["production.slice"]
    assert keys(q, "NoNewPrivileges") == ["true"]
    assert keys(q, "CPUQuota"), "a CPU cap on every skeleton unit"
    assert keys(q, "ContainerName") == [unit]


def test_networks_backend_internal_and_publishes_tailnet_only():
    db = active(SKEL / "office-db.network")
    assert "Internal=true" in db
    assert "Internal=true" not in active(SKEL / "office-web.network")
    for unit in UNITS:
        q = SKEL / f"{unit}.container"
        nets = keys(q, "Network")
        ports = keys(q, "PublishPort")
        if unit in BACKEND or unit == "corporatetraveldc-twenty-worker":
            assert nets == ["office-db.network"], unit
            assert ports == [], f"{unit} is never published"
        elif unit in ("corporatetraveldc-whisper", "corporatetraveldc-firefly-importer"):
            assert nets == ["office-web.network"], f"{unit} has no database: never on office-db"
            assert len(ports) == 1 and ports[0].startswith(TAILNET + ":"), unit
        else:
            assert nets == ["office-db.network", "office-web.network"], unit
            assert len(ports) == 1 and ports[0].startswith(TAILNET + ":"), unit
    published = [keys(SKEL / f"{u}.container", "PublishPort")[0].split(":")[1] for u in UNITS
                 if keys(SKEL / f"{u}.container", "PublishPort")]
    assert sorted(published) == ["8101", "8102", "8103", "8104", "8105", "8106", "8107", "8108"]


def test_no_live_quadlet_joins_or_names_the_office_stack():
    for p in sorted(QUADLETS.glob("*.container")):
        text = p.read_text()
        assert "office-db" not in text and "office-web" not in text, p.name
        assert not any(u in text for u in UNITS), p.name
    assert not any(p.stem in UNITS for p in QUADLETS.glob("*.container")), "skeletons live in the subdirectory only"


# ------------------------------------------------------------------ no SQLite
def test_every_app_pins_postgresql_in_the_tracked_quadlet():
    assert env_of(SKEL / "corporatetraveldc-paperless.container")["PAPERLESS_DBENGINE"] == "postgresql"
    assert env_of(SKEL / "corporatetraveldc-vikunja.container")["VIKUNJA_DATABASE_TYPE"] == "postgres"
    assert env_of(SKEL / "corporatetraveldc-firefly.container")["DB_CONNECTION"] == "pgsql"
    for unit, k in (("corporatetraveldc-paperless", "PAPERLESS_DBHOST"), ("corporatetraveldc-vikunja", "VIKUNJA_DATABASE_HOST"),
                    ("corporatetraveldc-firefly", "DB_HOST"), ("corporatetraveldc-freshrss", "FRESHRSS_DB_HOST")):
        assert env_of(SKEL / f"{unit}.container")[k] == "corporatetraveldc-pgsql-office"
    fr = env_of(SKEL / "corporatetraveldc-freshrss.container")
    assert fr["FRESHRSS_DB_TYPE"] == "pgsql"
    assert "--db-type=pgsql --db-host=corporatetraveldc-pgsql-office --db-base=freshrss --db-user=freshrss" in fr["FRESHRSS_INSTALL"]
    assert "--db-password=$${FRESHRSS_DB_PASSWORD}" in fr["FRESHRSS_INSTALL"], "the password only as a variable"


def test_freshrss_install_options_are_name_equals_value_20261223():
    """2026-12-23: every token is --name=value, or a bare flag that takes no value. (The 12-23 reason, a PHP getopt
    parse failure, was wrong: rfreshrss 12-24 measured that both forms parse. The form is kept as a house style.)"""
    fr = env_of(SKEL / "corporatetraveldc-freshrss.container")
    bare_ok = {"--api-enabled", "--allow-anonymous", "--allow-anonymous-refresh", "--allow-robots", "--disable-update"}
    for key, required in (("FRESHRSS_INSTALL", "--default-user=admin"), ("FRESHRSS_USER", "--user=admin")):
        tokens = fr[key].split()
        assert required in tokens, f"{key} must carry {required}"
        for tok in tokens:
            assert tok.startswith("--"), f"{key}: a separate value token ({tok!r}) is not allowed; write --name=value"
            assert "=" in tok or tok in bare_ok, f"{key}: {tok} needs =value"
            if "password" in tok:
                assert tok.split("=", 1)[1].startswith("$${"), f"{key}: the password only as a $${{NAME}} variable"


def test_freshrss_install_reaches_the_container_as_one_assignment_20261224():
    """2026-12-24: the crash-loop cause. systemd splits an unquoted Environment= value at spaces, so the container got
    FRESHRSS_INSTALL=--api-enabled and nothing else ("default-user cannot be empty", about 18,500 restarts).
    Each multi-word assignment must be quoted so systemd keeps it whole."""
    import shlex
    q = SKEL / "corporatetraveldc-freshrss.container"
    for key, must in (("FRESHRSS_INSTALL", ("--default-user=admin", "--db-type=pgsql", "--db-password=$${")),
                      ("FRESHRSS_USER", ("--user=admin", "--password=$${"))):
        lines = [l for l in keys(q, "Environment") if key + "=" in l]
        assert len(lines) == 1, f"{key}: exactly one Environment= line"
        assigns = shlex.split(lines[0])
        assert len(assigns) == 1 and assigns[0].startswith(key + "="), \
            f"{key}: systemd would read {len(assigns)} assignments from this line; quote the whole assignment"
        value = assigns[0].split("=", 1)[1]
        for m in must:
            assert m in value, f"{key} must carry {m} after systemd's word split"


def test_env_of_reads_an_unquoted_multiword_value_as_systemd_does(tmp_path):
    """The reader used by these tests must model systemd's split, or it would hide the 12-24 bug again."""
    f = tmp_path / "example.container"
    f.write_text("[Container]\nEnvironment=EXAMPLE_ARGS=--one --two=2\nEnvironment=\"EXAMPLE_QUOTED=--one --two=2\"\n")
    env = env_of(f)
    assert env["EXAMPLE_ARGS"] == "--one" and env["EXAMPLE_QUOTED"] == "--one --two=2"


def test_no_office_quadlet_lets_systemd_expand_a_container_variable():
    """2026-12-02: corporatetraveldc-freshrss never started. Quadlet turns Environment= (and Exec=) into the
    podman command line, where systemd expands ${NAME} from its OWN environment, empty for a secret that only
    the container's EnvironmentFile holds. A variable meant for the container must be written $${NAME}."""
    import re
    bad = []
    for q in sorted(SKEL.glob("*.container")):
        for n, line in enumerate(q.read_text().splitlines(), 1):
            if line.startswith(("Environment=", "Exec=", "HealthCmd=")) and re.search(r"(?<!\$)\$\{[A-Z_]+\}", line):
                bad.append(f"{q.name}:{n}")
    assert not bad, bad


def test_umami_and_twenty_database_urls_are_derived_to_the_office_instance(ctl, tmp_path):
    ctl.fill()
    u = ctl.read_env(tmp_path / "umami-secrets.env")
    assert u["DATABASE_URL"] == f"postgresql://umami:{u['UMAMI_DB_PASSWORD']}@corporatetraveldc-pgsql-office:5432/umami"
    tw = ctl.read_env(tmp_path / "twenty-secrets.env")
    assert tw["PG_DATABASE_URL"] == f"postgres://twenty:{tw['TWENTY_DB_PASSWORD']}@corporatetraveldc-pgsql-office:5432/twenty"
    vp = ctl.read_env(tmp_path / "valkey-office-secrets.env")["VALKEY_PASSWORD"]
    assert tw["REDIS_URL"] == f"redis://:{vp}@corporatetraveldc-valkey-office:6379/1", "database 1; Paperless has 0"
    ctl.write_keys(tmp_path / "umami-secrets.env", {"DATABASE_URL": "mysql://umami:" + "x" * 30 + "@elsewhere/umami"})
    assert "umami-secrets.env: DATABASE_URL does not match" in " ".join(ctl.check())
    assert ctl.read_env(tmp_path / "firefly-importer-secrets.env")["FIREFLY_III_ACCESS_TOKEN"] == "CHANGE_ME", \
        "the importer's token is made by hand in Firefly's UI; fill never generates it"


@pytest.mark.parametrize("unit", sorted(UNITS))
def test_no_sqlite_setting_anywhere(unit):
    q = SKEL / f"{unit}.container"
    for line in active(q):
        if line.startswith(("Environment=", "Exec=", "Volume=")):
            assert "sqlite" not in line.lower(), line
    assert "VIKUNJA_DATABASE_PATH" not in env_of(q) and "DB_SOCKET" not in env_of(q)


def test_secrets_examples_cannot_override_engine_or_platform():
    ctl = _load("office_skeleton_ctl", "scripts/office-skeleton-ctl.py")
    for name, expected in ctl.FILES.items():
        p = REPO / "config" / f"{name}.example"
        env = {l.split("=", 1)[0]: l.split("=", 1)[1] for l in active(p)}
        assert set(env) == set(expected), name
        assert all(v == "CHANGE_ME" for v in env.values()), f"{name}: placeholders only"
        for k in env:
            assert k not in ctl.FORBIDDEN_KEYS and not k.startswith(ctl.FORBIDDEN_PREFIXES), (name, k)
            assert "SQLITE" not in k.upper()
    # every engine/connection Environment= key in a quadlet is on the forbidden list
    for unit in ("corporatetraveldc-paperless", "corporatetraveldc-vikunja", "corporatetraveldc-firefly",
                 "corporatetraveldc-freshrss"):
        for k in env_of(SKEL / f"{unit}.container"):
            if re.search(r"DBENGINE|DATABASE_TYPE|DB_CONNECTION|DBHOST|DATABASE_HOST|^DB_HOST$|DB_TYPE|_DB_HOST$|_INSTALL$", k):
                assert k in ctl.FORBIDDEN_KEYS, k


# ------------------------------------------------------------------ not wired anywhere
STACK_SCRIPTS = ("scripts/stack-boot-ctl.sh", "scripts/serialized-rollout.sh", "scripts/stack-refresh.sh",
                 "scripts/restart-stack.sh", "scripts/lockdown.sh", "scripts/watchdog.sh", "scripts/session-restore.sh",
                 "scripts/ingest-feed-ctl.sh", "scripts/backup/ctdi-backup.sh", "scripts/thermal-ingest-guard.py",
                 "scripts/lib/serial-bringup.sh")
NEEDLES = tuple(UNITS) + ("pgsql-office", "valkey-office", "office-skeletons", "[firefly]", "[paperless]", "[vikunja]",
                         "freshrss", "whisper", "umami", "twenty", "firefly-importer")


@pytest.mark.parametrize("rel", STACK_SCRIPTS)
def test_absent_from_boot_stack_rollout_and_backup_scripts(rel):
    p = REPO / rel
    if not p.is_file():
        pytest.skip(f"{rel} not in this tree")
    text = p.read_text()
    assert not any(n in text for n in NEEDLES), rel


def test_no_timer_or_user_unit_names_an_office_unit():
    dirs = [REPO / ".config/systemd/user", REPO / "systemd", REPO / "config/systemd"]
    checked = 0
    for d in dirs:
        if not d.is_dir():
            continue
        for p in d.rglob("*"):
            if p.name in STARTER:
                continue                      # the one starter, held by test_the_starter_starts_only_the_enabled_units
            if p.is_file() and p.suffix in (".timer", ".service", ".path", ".target", ".socket"):
                checked += 1
                text = p.read_text(errors="replace")
                assert not any(n in text for n in NEEDLES), p.relative_to(REPO)
    assert checked > 50, "the unit scan found too few files: broken"


def test_the_starter_starts_only_the_enabled_units():
    ctl = _load("office_skeleton_ctl_s", "scripts/office-skeleton-ctl.py")
    assert ctl.ENABLED_UNITS == ENABLED, "database first, then the two apps"
    svc = (REPO / ".config/systemd/user" / STARTER[0]).read_text()
    (exec_line,) = [l for l in active(REPO / ".config/systemd/user" / STARTER[0]) if l.startswith("ExecStart=")]
    assert exec_line.endswith("scripts/office-skeleton-ctl.py start-enabled")
    assert "OnFailure=corporatetraveldc-unit-failure-notify@%n.service" in svc
    timer = active(REPO / ".config/systemd/user" / STARTER[1])
    m = [l for l in timer if l.startswith("OnBootSec=")]
    assert m and int(re.match(r"OnBootSec=(\d+)min", m[0]).group(1)) >= 15, "after the stack stagger"
    for u in set(UNITS) - set(ENABLED):
        assert u not in svc, f"{u} is a template; the starter never names it"


@pytest.mark.parametrize("unit", ENABLED)
def test_enabled_units_still_have_no_install_section(unit):
    assert "[Install]" not in active(SKEL / f"{unit}.container")


def test_start_enabled_waits_for_load_then_starts_in_order(monkeypatch):
    ctl = _load("office_skeleton_ctl_l", "scripts/office-skeleton-ctl.py")
    calls, loads = [], iter([30.0, 26.0, 10.0])

    class R:
        returncode, stdout, stderr = 0, "", ""

    monkeypatch.setattr(ctl, "_run", lambda argv, **k: (calls.append(argv), R())[1])
    slept = []
    assert ctl.start_enabled(sleep=slept.append, load=lambda: next(loads), clock=lambda: 0.0) == 0
    starts = [a[3] for a in calls if a[:3] == ["systemctl", "--user", "start"]]
    assert starts == [f"{u}.service" for u in ENABLED] and slept[:2] == [60, 60]


def test_start_enabled_gives_up_after_an_hour_of_high_load(monkeypatch):
    ctl = _load("office_skeleton_ctl_h", "scripts/office-skeleton-ctl.py")
    monkeypatch.setattr(ctl, "_run", lambda argv, **k: pytest.fail("nothing may start under high load"))
    t = iter(range(0, 10**6, 600))
    assert ctl.start_enabled(sleep=lambda s: None, load=lambda: 35.0, clock=lambda: float(next(t))) == 1


# ------------------------------------------------------------------ the office instance
def test_office_hba_rows():
    rows = [l.split() for l in active(REPO / "config/pg_hba-office.conf")]
    assert rows[-2:] == [["local", "all", "all", "reject"], ["host", "all", "all", "all", "reject"]]
    for role in ("dispatch", "demo", "demo_owner"):
        assert ["local", "all", role, "reject"] in rows and ["host", "all", role, "all", "reject"] in rows
    allow = [r for r in rows if r[-1] != "reject"]
    assert all(r[-1] == "scram-sha-256" for r in allow)
    for r in allow:
        db, user = r[1], r[2]
        if user == "office_owner":
            assert r[0] == "local" and db in ("office", "postgres"), "the owner never over TCP"
        else:
            assert user in ("firefly", "paperless", "vikunja", "freshrss", "umami", "twenty") and db == user, r
            if r[0] == "host":
                assert r[3] == "samenet", r
    assert not any(r[1] == "all" and r[-1] != "reject" for r in rows)


def test_production_hba_rejects_office_roles_before_catch_alls():
    rows = [l.split() for l in active(REPO / "config/pg_hba.conf")]
    first_catch_all = next(i for i, r in enumerate(rows) if r[1] == "all" and r[2] == "all")
    for role in ("office_owner", "firefly", "paperless", "vikunja"):
        for kind in ("local", "host"):
            idx = [i for i, r in enumerate(rows) if r[0] == kind and r[2] == role and r[-1] == "reject"]
            assert idx and idx[0] < first_catch_all, (kind, role)
    assert any(r[1] == "office,firefly,paperless,vikunja" and r[-1] == "reject" for r in rows[:first_catch_all])


def test_office_config():
    conf = (REPO / "config/postgresql-office.conf").read_text()
    assert "hba_file = '/etc/postgresql/pg_hba.conf'" in conf
    assert "synchronous_commit = on" in conf and "fsync = on" in conf, "records of their own: durability kept"
    m = int(re.search(r"^max_connections = (\d+)", conf, re.M).group(1))
    r = int(re.search(r"^superuser_reserved_connections = (\d+)", conf, re.M).group(1))
    sql = (REPO / "src/common/pg_schema_office/0001_office_roles.sql").read_text()
    limits = [int(x) for x in re.findall(r"CONNECTION LIMIT (\d+)", sql)]
    assert len(limits) == 6 and sum(limits) + r <= m
    q = SKEL / "corporatetraveldc-pgsql-office.container"
    assert "config/postgresql-office.conf:/etc/postgresql/postgresql.conf:ro,Z" in q.read_text()
    assert "config/pg_hba-office.conf:/etc/postgresql/pg_hba.conf:ro,Z" in q.read_text()
    assert "Volume=corporatetraveldc-pgsql-office-sock:/var/run/postgresql" in active(q)


def test_init_sql_one_database_per_role_no_password_idempotent():
    sql = (REPO / "src/common/pg_schema_office/0001_office_roles.sql").read_text()
    body = "\n".join(l for l in sql.splitlines() if not l.lstrip().startswith("--"))
    assert "PASSWORD" not in body.upper(), "no password in the init SQL"
    flat = re.sub(r" +", " ", body)
    for role in ("firefly", "paperless", "vikunja", "freshrss", "umami", "twenty"):
        assert f"WHERE rolname = '{role}'" in body and f"CREATE ROLE {role} LOGIN;" in body
        assert re.search(rf"ALTER ROLE {role}\s+LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS", body)
        assert f"CREATE DATABASE {role} OWNER {role}" in body
        assert re.search(rf"WHERE NOT EXISTS \(SELECT 1 FROM pg_database WHERE datname = '{role}'\) \\gexec", body)
        assert f"REVOKE ALL ON DATABASE {role} FROM PUBLIC;" in flat
        assert f"GRANT CONNECT, TEMPORARY ON DATABASE {role} TO {role};" in flat
    assert not re.search(r"\b(CREATE|DROP)\s+TABLE\b", body, re.I), "the apps own their schemas"
    assert "SUPERUSER" not in body.replace("NOSUPERUSER", "")


# ------------------------------------------------------------------ the control tool
@pytest.fixture()
def ctl(tmp_path, monkeypatch):
    mod = _load("office_skeleton_ctl_t", "scripts/office-skeleton-ctl.py")
    monkeypatch.setattr(mod, "SECRETS_DIR", tmp_path)
    for name in mod.FILES:
        p = tmp_path / name
        p.write_text((REPO / "config" / f"{name}.example").read_text())
        os.chmod(p, 0o600)
    return mod


def _values(ctl, tmp_path) -> list[str]:
    return [v for name in ctl.FILES for v in ctl.read_env(tmp_path / name).values()]


def test_fill_generates_derives_and_is_rerun_safe(ctl, tmp_path, capsys):
    assert ctl.check(), "placeholders are reported before fill"
    assert ctl.main(["fill"]) == 0
    out = capsys.readouterr()
    vals = _values(ctl, tmp_path)
    assert all(v not in out.out + out.err for v in vals), "fill never prints a value"
    assert ctl.check() == []
    env = ctl.read_env(tmp_path / "firefly-secrets.env")
    assert len(env["APP_KEY"]) == 32 and len(env["STATIC_CRON_TOKEN"]) == 32
    vp = ctl.read_env(tmp_path / "valkey-office-secrets.env")["VALKEY_PASSWORD"]
    assert ctl.read_env(tmp_path / "paperless-secrets.env")["PAPERLESS_REDIS"] == \
        f"redis://:{vp}@corporatetraveldc-valkey-office:6379/0"
    assert len(set(vals)) == len(vals), "every generated value distinct"
    before = {n: (tmp_path / n).read_text() for n in ctl.FILES}
    assert ctl.fill() == []
    assert before == {n: (tmp_path / n).read_text() for n in ctl.FILES}, "a second fill changes nothing"
    for n in ctl.FILES:
        assert oct((tmp_path / n).stat().st_mode & 0o777) == "0o600"


def test_check_finds_mode_forbidden_quoted_and_mismatch(ctl, tmp_path):
    ctl.fill()
    p = tmp_path / "paperless-secrets.env"
    p.write_text(p.read_text() + "PAPERLESS_DBENGINE=sqlite\nDISPATCH_PG_HOST=x\n")
    os.chmod(tmp_path / "vikunja-secrets.env", 0o644)
    probs = " ".join(ctl.check())
    assert "forbidden name PAPERLESS_DBENGINE" in probs and "forbidden name DISPATCH_PG_HOST" in probs
    assert "must be mode 0600" in probs
    ctl.write_keys(tmp_path / "valkey-office-secrets.env", {"VALKEY_PASSWORD": "a" * 48})
    assert "does not match VALKEY_PASSWORD" in " ".join(ctl.check())


def test_write_keys_refuses_bad_shapes(ctl, tmp_path):
    with pytest.raises(ctl.OfficeError):
        ctl.write_keys(tmp_path / "firefly-secrets.env", {"DB_PASSWORD": "has space and 'quote' xxxxxxxxxxxxx"})
    with pytest.raises(ctl.OfficeError):
        ctl.write_keys(tmp_path / "firefly-secrets.env", {"DB_PASSWORD": "short"})


def test_scram_verifier_matches_rfc7677(ctl):
    """Was a byte-twin check against scripts/demo-env.py, retired 2026-12-10 with the standing demo
    stack (scripts/retired-20261210/); the RFC 7677 vector that script's own test used now holds it here."""
    import base64
    import hmac
    salt = base64.b64decode("W22ZaJ0SNY7soEsUEjb6gQ==")
    v = ctl.scram_verifier("pencil", salt, 4096)
    assert v.startswith("SCRAM-SHA-256$4096:W22ZaJ0SNY7soEsUEjb6gQ==$")
    stored_b64, server_b64 = v.split("$", 2)[2].split(":")
    auth = (b"n=user,r=rOprNGfwEbeRWgbNEkqO,r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,"
            b"s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096,c=biws,r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0")
    assert base64.b64encode(hmac.new(base64.b64decode(server_b64), auth, "sha256").digest()).decode() == \
        "6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4="
    assert len(base64.b64decode(stored_b64)) == 32


def test_set_passwords_uses_stdin_and_never_argv(ctl, tmp_path, monkeypatch, capsys):
    ctl.fill()
    calls = []
    state = {"applied": set()}

    class R:
        def __init__(self, rc=0, out=""):
            self.returncode, self.stdout, self.stderr = rc, out, ""

    def fake_run(argv, *, stdin=None, env=None):
        calls.append((list(argv), stdin, dict(env or {})))
        if argv[:3] == ["podman", "container", "inspect"]:
            return R(0, "true\n")
        if "-U" in argv and argv[argv.index("-U") + 1] in ctl.ROLES:          # login check
            role = argv[argv.index("-U") + 1]
            return R(0, "1\n") if role in state["applied"] else R(2)
        if stdin and "ALTER ROLE" in stdin:
            state["applied"].add(stdin.split("ALTER ROLE ")[1].split()[0])
        return R(0, "")

    monkeypatch.setattr(ctl, "_run", fake_run)
    assert ctl.main(["set-passwords"]) == 0
    secrets_vals = [v for v in _values(ctl, tmp_path)]
    for argv, stdin, env in calls:
        assert not any(v in a for v in secrets_vals for a in argv), "no secret on argv"
        if stdin:
            assert not any(v in stdin for v in secrets_vals), "only verifiers on stdin, never the plaintext"
    alters = [s for _, s, _ in calls if s and "ALTER ROLE" in s]
    assert len(alters) == len(ctl.ROLES) == 6 and all("SCRAM-SHA-256$" in s and "log_statement = 'none'" in s for s in alters)
    logins = [a for a, _, e in calls if "PGPASSWORD" in a]
    assert logins and all(a[a.index("-e") + 1] == "PGPASSWORD" for a in logins), "passthrough, no value"
    out = capsys.readouterr()
    assert not any(v in out.out + out.err for v in secrets_vals)
    # rerun: every role already logs in -> no ALTER ROLE
    calls.clear()
    assert ctl.main(["set-passwords"]) == 0
    assert not [s for _, s, _ in calls if s and "ALTER ROLE" in s]


def test_init_db_sends_the_tracked_sql_on_stdin(ctl, monkeypatch):
    seen = []

    class R:
        returncode, stdout, stderr = 0, "", ""

    def fake_run(argv, *, stdin=None, env=None):
        seen.append((argv, stdin))
        r = R()
        if argv[:3] == ["podman", "container", "inspect"]:
            r.stdout = "true\n"
        return r

    monkeypatch.setattr(ctl, "_run", fake_run)
    assert ctl.main(["init-db"]) == 0
    argv, stdin = seen[-1]
    assert argv == ctl.OWNER_PSQL and "corporatetraveldc-pgsql-office" in argv
    assert stdin == (REPO / "src/common/pg_schema_office/0001_office_roles.sql").read_text()


def test_init_db_refuses_when_container_is_down(ctl, monkeypatch):
    class R:
        returncode, stdout, stderr = 1, "", ""
    monkeypatch.setattr(ctl, "_run", lambda argv, **k: R())
    assert ctl.main(["init-db"]) == 2


# ------------------------------------------------------------------ profiles, glossary, composition
PROFILES = REPO / "docs/deployment-profiles/profiles"


def test_ea_and_cos_are_separate_profiles_and_the_combined_one_is_gone():
    assert not (PROFILES / "executive-assistant-chief-of-staff.json").exists()
    ea = json.loads((PROFILES / "executive-assistant.json").read_text())
    cos = json.loads((PROFILES / "chief-of-staff.json").read_text())
    assert ea["deployment"]["profile"] == "executive-assistant" and cos["deployment"]["profile"] == "chief-of-staff"
    assert "travel_coordination" in ea["modules"]["enabled"] and "travel_coordination" not in cos["modules"]["enabled"]
    assert "decision_register" in cos["modules"]["enabled"] and "decision_register" not in ea["modules"]["enabled"]


@pytest.mark.parametrize("name", ["cfo", "executive-assistant", "chief-of-staff"])
def test_profile_integrations_are_disabled_and_forbid_sqlite(name):
    d = json.loads((PROFILES / f"{name}.json").read_text())
    opt = d["integrations"]["optional"]
    assert opt and all(o["state"] in ("disabled", "installed_disabled") or o.get("unit") in ENABLED for o in opt)
    assert "sqlite_backend" in d["integrations"]["forbidden"] and "platform_env_files" in d["integrations"]["forbidden"]
    for o in opt:
        if o["kind"] in ("container", "database_instance"):
            assert o["unit"] in UNITS, o
    assert d["security"]["default_deny"] is True and d["security"]["network_exposure"] == "private_overlay"


VERTICALS = ["cmo", "cpa", "gig-worker", "content-creator", "independent-journalist"]


@pytest.mark.parametrize("name", VERTICALS)
def test_vertical_integrations_match_the_operator_decisions(name):
    d = json.loads((PROFILES / f"{name}.json").read_text())
    opt = d["integrations"]["optional"]
    assert opt and "sqlite_backend" in d["integrations"]["forbidden"]
    for o in opt:
        if o["kind"] in ("container", "database_instance"):
            assert o["unit"] in UNITS, o
            assert (o["state"] == "enabled") == (o["unit"] in ENABLED), o
        else:
            assert o["state"] in ("disabled", "installed_disabled"), o
    units = {o.get("unit") for o in opt}
    if name in ("content-creator", "independent-journalist"):
        assert {"corporatetraveldc-freshrss", "corporatetraveldc-whisper"} <= units
    if name == "cmo":
        assert {"corporatetraveldc-twenty", "corporatetraveldc-umami"} <= units


def test_each_profile_gets_a_real_slice():
    rg = _load("render_glossary_t", "scripts/render-glossary.py")
    data = rg.load(REPO)
    want = {"cfo": "finance", "executive-assistant": "scheduling", "chief-of-staff": "governance"}
    profiles = rg.discover_profiles(REPO)
    for name, scope in want.items():
        s = rg.profile_scopes(data, json.loads(profiles[name].read_text()))
        assert scope in s, name
        sl = json.loads(rg.render_profile(data, name, "json", REPO))
        assert any(e["scope"] == scope for sec in ("acronyms", "platform") for e in sl[sec]), name
    cfo = json.loads(rg.render_profile(data, "cfo", "json", REPO))
    terms = {e["term"] for sec in ("acronyms", "platform") for e in cfo[sec]}
    assert {"GAAP", "Firefly III", "SoD", "variance analysis"} <= terms and "FIDS" not in terms
    cos = json.loads(rg.render_profile(data, "chief-of-staff", "json", REPO))
    assert "aviation" not in cos["scopes"] and "finance" not in cos["scopes"]


def test_crossover_composition_compiles_disabled_with_a_valid_pin():
    sys.path.insert(0, str(REPO / "src"))
    from common import composition as C
    path = REPO / "docs/deployment-profiles/compositions/exec-office-crossover.json"
    comp = C.load(path)
    eff = C.compile(comp)
    assert C.diff(comp["_core"], eff) == {}
    assert comp["state"] == "mapped" and not any(o["enabled"] for o in comp["overlays"])
    assert comp["_core"]["deployment"]["profile"] == "executive-assistant"
    for o in comp["overlays"]:
        assert (path.parent / o["profile"]).resolve().is_file()
    assert {s["profile"] for s in comp["crossover"]["steps"]} == {"executive-assistant", "cfo", "chief-of-staff"}
    assert "synthetic" in comp["crossover"]["data"]
