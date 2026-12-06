# GnuPG 2.5 side by side (2026-12-06)

Operator 2026-12-06: move off GnuPG 2.4, which upstream ended on 2026-06-30. Fedora 44, 45 and Rawhide all still ship
2.4.9, so 2.5 is built from the upstream release tarballs into its own prefix, `/opt/gnupg-2.5`. The system 2.4 stays
installed: dnf and rpm use it, and signing keeps using it until the switch below is made on purpose.

## What is built

| package | version | why it is in the prefix |
|---|---|---|
| libgpg-error | 1.61 | GnuPG 2.5 and the two libraries below build against one consistent copy |
| libassuan | 3.0.2 | GnuPG 2.5 needs libassuan 3; Fedora ships 2.5.7 |
| libksba | 1.9.1 | the current release, same reason as libgpg-error |
| gnupg | 2.5.24 | the supported series; adds Kyber (ML-KEM) encryption |

System libgcrypt (1.12.x, which has Kyber) and nPth (1.8) are used as they are. Pinentry is the system one.

## How it is built: `scripts/gnupg/build-gnupg25.sh SRC_DIR`

1. **Sources are checked twice before anything is built.** Each tarball must match a sha256 pinned in the script,
   and carry a good signature from a release key whose fingerprint is pinned in the script (from gnupg.org's
   signature key page, read 2026-12-06). A key file holding any other primary key is refused.
2. Build dependencies come from dnf (root).
3. Each package is configured, built at low priority behind the load gate, and must pass its own `make check`
   before it is installed. A failing test installs nothing.
4. A selftest runs in a throwaway home directory, never `~/.gnupg` and never the running agent. It makes a test key
   with 2.5, signs a file and verifies the signature with the system `gpgv` (2.4), so signatures stay readable by
   every 2.4 verifier. Then it adds a Kyber encryption subkey (ML-KEM-768 + X25519) and does an encrypt/decrypt
   round trip.

## What it does not change

The operator's keys, `~/.gnupg`, the running gpg-agent, git's signing program and the manifest signing all stay on
2.4. Nothing on the box calls `/opt/gnupg-2.5` until the switch.

## Switching signing (a separate, deliberate step)

Signatures in 2.5 are the same classical Ed25519 signatures as in 2.4. Kyber is an *encryption* subkey, so switching
gains no post-quantum signing; it gains a supported GnuPG and the option of a Kyber subkey for backups. The two
versions must not share one key home with two different agents. So the switch is one step: stop the 2.4 agent,
point the signing path, git's `gpg.program` and the gpg-cache alias at `/opt/gnupg-2.5/bin`, sign a test commit
and verify it, and keep the 2.4 path as the fallback. It is made by the operator when convenient, not inside the
same run that builds 2.5. The same session adds the Kyber encryption subkeys (backup recipient first, then the
operator key) and moves the backup encryption step to 2.5; that is the part that makes GnuPG post-quantum. See the
status table in `docs/PQ_CRYPTO.md`.
