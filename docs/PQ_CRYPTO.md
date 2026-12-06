# Post-quantum key exchange on the box (2026-12-06)

Operator 2026-12-06: move every key exchange the box controls to a hybrid post-quantum one (lattice-based ML-KEM
preferred), so traffic recorded today cannot be decrypted later by a quantum computer ("harvest now, decrypt later").
Signatures (manifest, commits, approvals) are a separate, later step: they need OpenSSH 10.6 / GnuPG 2.5, which Fedora
does not ship yet.

## What is pinned

| surface | setting | file | fallback kept |
|---|---|---|---|
| nginx :443 (tailnet runner) | `ssl_ecdh_curve X25519MLKEM768:X25519:secp256r1:secp384r1` | `nginx/conf.d/tailscale-dispatch-runner.conf` (live copy in `/etc/nginx/conf.d/`), and the alternate `config/nginx-tailnet-runner-https.conf` | yes: classical groups for clients without ML-KEM; TLS 1.2 stays |
| release gate sshd :2242 | `KexAlgorithms mlkem768x25519-sha256,sntrup761x25519-sha512,sntrup761x25519-sha512@openssh.com`; 256-bit ciphers; encrypt-then-MAC MACs | `config/device-release-sshd/sshd_config` (installed by its `apply.sh install`) | no: hybrid only |
| system sshd :22 (LAN and loopback) | the same three lines | `config/sshd-pq/40-ctdc-pq.conf` -> `/etc/ssh/sshd_config.d/40-ctdc-pq.conf` (`config/sshd-pq/apply.sh`) | no: hybrid only |

Not changed here, already hybrid: Tailscale WireGuard handshakes between devices on 1.106 or later (every tailnet
device since 2026-12-06), Tailscale SSH on port 22 of the tailnet addresses (Tailscale's own SSH server, not sshd),
cloudflared to the Cloudflare edge (prefers X25519MLKEM768 by default).

## Who can still connect

- **SSH:** any client on OpenSSH 9.9 or later uses ML-KEM-768 + X25519; OpenSSH 8.5 to 9.8 uses sntrup761 + X25519.
  Older OpenSSH, and SSH apps that offer only classical key exchange, are refused before authentication with "no
  matching key exchange method". Termux and current Fedora are well past 9.9.
- **HTTPS:** every client still connects; clients with ML-KEM (current browsers, OpenSSL 3.5, Go 1.24) get the hybrid.

## Why sshd :22 takes the drop-in

Fedora's `sshd_config` includes `sshd_config.d/*.conf` first, and sshd keeps the first value it reads for each
option. `50-redhat.conf` pulls in the system crypto policy, which lists ML-KEM first but still allows classical
key exchange. `40-ctdc-pq.conf` sorts before it. `apply.sh install` checks the effective values with `sshd -T` and
removes the file again if anything earlier overrides it or `sshd -t` fails.

## Verify (as the operator)

    openssl s_client -connect 127.0.0.1:443 -servername corporatetraveldc-dispatch.tailxxxxxxx.ts.net -groups X25519MLKEM768 </dev/null 2>/dev/null | grep -E 'Negotiated TLS1.3 group'
    sudo config/sshd-pq/apply.sh status
    ssh -o BatchMode=yes -o KexAlgorithms=curve25519-sha256 -o ConnectTimeout=5 -p 22 127.0.0.1 true   # expect: no matching key exchange method

## Roll back

- nginx: `git revert` the commit, copy the file back to `/etc/nginx/conf.d/`, `sudo nginx -t && sudo systemctl reload nginx`.
- sshd :22: `sudo config/sshd-pq/apply.sh remove` (reachable over Tailscale SSH, which this never touches).
- gate :2242: `git revert` the commit, then `sudo config/device-release-sshd/apply.sh install`.

## Next (docs/PQ inventory, Phase 1-2)

cloudflared strict `--post-quantum` (test one connector first: it drops the tunnel when the uplink blocks QUIC), an
ML-DSA-65 co-signature on `MANIFEST.sha256` with OpenSSL 3.5, and data-driven SSH key-type allowlists so ML-DSA
composite keys can be admitted when OpenSSH 10.6 lands.
