#!/usr/bin/env bash
# scripts/gnupg/build-gnupg25.sh -- build GnuPG 2.5 into /usr/local (operator 2026-12-06, 12-07; docs/GNUPG25.md).
#
# Why: Fedora (44, 45 and Rawhide) ships GnuPG 2.4.9, end of life upstream since 2026-06-30. GnuPG 2.5 is the supported
# series and adds Kyber (ML-KEM) encryption. Nothing in Fedora replaces 2.4, so 2.5 is built from the upstream
# release tarballs. 2026-12-07 (operator: "default locations, not /opt"): the prefix is /usr/local, the standard place
# for locally built software and ahead of /usr/bin on every PATH (yours, root's, sudo's secure_path), so plain `gpg`
# is 2.5. Fedora's 2.4.9 stays in /usr/bin, package-owned: replacing it would be undone by the next dnf update.
# The libraries install under /usr/local/lib, which is not on the system loader path; gnupg finds them by rpath.
#
#   build-gnupg25.sh SRC_DIR     run as corporatetraveldc with sudo already warm (dnf build deps + `make install`)
#
# SRC_DIR holds the four tarballs, their .sig files and signature_key.asc. Every tarball must match the sha256 pinned
# below AND carry a good signature from a release key whose fingerprint is pinned below (from gnupg.org's
# signature_key page); otherwise nothing is built. Each package runs its own `make check` before it is installed.
# The selftest at the end uses a throwaway GNUPGHOME only: it never touches ~/.gnupg or the running agent.
set -euo pipefail
SRC="${1:?usage: build-gnupg25.sh SRC_DIR}"
PREFIX="${GNUPG25_PREFIX:-/usr/local}"
OLD_PREFIX=/opt/gnupg-2.5            # the 2026-12-06 side-by-side install, removed after a passing selftest
SYS_GPG=/usr/bin/gpg SYS_GPGV=/usr/bin/gpgv   # Fedora's own tools: on PATH, gpg/gpgv are 2.5 once installed
WORK="${XDG_CACHE_HOME:-$HOME/.cache}/ctdc-gnupg25-build"
JOBS="${GNUPG25_JOBS:-2}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# build order matters: each later package links against the earlier ones in $PREFIX
PKGS=(libgpg-error-1.61 libassuan-3.0.2 libksba-1.9.1 gnupg-2.5.24)
declare -A SHA=(
  [libgpg-error-1.61]=7a85413f2bc354f4f8aa832b718af122e48965e9e0eb9012ee659c13c6385c93
  [libassuan-3.0.2]=d2931cdad266e633510f9970e1a2f346055e351bb19f9b78912475b8074c36f6
  [libksba-1.9.1]=9afdd398b4a076735e1e7fd29c7f6e7670b6c382aee2d3a55aa937b283f43e5b
  [gnupg-2.5.24]=bf149d01a2b9fcc0e4589b8ae8697d3d5c557ea48ed95a3fa55dd3b1187e6039
)
# gnupg.org/signature_key.html, read 2026-12-06
RELEASE_KEYS="6DAA6E64A76D2840571B4902528897B826403ADA AC8E115BF73E2D8D47FA9908E98E9B2D19C6C8BD
3B761AE4E63BF3519CE7D63BECB664CBE1332EEF D02AE49173BDAD56E4F88223707E56D3DEF4115C
02F38DFF731FF97CB039A1DA549E695E905BA208 1493269DE61F124AA69A316E3ADF34EBDBB200A4"
die() { echo "build-gnupg25: $*" >&2; exit 1; }
step() { echo "== build-gnupg25: $*"; }
sudo -n true </dev/null 2>/dev/null || die "sudo is not warm (start through /srv/ctdc-ea/warm); nothing done"

step "1. verify sources (pinned sha256 + release-key signatures)"
KR="$(mktemp -d)"; trap 'rm -rf "$KR"' EXIT
"$SYS_GPG" --homedir "$KR" --batch --no-autostart --show-keys --with-colons "$SRC/signature_key.asc" </dev/null 2>/dev/null \
  | awk -F: '$1=="pub"{getline; print $10}' | sort -u > "$KR/in-file"
printf '%s\n' $RELEASE_KEYS | sort -u > "$KR/pinned"
[[ -z "$(comm -23 "$KR/in-file" "$KR/pinned")" ]] || die "signature_key.asc holds a primary key that is not pinned"
"$SYS_GPG" --homedir "$KR" --batch --no-autostart --dearmor < "$SRC/signature_key.asc" > "$KR/release.gpg" 2>/dev/null
for p in "${PKGS[@]}"; do
  f="$SRC/$p.tar.bz2"
  [[ "$(sha256sum "$f" | cut -d' ' -f1)" == "${SHA[$p]}" ]] || die "$p: sha256 does not match the pin"
  "$SYS_GPGV" --keyring "$KR/release.gpg" "$f.sig" "$f" </dev/null >/dev/null 2>&1 || die "$p: signature does not verify"
  echo "   $p: sha256 pinned, signature good"
done

step "2. build dependencies (dnf, as root)"
sudo dnf install -y --setopt=install_weak_deps=False gcc make bzip2 libgcrypt-devel npth-devel zlib-devel \
  bzip2-devel readline-devel sqlite-devel gnutls-devel pinentry </dev/null >/dev/null
echo "   installed"

# 2026-12-06 fix (first run: "nPth not found"): the system .pc files live in /usr/lib64/pkgconfig on 64-bit Fedora;
# `--with-npth-prefix=/usr` made gpgrt-config look in /usr/lib/pkgconfig and miss npth.pc. Search our prefix first,
# then the system's own pkg-config path (asked from pkg-config, so lib64 is not hard-coded).
SYS_PC="$(pkg-config --variable pc_path pkg-config 2>/dev/null || echo /usr/lib64/pkgconfig:/usr/share/pkgconfig)"
export PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig:$SYS_PC"
export CPPFLAGS="-I$PREFIX/include"
export LDFLAGS="-L$PREFIX/lib -Wl,-rpath,$PREFIX/lib"
rm -rf "$WORK"; mkdir -p "$WORK"
for p in "${PKGS[@]}"; do
  step "3. $p: configure, make, make check, install"
  "$REPO/scripts/relay-wait-load.sh"
  tar -C "$WORK" -xjf "$SRC/$p.tar.bz2"
  cd "$WORK/$p"
  common=(--prefix="$PREFIX" --disable-nls --disable-doc)
  case "$p" in
    libgpg-error-*) ./configure "${common[@]}" </dev/null > configure.log 2>&1 ;;
    libassuan-*|libksba-*) ./configure "${common[@]}" --with-libgpg-error-prefix="$PREFIX" </dev/null > configure.log 2>&1 ;;
    gnupg-*) ./configure "${common[@]}" --sysconfdir="$PREFIX/etc" --localstatedir=/var \
               --with-libgpg-error-prefix="$PREFIX" --with-libassuan-prefix="$PREFIX" --with-ksba-prefix="$PREFIX" \
               --with-libgcrypt-prefix=/usr --with-pinentry-pgm=/usr/bin/pinentry \
               --disable-ldap </dev/null > configure.log 2>&1 ;;
  esac || { tail -25 configure.log; die "$p: configure failed"; }
  nice -n 19 make -j"$JOBS" </dev/null > make.log 2>&1 || { tail -25 make.log; die "$p: build failed"; }
  "$REPO/scripts/relay-wait-load.sh"
  nice -n 19 make check </dev/null > check.log 2>&1 || { tail -30 check.log; die "$p: make check failed; NOT installed"; }
  sudo make install </dev/null > install.log 2>&1 || { tail -15 install.log; die "$p: install failed"; }
  echo "   $p installed in $PREFIX"
done

step "4. selftest in a throwaway GNUPGHOME (never ~/.gnupg)"
G25="$PREFIX/bin/gpg"
"$G25" --version </dev/null | sed -n '1,2p;/^Pubkey/p'
"$G25" --version </dev/null | grep -q -i kyber || die "the 2.5 build lists no Kyber algorithm"
T="$(mktemp -d)"; chmod 700 "$T"
cleanup() { "$PREFIX/bin/gpgconf" --homedir "$T" --kill all </dev/null >/dev/null 2>&1 || true; rm -rf "$T" "$KR"; }
trap cleanup EXIT
G=("$G25" --homedir "$T" --batch --pinentry-mode loopback --passphrase "")
"${G[@]}" --quick-gen-key "ctdc gnupg25 selftest <selftest@example.invalid>" ed25519 sign never </dev/null >/dev/null 2>&1
FPR="$("${G[@]}" --list-keys --with-colons </dev/null | awk -F: '$1=="fpr"{print $10; exit}')"
printf 'gnupg 2.5 selftest\n' > "$T/msg.txt"
"${G[@]}" --detach-sign -o "$T/msg.sig" "$T/msg.txt" </dev/null
"${G[@]}" --export "$FPR" > "$T/pub.gpg" </dev/null
"$SYS_GPGV" --keyring "$T/pub.gpg" "$T/msg.sig" "$T/msg.txt" </dev/null >/dev/null 2>&1 \
  || die "a 2.5 signature does not verify with the system gpgv (2.4)"
echo "   2.5 signature verifies with Fedora's gpgv 2.4 ($SYS_GPGV): OK"
"${G[@]}" --quick-add-key "$FPR" ky768_cv25519 encr never </dev/null >/dev/null 2>&1 \
  || die "could not add a Kyber (ML-KEM-768 + X25519) encryption subkey"
"${G[@]}" --trust-model always -r "$FPR" -e -o "$T/msg.gpg" "$T/msg.txt" </dev/null
"${G[@]}" -d "$T/msg.gpg" </dev/null 2>/dev/null | cmp -s - "$T/msg.txt" || die "Kyber encrypt/decrypt round trip failed"
echo "   Kyber (ky768_cv25519) encrypt/decrypt round trip: OK"
if [[ "$PREFIX" != "$OLD_PREFIX" && -d "$OLD_PREFIX" ]]; then
  step "5. remove the old side-by-side install ($OLD_PREFIX); the selftest above passed"
  sudo rm -rf --one-file-system -- "$OLD_PREFIX" </dev/null
  echo "   removed"
fi
command -v gpg | grep -qx "$PREFIX/bin/gpg" || echo "   !! gpg on this PATH is $(command -v gpg), not $PREFIX/bin/gpg: check PATH order"
echo "build-gnupg25: done. $("$G25" --version </dev/null | head -1) in $PREFIX; Fedora's $("$SYS_GPG" --version </dev/null | head -1) unchanged in /usr/bin."
