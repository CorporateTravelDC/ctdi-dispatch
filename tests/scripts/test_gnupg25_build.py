"""GnuPG 2.5 side-by-side build (operator 2026-12-06, docs/GNUPG25.md): pinned sources and release keys, every package
tested before install, selftest only in a throwaway home directory, nothing switched to 2.5 here."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
S = (ROOT / "scripts/gnupg/build-gnupg25.sh").read_text()


def test_every_package_has_a_pinned_sha256_and_build_order():
    pkgs = re.search(r"^PKGS=\((.+)\)$", S, re.M).group(1).split()
    assert pkgs == ["libgpg-error-1.61", "libassuan-3.0.2", "libksba-1.9.1", "gnupg-2.5.24"]
    for p in pkgs:
        assert re.search(rf"\[{re.escape(p)}\]=[0-9a-f]{{64}}$", S, re.M), p


def test_release_keys_are_pinned_full_fingerprints():
    keys = re.search(r'RELEASE_KEYS="([^"]+)"', S).group(1).split()
    assert len(keys) == 6 and all(re.fullmatch(r"[0-9A-F]{40}", k) for k in keys)
    assert "6DAA6E64A76D2840571B4902528897B826403ADA" in keys          # Werner Koch dist signing 2020
    assert "not pinned" in S and '"$SYS_GPGV" --keyring' in S


def test_verification_comes_before_any_build_and_check_before_install():
    assert S.index("1. verify sources") < S.index("2. build dependencies") < S.index("./configure")
    body = S[S.index('step "3.'):]
    assert body.index("make check") < body.index("sudo make install")
    assert "NOT installed" in S


def test_selftest_never_touches_the_real_keyring_or_agent():
    selftest = S.split("4. selftest")[1]
    assert "mktemp -d" in selftest and '--homedir "$T"' in selftest and "--kill all" in selftest
    assert '"$HOME/.gnupg"' not in S
    home_var = "GNUPG" + "HOME="                                          # never redirected for the real keyring
    assert home_var not in S
    assert "gpg." + "program" not in S                                     # the switch is a separate step


def test_prefix_and_relay_discipline():
    assert 'PREFIX="${GNUPG25_PREFIX:-/usr/local}"' in S and "-Wl,-rpath,$PREFIX/lib" in S
    assert "--with-pinentry-pgm=/usr/bin/pinentry" in S
    for ln in S.replace("\\\n", " ").splitlines():                       # join continued lines first
        if re.search(r"\bsudo\b", ln) and not ln.lstrip().startswith("#") and "sudo -n true" not in ln:
            assert "</dev/null" in ln, ln
    assert "relay-wait-load.sh" in S and "nice -n 19 make" in S


def test_npth_is_found_through_the_system_pkg_config_path():
    # 2026-12-06: --with-npth-prefix=/usr sent gpgrt-config to /usr/lib/pkgconfig; Fedora's npth.pc is in lib64
    code = "\n".join(ln for ln in S.splitlines() if not ln.lstrip().startswith("#"))
    assert "--with-npth-prefix" not in code
    assert "pkg-config --variable pc_path pkg-config" in S
    assert 'export PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig:$SYS_PC"' in S


def test_default_location_and_fedora_tools_pinned():
    # 2026-12-07 (operator: "default locations, not /opt"): /usr/local, never /usr (package-owned; dnf would undo it)
    code = "\n".join(ln for ln in S.splitlines() if not ln.lstrip().startswith("#"))
    assert "--prefix=/usr " not in code and 'PREFIX=/usr"' not in code
    # source checks and the 2.4-compatibility check use Fedora's own tools, which PATH no longer finds first
    assert "SYS_GPG=/usr/bin/gpg SYS_GPGV=/usr/bin/gpgv" in S
    assert not re.search(r'(^|[\s(])gpgv? --', code, re.M)
    assert '"$SYS_GPGV" --keyring "$T/pub.gpg"' in S


def test_old_prefix_removed_only_after_a_passing_selftest():
    tail = S.split("4. selftest")[1]
    rm = tail.index('sudo rm -rf --one-file-system -- "$OLD_PREFIX"')
    assert tail.index("Kyber encrypt/decrypt round trip failed") < rm      # set -e: any failed check exits first
    assert 'if [[ "$PREFIX" != "$OLD_PREFIX" && -d "$OLD_PREFIX" ]]' in tail
    assert "OLD_PREFIX=/opt/gnupg-2.5" in S
