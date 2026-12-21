"""
tests/scripts/test_trixie_rebase_whisper_rssbridge_20261221.py

(operator 2026-12-21) Two third-party images ran old distribution bases, their 2026-12-21 upstream builds included:
whisper.cpp (ghcr.io/ggml-org/whisper.cpp:main-arm64, Ubuntu 22.04) and RSS-Bridge (docker.io/rssbridge/rss-bridge,
Debian 12). Both are now built locally on Debian 13 (trixie), like every image we build. What these tests hold:

  * Containerfile.whisper and Containerfile.rss-bridge: every FROM is digest-pinned, the runtime base is the same
    debian:trixie-slim digest as the other trixie images, the CA stage is the platform's pinned python base;
  * ARG APT_SNAPSHOT is the platform pin (Containerfile.web), every apt run sets APT::Snapshot first and refuses a pin
    that is not a snapshot timestamp;
  * the upstream source is the GitHub archive of a pinned 40-hex commit, sha256-checked (ADD --checksum), and the build
    checks the archive's top folder names that commit; the image's revision label is that commit;
  * both units name the local image, and keep the command line, port, mounts, user and load limits they had;
  * every list that enumerates images or Containerfiles includes them: the rollout row (rss-bridge, local), the dormant
    image refresh (whisper, an office unit that stays out of every stack script), build-policy, the apt snapshot
    guard, pin-base-images, provenance's build path, docs/REPRODUCIBLE_BUILDS.md;
  * build-policy's downloads check treats curl/wget as a fetch only in command position (php-curl, libcurl and a
    .../curl-impersonate/... URL are not commands), and still fails a real curl fetch.
Offline; reads the repository only, never podman or the network.
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
QDIR = REPO / ".config/containers/systemd"
WHISPER_Q = QDIR / "office-skeletons/corporatetraveldc-whisper.container"
RSS_Q = QDIR / "rss-bridge.container"
TRIXIE = "docker.io/library/debian:trixie-slim@sha256:"
PYBASE = "docker.io/library/python:3.13-slim@sha256:"

IMAGES = {
    "Containerfile.whisper": {
        "image": "localhost/corporatetraveldc-whisper:latest",
        "commit": "96ec4d9823e9d0211944172da35f9f29134af990",      # whisper.cpp v1.9.6 (peeled tag, releases API)
        "url": "https://github.com/ggml-org/whisper.cpp/archive/{c}.tar.gz",
        "top": "whisper.cpp-{c}/",
        "version": "1.9.6",
    },
    "Containerfile.rss-bridge": {
        "image": "localhost/corporatetraveldc-rss-bridge:latest",
        "commit": "996f95b0e3538fa02123b27d1caeda4cceab7596",      # RSS-Bridge release 2026-12-19 (lightweight tag)
        "url": "https://github.com/RSS-Bridge/rss-bridge/archive/{c}.tar.gz",
        "top": "rss-bridge-{c}/",
        "version": "2026-12-19",
    },
}


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str((REPO / rel).parent))
    spec.loader.exec_module(mod)
    return mod


def logical(text: str) -> list[str]:
    """Containerfile instructions with backslash continuations joined; comment lines dropped."""
    out, cur = [], ""
    for ln in text.splitlines():
        if not cur and ln.lstrip().startswith("#"):
            continue
        if ln.endswith("\\"):
            cur += ln[:-1] + " "
            continue
        cur += ln
        if cur.strip():
            out.append(cur.strip())
        cur = ""
    return out


def active(p: Path) -> list[str]:
    return [l.strip() for l in p.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]


def keys(p: Path, key: str) -> list[str]:
    return [l.split("=", 1)[1] for l in active(p) if l.startswith(key + "=")]


def platform_pin() -> str:
    m = re.search(r"^ARG APT_SNAPSHOT=(\d{8}T\d{6}Z)$", (REPO / "Containerfile.web").read_text(), re.M)
    assert m
    return m.group(1)


# ------------------------------------------------------------------ the two Containerfiles
@pytest.mark.parametrize("cf", sorted(IMAGES))
def test_bases_are_trixie_and_digest_pinned(cf):
    lines = logical((REPO / cf).read_text())
    froms = [l.split()[1] for l in lines if l.startswith("FROM ")]
    assert froms and all(re.search(r"@sha256:[0-9a-f]{64}$", f) for f in froms), froms
    assert froms[0].startswith(PYBASE), "the CA bundle stage is the platform's pinned python base"
    assert all(f.startswith(TRIXIE) for f in froms[1:]), froms
    assert not any(re.search(r"ubuntu|bookworm|jammy|debian:12", f) for f in froms)
    # one digest per name:tag across the repository (build-policy base-images): the same pins as the other trixie images
    ref = (REPO / "Containerfile.emcomm-direwolf").read_text()
    for f in froms:
        assert f in ref, f"{cf}: {f} differs from the pin in Containerfile.emcomm-direwolf"


@pytest.mark.parametrize("cf", sorted(IMAGES))
def test_apt_runs_only_from_the_platform_snapshot_and_refuses_an_unreadable_pin(cf):
    text = (REPO / cf).read_text()
    pins = re.findall(r"^ARG APT_SNAPSHOT=(\S+)$", text, re.M)
    assert pins and set(pins) == {platform_pin()}, pins
    runs = [l for l in logical(text) if re.search(r"\bapt-get\s+(update|install)", l)]
    assert runs
    for r in runs:
        assert r.index("grep -Eqx '[0-9]{8}T[0-9]{6}Z'") < r.index("APT::Snapshot") < r.index("apt-get update"), r
        assert "exit 1" in r[: r.index("APT::Snapshot")], "a pin that is not a snapshot timestamp refuses the build"
        assert 'Acquire::https::CaInfo' in r


@pytest.mark.parametrize("cf", sorted(IMAGES))
def test_upstream_source_is_a_pinned_commit_with_its_hash_checked(cf):
    want = IMAGES[cf]
    c = want["commit"]
    text = (REPO / cf).read_text()
    adds = [l for l in logical(text) if l.startswith("ADD ") and "http" in l]
    assert adds and all(re.search(r"--checksum=sha256:[0-9a-f]{64} https://", l) for l in adds), adds
    src = [l for l in adds if want["url"].format(c=c) in l]
    assert len(src) == 1, "the source is the archive OF THE COMMIT (the URL names the commit, never a tag or branch)"
    assert f'= "{want["top"].format(c=c)}"' in text, "the build checks the archive's top folder names the commit"
    assert f'org.opencontainers.image.revision="{c}"' in text
    assert f'org.opencontainers.image.version="{want["version"]}"' in text
    assert not re.search(r"/archive/refs/(heads|tags)/|/(main|master)\.tar\.gz", text)
    assert "git clone" not in text and not re.search(r"(?:^|[\s;&|(])(curl|wget)\s", text, re.M)


def test_whisper_builds_the_cpu_server_with_cmake():
    text = (REPO / "Containerfile.whisper").read_text()
    for flag in ("-DGGML_NATIVE=OFF", "-DGGML_CUDA=OFF", "-DBUILD_SHARED_LIBS=OFF", "-DWHISPER_BUILD_SERVER=ON"):
        assert flag in text, flag
    assert "--target whisper-server" in text
    assert "/app/build/bin/whisper-server" in text
    assert 'ENTRYPOINT ["/app/build/bin/whisper-server"]' in text
    assert not re.search(r"^USER ", text, re.M), "same user as before: the container's root"
    assert "libgomp1" in text


def test_rss_bridge_reproduces_the_upstream_runtime_on_php84():
    text = (REPO / "Containerfile.rss-bridge").read_text()
    for pkg in ("nginx", "php-fpm", "php-curl", "php-intl", "php-mbstring", "php-memcached", "php-sqlite3", "php-xml",
                "php-zip", "nss-plugin-pem", "ca-certificates"):
        assert re.search(rf"\s{re.escape(pkg)}(\s|$)", text), pkg
    assert "/etc/php/8.4/fpm/pool.d/rss-bridge.conf" in text and "/etc/php/8.4/fpm/conf.d/90-rss-bridge.ini" in text
    assert "/etc/nginx/sites-available/default" in text
    assert "php8.4-fpm" in text and "php-fpm8.4" in text and "refusing to build: a PHP 8.2 reference is left" in text
    assert "ENV LD_PRELOAD=/usr/local/lib/curl-impersonate/libcurl-impersonate.so" in text
    assert "ENV CURL_IMPERSONATE=chrome142" in text
    assert "sha512sum -c" in text and "patchelf --set-soname libcurl.so.4" in text
    assert "--chown=www-data:www-data /out/app /app" in text
    assert 'ENTRYPOINT ["/app/docker-entrypoint.sh"]' in text and "EXPOSE 80" in text
    assert "dpkg --compare-versions" in text and "ge 8.4.29-1~deb13u1" in text


# ------------------------------------------------------------------ the units
def test_whisper_unit_points_at_the_local_image_and_keeps_everything_else():
    assert keys(WHISPER_Q, "Image") == ["localhost/corporatetraveldc-whisper:latest"]
    assert keys(WHISPER_Q, "Entrypoint") == ["/app/build/bin/whisper-server"]
    assert keys(WHISPER_Q, "Exec") == ["--model /models/ggml-base.en.bin --host 0.0.0.0 --port 8080 --threads 2"]
    assert keys(WHISPER_Q, "PublishPort") == ["100.x.x.x:8107:8080"]
    assert keys(WHISPER_Q, "Volume") == ["corporatetraveldc-whisper-models:/models:ro"]
    assert keys(WHISPER_Q, "CPUQuota") == ["200%"] and keys(WHISPER_Q, "Nice") == ["10"]
    assert keys(WHISPER_Q, "Memory") == ["768m"] and keys(WHISPER_Q, "Slice") == ["production.slice"]
    assert not keys(WHISPER_Q, "User") and not keys(WHISPER_Q, "AutoUpdate")
    head = WHISPER_Q.read_text().split("[Unit]")[0]
    assert "2026-12-21" in head and "trixie" in head and "Containerfile.whisper" in head


def test_rss_bridge_unit_points_at_the_local_image_and_keeps_everything_else():
    assert keys(RSS_Q, "Image") == ["localhost/corporatetraveldc-rss-bridge:latest"]
    assert keys(RSS_Q, "ContainerName") == ["rss-bridge"]
    assert keys(RSS_Q, "PublishPort") == ["100.x.x.x:3001:80"]
    assert keys(RSS_Q, "Volume") == ["/home/corporatetraveldc/.local/share/rss-bridge/whitelist.txt:/app/whitelist.txt:z"]
    assert keys(RSS_Q, "AutoUpdate") == ["local"], "a localhost/ image is never checked against a registry"
    assert keys(RSS_Q, "Memory") == ["256m"] and keys(RSS_Q, "CPUQuota") == ["100%"]
    assert keys(RSS_Q, "Restart") == ["always"] and keys(RSS_Q, "Slice") == ["production.slice"]
    head = RSS_Q.read_text().split("[Unit]")[0]
    assert "2026-12-21" in head and "trixie" in head and "Containerfile.rss-bridge" in head
    assert not any("WantedBy=" in l for l in active(RSS_Q))


# ------------------------------------------------------------------ every enumerating list
def _rows() -> list[list[str]]:
    text = (REPO / "scripts/serialized-rollout.sh").read_text()
    return [r.split("|") for r in re.findall(r'^  "([^"]+)"', text, re.M)]


def test_rollout_builds_rss_bridge_as_a_local_row_and_never_pulls_the_old_image():
    rows = [r for r in _rows() if r[0] == "rss-bridge"]
    assert rows == [["rss-bridge", "local", "localhost/corporatetraveldc-rss-bridge:latest", "$REPO",
                     "Containerfile.rss-bridge", "30"]]
    text = (REPO / "scripts/serialized-rollout.sh").read_text()
    assert "rssbridge/rss-bridge" not in "\n".join(l for l in text.splitlines() if l.lstrip().startswith('"'))


def test_whisper_stays_out_of_every_stack_script_and_is_rebuilt_by_the_dormant_refresh():
    # office units are started by office-skeleton-ctl.py start-enabled, never by a stack script
    for rel in ("scripts/serialized-rollout.sh", "scripts/stack-refresh.sh", "scripts/stack-boot-ctl.sh"):
        assert "whisper" not in (REPO / rel).read_text(), rel
    ctl = (REPO / "scripts/office-skeleton-ctl.py").read_text()
    assert '"corporatetraveldc-whisper")' in ctl and "ENABLED_UNITS" in ctl
    r = subprocess.run(["bash", str(REPO / "scripts/build/refresh-dormant-images.sh"), "--list"],
                       capture_output=True, text=True, timeout=120, env=dict(os.environ, REPO=str(REPO)))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "build localhost/corporatetraveldc-whisper:latest  <- Containerfile.whisper" in r.stdout.splitlines()
    assert "rss-bridge" not in r.stdout, "the rollout row covers rss-bridge; the dormant refresh must not build it twice"
    assert "ggml-org/whisper.cpp" not in r.stdout and "rssbridge/rss-bridge" not in r.stdout


def test_stack_refresh_reads_rss_bridge_as_a_local_image():
    sr = (REPO / "scripts/stack-refresh.sh").read_text()
    assert "rollout_rows() { grep -E '^  \"[^\"]+\\|(local|ext)\\|' scripts/serialized-rollout.sh" in sr
    assert "rss-bridge" in [r[0] for r in _rows() if r[1] == "local"]


@pytest.mark.parametrize("cf", sorted(IMAGES))
def test_build_policy_scans_both_and_they_pass(cf):
    bp = _load("build_policy_t", "scripts/build/build-policy.py")
    res = bp.run_all(REPO)
    for check in ("base-images", "os-packages", "downloads"):
        rows = res[check]
        assert not [d for s, d in rows if s == bp.F], (check, [d for s, d in rows if s == bp.F])
    assert any(cf in d and s == bp.V for s, d in res["os-packages"]), res["os-packages"]
    assert any(d.startswith(f"{cf}:") and s == bp.V for s, d in res["downloads"]), res["downloads"]


def test_build_policy_downloads_check_flags_commands_not_names(tmp_path):
    bp = _load("build_policy_t2", "scripts/build/build-policy.py")
    policy = {"downloads": {"scan": ["Containerfile*"]}}
    cases = {
        "RUN apt-get install -y php-curl libcurl4\n": False,
        "ENV LD_PRELOAD=/usr/local/lib/curl-impersonate/x.so\n": False,
        "ADD --checksum=sha256:" + "d" * 64 + " https://example.com/curl-impersonate/x.tar.gz /tmp/x\n": False,
        "RUN curl -fsSLo /x.tgz https://example.com/x.tgz\n": True,
        "RUN set -e; curl -fsSL https://example.com/x | tar -xz\n": True,
        "RUN true && wget https://example.com/x\n": True,
    }
    for body, flagged in cases.items():
        (tmp_path / "Containerfile.t").write_text("FROM x\n" + body)
        fails = [d for s, d in bp.check_downloads(tmp_path, policy) if s == bp.F]
        assert bool(fails) == flagged, (body, fails)


def test_snapshot_guard_and_pin_tool_see_both():
    guard = _load("apt_guard_t", "scripts/build/apt-snapshot-guard.py")
    names = {p.name for p in guard.containerfiles(REPO)}
    assert set(IMAGES) <= names
    pins = guard.current_pins(REPO)
    assert {pins.get(cf) for cf in IMAGES} == {platform_pin()}, pins
    pin_tool = (REPO / "scripts/build/pin-base-images.py").read_text()
    assert 'if "Containerfile" in pat:' in pin_tool             # discovered through build/policy.toml's scan
    assert '"Containerfile*"' in (REPO / "build/policy.toml").read_text()


def test_provenance_records_every_build_path_that_builds_them():
    # the rollout records provenance after each local build; the dormant refresh does the same
    ro = (REPO / "scripts/serialized-rollout.sh").read_text()
    assert 'scripts/build/provenance.py" record --image "$image"' in ro
    dr = (REPO / "scripts/build/refresh-dormant-images.sh").read_text()
    assert 'scripts/build/provenance.py" record --image "$img"' in dr


def test_reproducible_builds_doc_names_both():
    doc = (REPO / "docs/REPRODUCIBLE_BUILDS.md").read_text()
    for s in ("Containerfile.whisper", "Containerfile.rss-bridge", IMAGES["Containerfile.whisper"]["commit"],
              IMAGES["Containerfile.rss-bridge"]["commit"], "tests/scripts/test_trixie_rebase_whisper_rssbridge_20261221.py"):
        assert s in doc, s
