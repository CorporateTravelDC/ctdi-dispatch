"""Post-quantum key exchange pins (operator 2026-12-06, docs/PQ_CRYPTO.md): nginx offers hybrid ML-KEM first and keeps
classical fallback; both sshd configs allow hybrid key exchange only; the sshd drop-in sorts before Fedora's
crypto-policy include and its installer validates, checks the effective values and backs out on any failure."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HYBRID_KEX = ["mlkem768x25519-sha256", "sntrup761x25519-sha512", "sntrup761x25519-sha512@openssh.com"]
CIPHERS = ["chacha20-poly1305@openssh.com", "aes256-gcm@openssh.com", "aes256-ctr"]
MACS = ["hmac-sha2-512-etm@openssh.com", "hmac-sha2-256-etm@openssh.com"]
SSHD_FILES = ["config/device-release-sshd/sshd_config", "config/sshd-pq/40-ctdc-pq.conf"]
NGINX_FILES = ["nginx/conf.d/tailscale-dispatch-runner.conf", "config/nginx-tailnet-runner-https.conf"]


def _option(text: str, name: str) -> list[list[str]]:
    return [ln.split(None, 1)[1].split(",") for ln in text.splitlines()
            if ln.strip() and not ln.lstrip().startswith("#") and ln.split()[0].lower() == name.lower()]


def test_nginx_offers_hybrid_first_and_keeps_classical_fallback():
    for f in NGINX_FILES:
        text = (ROOT / f).read_text()
        curves = re.findall(r"^\s*ssl_ecdh_curve\s+([^;]+);", text, re.M)
        assert len(curves) == 1, f
        groups = curves[0].split(":")
        assert groups[0] == "X25519MLKEM768", f
        assert "X25519" in groups[1:] and "secp256r1" in groups, f      # fallback for clients without ML-KEM


def test_live_nginx_keeps_tls12_and_one_server_with_the_pin():
    text = (ROOT / NGINX_FILES[0]).read_text()
    assert re.search(r"^\s*ssl_protocols\s+TLSv1\.2 TLSv1\.3;", text, re.M)
    # the pin sits in the 443 server block, not the port-80 redirect
    first_server = text.split("server {")[1]
    assert "listen 443 ssl" in first_server and "ssl_ecdh_curve" in first_server


def test_sshd_configs_allow_hybrid_kex_only():
    for f in SSHD_FILES:
        text = (ROOT / f).read_text()
        kex, ciphers, macs = (_option(text, n) for n in ("KexAlgorithms", "Ciphers", "MACs"))
        assert kex == [HYBRID_KEX], f
        assert ciphers == [CIPHERS] and macs == [MACS], f
        for alg in kex[0]:
            assert "mlkem" in alg or "sntrup" in alg, (f, alg)           # never a classical-only exchange
        assert not any(m.startswith("hmac-sha1") or "-etm" not in m for m in macs[0]), f
        assert not any(c.startswith("aes128") or c.startswith("3des") for c in ciphers[0]), f


def test_dropin_sorts_before_the_crypto_policy_include():
    name = "40-ctdc-pq.conf"
    assert (ROOT / "config/sshd-pq" / name).is_file()
    assert name < "50-redhat.conf"
    apply = (ROOT / "config/sshd-pq/apply.sh").read_text()
    assert f"DEST=/etc/ssh/sshd_config.d/{name}" in apply


def test_installer_validates_checks_effective_values_and_backs_out():
    s = (ROOT / "config/sshd-pq/apply.sh").read_text()
    assert "set -euo pipefail" in s and "(( EUID == 0 ))" in s
    body = s[s.index("install_pq() {"):s.index("remove_pq() {")]
    # validate, then compare the effective values, then reload -- each failure removes the file first
    assert body.index("sshd -t") < body.index("have \"$k\"") < body.index("reload ||")
    assert body.count('rm -f "$DEST"') == 3
    assert "systemctl reload" in s and "systemctl restart" not in s    # open sessions stay up
    for k in ("kexalgorithms", "ciphers", "macs"):
        assert k in s
    assert "ext-info-" in s and "kex-strict-" in s                    # protocol markers are not algorithms


def test_gate_installer_still_validates_before_restart():
    s = (ROOT / "config/device-release-sshd/apply.sh").read_text()
    assert s.index('sshd -t -f "$ETC/sshd_config"') < s.index('systemctl restart "$UNIT"')
