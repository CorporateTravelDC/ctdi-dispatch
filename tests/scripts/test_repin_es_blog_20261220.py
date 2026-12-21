"""The Executive Standard's containers in the repin (operator 2026-12-20; HARD rule of 2026-12-12: every repin rebuilds
every local image and refreshes every external one).

The blog repository (executivestandard-website) adds three containers: es-newsletter (built locally from
Containerfile.es-newsletter), es-artalk (docker.io/artalk/artalk-go:2.10.1, digest-pinned) and es-postgres
(docker.io/library/postgres:16-alpine, digest-pinned).
- scripts/build/repin-pg-canary.sh has an es-postgres row: database artalk, that repository's tuned config pair, and
  the quadlet's digest-pinned image passed to the canary as IMAGE (a tag would test an image the unit never runs). A
  row that disagrees with the quadlet's Image= fails, and live stays untouched.
- scripts/safe-pg-image-update.sh takes IMAGE from the caller (default: the postgres:16-alpine tag, as before).
- scripts/build/refresh-repo-containers.sh builds a local image whose Containerfile declares ARG APT_SNAPSHOT with
  THIS repository's pin (--build-arg), pin-checks digest-pinned images (Postgres included), and fails when a Postgres
  container of another repository has no canary row.
Synthetic stand-ins only (example registry names, made-up pins); the real digests are the ones patch 3 pinned.
"""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCAN = ROOT / "scripts/build/refresh-repo-containers.sh"
CANARY = ROOT / "scripts/build/repin-pg-canary.sh"
SAFE = ROOT / "scripts/safe-pg-image-update.sh"
PG_PIN = "docker.io/library/postgres:16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93"
ARTALK_PIN = "docker.io/artalk/artalk-go:2.10.1@sha256:5616037f7b273b65cb583bedba1d7b5ec7c313828403daccf5849c36f70bf52c"


def _exe(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _run(cmd, env):
    return subprocess.run(cmd, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)


def _rows() -> dict:
    src = CANARY.read_text()
    block = src[src.index("INSTANCES=("):src.index("\n)\n", src.index("INSTANCES=("))]
    rows = [l.strip().strip('"') for l in block.splitlines()[1:] if l.strip().startswith('"')]
    return {r.split("|")[0]: r.split("|") for r in rows}


# ── the canary row ────────────────────────────────────────────────────────────────────────────────────────────────

def test_es_postgres_row_pins_the_quadlet_image_and_uses_the_blog_config():
    rows = _rows()
    es = rows["es"]
    assert es[1:7] == ["es-postgres", "es-postgres.service", "artalk", "es_admin",
                       "/etc/corporatetraveldc/es-postgres.env", "15435"]
    assert es[7] == "$ES_REPO/comments/postgresql-es.conf:$ES_REPO/comments/pg_hba-es.conf"
    assert es[8] == PG_PIN and es[9] == "$ES_REPO/.config/containers/systemd/es-postgres.container"
    ports = [r[6] for r in rows.values()]
    assert len(ports) == len(set(ports))                                      # one scratch port per canary
    assert list(rows)[-1] == "dispatch"                                       # the main database stays last
    assert 'ES_REPO="${ES_REPO:-/opt/corporatetraveldc/private/executivestandard-website}"' in CANARY.read_text()


def test_safe_update_takes_the_image_from_the_caller_with_the_old_default():
    src = SAFE.read_text()
    assert ': "${IMAGE:=docker.io/library/postgres:16-alpine}"' in src
    assert 'IMAGE="docker.io/library/postgres:16-alpine"' not in src


def _es_repo(tmp: Path, image: str = PG_PIN) -> Path:
    es = tmp / "es"
    (es / "comments").mkdir(parents=True)
    (es / "comments/postgresql-es.conf").write_text("port = 5432\n")
    (es / "comments/pg_hba-es.conf").write_text("local all all scram-sha-256\n")
    q = es / ".config/containers/systemd/es-postgres.container"
    q.parent.mkdir(parents=True)
    q.write_text(f"[Container]\nImage={image}\nContainerName=es-postgres\n")
    return es


def _canary_env(tmp: Path, es: Path, outcomes: dict, running=("es-postgres", "corporatetraveldc-pgsql")) -> dict:
    calls = tmp / "calls"
    run = " ".join(running)
    _exe(tmp / "bin/podman", f'for c in {run}; do [[ "${{@: -1}}" == "$c" ]] && {{ echo true; exit 0; }}; done; echo false\n')
    cases = "\n".join(f"  {k}) {v};;" for k, v in outcomes.items())
    _exe(tmp / "safe.sh", f'echo "$1 $LIVE_CONTAINER IMAGE=${{IMAGE-unset}} PGCONF=${{PGCONF-unset}} '
                          f'HBACONF=${{HBACONF-unset}} DB=$PG_DB USER=$PG_USER" >> {calls}\n'
                          f'[[ "$1" == apply ]] && exit 0\ncase "$LIVE_CONTAINER" in\n{cases}\nesac\n')
    env = dict(os.environ)
    env.update(SAFE=str(tmp / "safe.sh"), PATH=f"{tmp / 'bin'}:{env['PATH']}", REPO=str(ROOT), HOME=str(tmp),
               ES_REPO=str(es))
    return env


def test_canary_tests_the_pinned_image_with_the_blog_config_before_the_main_database(tmp_path):
    es = _es_repo(tmp_path)
    env = _canary_env(tmp_path, es, {"es-postgres": 'echo "RESULT: PASS"; exit 0',
                                     "corporatetraveldc-pgsql": 'echo "no update available"; exit 0'})
    r = _run(["bash", str(CANARY)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    tests = [c for c in calls if c.startswith("test ")]
    assert [c.split()[1] for c in tests] == ["es-postgres", "corporatetraveldc-pgsql"]
    es_call = tests[0]
    assert f"IMAGE={PG_PIN}" in es_call and f"PGCONF={es}/comments/postgresql-es.conf" in es_call
    assert f"HBACONF={es}/comments/pg_hba-es.conf" in es_call and "DB=artalk USER=es_admin" in es_call
    assert "IMAGE=unset" in tests[1]                                          # the others keep the tag default
    assert [c.split()[1] for c in calls if c.startswith("apply ")] == ["es-postgres"]
    assert "es: canary PASS, applied" in r.stdout and "dispatch: current" in r.stdout


def test_canary_refuses_when_the_row_and_the_quadlet_pin_differ(tmp_path):
    es = _es_repo(tmp_path, image="docker.io/library/postgres:16-alpine@sha256:" + "0" * 64)
    env = _canary_env(tmp_path, es, {"es-postgres": 'echo "RESULT: PASS"; exit 0',
                                     "corporatetraveldc-pgsql": 'echo "no update available"; exit 0'})
    r = _run(["bash", str(CANARY)], env)
    calls = (tmp_path / "calls").read_text()
    assert "es-postgres" not in calls                                         # never tested, never applied
    assert r.returncode == 1 and "es: PIN MISMATCH" in r.stdout and "dispatch: current" in r.stdout


def test_canary_skips_es_postgres_when_it_is_not_running(tmp_path):
    es = _es_repo(tmp_path)
    env = _canary_env(tmp_path, es, {"corporatetraveldc-pgsql": 'echo "no update available"; exit 0'},
                      running=("corporatetraveldc-pgsql",))
    r = _run(["bash", str(CANARY)], env)
    assert r.returncode == 0 and "es: not running, skipped" in r.stdout


# ── the repository scan ──────────────────────────────────────────────────────────────────────────────────────────

def _scan_repos(tmp: Path, *, apt_arg: bool = True, canary_row: bool = True):
    repos = tmp / "private"
    me = repos / "self"
    (me / ".git").mkdir(parents=True)
    (me / "scripts/build").mkdir(parents=True)
    (me / "scripts/serialized-rollout.sh").write_text("ROWS=(\n)\n")
    (me / "Containerfile.web").write_text("FROM scratch\nARG APT_SNAPSHOT=20991231T000000Z\n")
    _exe(me / "scripts/build/provenance.py", "exit 0\n")
    rows = '  "es|es-postgres|es-postgres.service|artalk|es_admin|/x|15435|-"\n' if canary_row else ""
    (me / "scripts/build/repin-pg-canary.sh").write_text(f"INSTANCES=(\n{rows})\n")
    site = repos / "blog"
    (site / ".git").mkdir(parents=True)
    q = site / ".config/containers/systemd"
    q.mkdir(parents=True)
    (q / "es-newsletter.container").write_text("[Container]\nImage=localhost/es-newsletter:latest\n")
    (q / "es-artalk.container").write_text(f"[Container]\nImage={ARTALK_PIN}\n")
    (q / "es-postgres.container").write_text(f"[Container]\nImage={PG_PIN}\nContainerName=es-postgres\n")
    (site / "Containerfile.es-newsletter").write_text(
        "FROM scratch\n" + ("ARG APT_SNAPSHOT=20261217T220000Z\n" if apt_arg else ""))
    _exe(site / "scripts/verify-manifest.sh", "exit 0\n")
    return repos, me


def _scan_env(tmp: Path, repos: Path, me: Path) -> dict:
    calls = tmp / "calls"
    _exe(tmp / "bin/systemctl", f'echo "systemctl $*" >> {calls}\n[[ "$*" == *is-active* ]] && echo active\nexit 0\n')
    _exe(tmp / "bin/podman", f'echo "podman $*" >> {calls}\ncase "$1" in image) echo "sha256:$(date +%s%N)";; esac\nexit 0\n')
    # skopeo answers with a manifest that lists both pins: "pin is current upstream"
    _exe(tmp / "bin/skopeo", f'echo "skopeo $*" >> {calls}\n'
                             f'echo \'{{"manifests":[{{"digest":"sha256:{PG_PIN.split(":")[-1]}"}},'
                             f'{{"digest":"sha256:{ARTALK_PIN.split(":")[-1]}"}}]}}\'\n')
    env = dict(os.environ)
    env.update(REPO=str(me), REPOS_DIR=str(repos), PATH=f"{tmp / 'bin'}:{env['PATH']}",
               ROLLOUT_BUILD_LOG_DIR=str(tmp / "logs"), HOME=str(tmp))
    return env


def test_scan_builds_es_newsletter_on_the_platform_pin_and_checks_both_pins(tmp_path):
    repos, me = _scan_repos(tmp_path)
    r = _run(["bash", str(SCAN)], _scan_env(tmp_path, repos, me))
    calls = (tmp_path / "calls").read_text()
    assert r.returncode == 0, r.stdout + r.stderr
    build = next(l for l in calls.splitlines() if l.startswith("podman build"))
    assert "-t localhost/es-newsletter:latest --build-arg APT_SNAPSHOT=20991231T000000Z" in build
    assert str(repos / "blog/Containerfile.es-newsletter") in build
    assert "systemctl --user restart es-newsletter.service" in calls
    assert f"skopeo inspect --raw docker://{ARTALK_PIN.split('@')[0]}" in calls
    assert f"skopeo inspect --raw docker://{PG_PIN.split('@')[0]}" in calls
    assert "podman pull" not in calls                                         # pins move only by a signed bump
    assert f"{PG_PIN}: Postgres, refreshed by the canary" in r.stdout
    assert r.stdout.count("pin is current upstream") == 2


def test_scan_without_the_arg_builds_without_a_build_arg(tmp_path):
    repos, me = _scan_repos(tmp_path, apt_arg=False)
    _run(["bash", str(SCAN)], _scan_env(tmp_path, repos, me))
    build = next(l for l in (tmp_path / "calls").read_text().splitlines() if l.startswith("podman build"))
    assert "--build-arg" not in build


def test_scan_refuses_a_stale_snapshot_when_the_platform_pin_is_unreadable(tmp_path):
    repos, me = _scan_repos(tmp_path)
    (me / "Containerfile.web").write_text("FROM scratch\n")
    r = _run(["bash", str(SCAN)], _scan_env(tmp_path, repos, me))
    assert r.returncode == 1 and "no APT_SNAPSHOT pin" in r.stdout
    assert "podman build" not in (tmp_path / "calls").read_text()


def test_scan_fails_for_a_postgres_container_without_a_canary_row(tmp_path):
    repos, me = _scan_repos(tmp_path, canary_row=False)
    r = _run(["bash", str(SCAN), "--list"], _scan_env(tmp_path, repos, me))
    assert r.returncode == 1 and "(es-postgres): no row in scripts/build/repin-pg-canary.sh" in r.stdout


def test_list_shows_the_build_arg():
    body = SCAN.read_text()
    assert 'bargs=(--build-arg "APT_SNAPSHOT=$APT_PIN")' in body and '"${bargs[@]}"' in body


def test_real_canary_rows_cover_every_postgres_quadlet_of_this_repository():
    names = {r[1] for r in _rows().values()}
    for q in (ROOT / ".config/containers/systemd").rglob("*.container"):
        if "retired" in str(q):
            continue
        text = q.read_text()
        if "/postgres:" in text.split("Image=", 1)[-1].split("\n", 1)[0]:
            ctr = next((l.split("=", 1)[1] for l in text.splitlines() if l.startswith("ContainerName=")),
                       "systemd-" + q.stem)
            assert ctr in names, q.name
