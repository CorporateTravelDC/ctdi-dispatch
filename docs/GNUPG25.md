# GnuPG 2.5 in /usr/local (2026-12-06; location 2026-12-07)

Operator 2026-12-06: move off GnuPG 2.4, which upstream ended on 2026-06-30. Fedora 44, 45 and Rawhide all still ship
2.4.9, so 2.5 is built from the upstream release tarballs.

Since 2026-12-07 (operator: "default locations, not /opt") it installs into `/usr/local`, the standard place for
locally built software:
- `/usr/local/bin` comes before `/usr/bin` in every command search path (the operator's, root's and sudo's secure_path), so plain
  `gpg` is 2.5.
- Fedora's 2.4.9 stays in `/usr/bin`, owned by its package. Overwriting it would be undone by the next dnf update and
  flagged by `rpm -V`.
- The first build (2026-12-06) went to `/opt/gnupg-2.5`. The rebuild removes it once its own selftest passes.

## What is built

| package | version | why it is in the prefix |
|---|---|---|
| libgpg-error | 1.61 | GnuPG 2.5 and the two libraries below build against one consistent copy |
| libassuan | 3.0.2 | GnuPG 2.5 needs libassuan 3; Fedora ships 2.5.7 |
| libksba | 1.9.1 | the current release, same reason as libgpg-error |
| gnupg | 2.5.24 | the supported series; adds Kyber (ML-KEM) encryption |

System libgcrypt (1.12.x, which has Kyber) and nPth (1.8) are used as they are. Pinentry is the system one.

The three libraries install under `/usr/local/lib`. That directory is not on the system loader path, so nothing else
on the box picks them up. GnuPG 2.5 finds them through its rpath.

## How it is built: `scripts/gnupg/build-gnupg25.sh SRC_DIR`

1. **Sources are checked twice before anything is built.** Each tarball must match a sha256 pinned in the script,
   and carry a good signature from a release key whose fingerprint is pinned in the script (from gnupg.org's
   signature key page, read 2026-12-06). A key file holding any other primary key is refused.
2. Build dependencies come from dnf (root).
3. Each package is configured, built at low priority behind the load gate, and must pass its own `make check`
   before it is installed. A failing test installs nothing.
4. A selftest runs in a throwaway home directory, never `~/.gnupg` and never the running agent. It makes a test key
   with 2.5, signs a file and verifies the signature with Fedora's `/usr/bin/gpgv` (2.4), so signatures stay readable by
   every 2.4 verifier. Then it adds a Kyber encryption subkey (ML-KEM-768 + X25519) and does an encrypt/decrypt
   round trip.

## What it changes, and what the operator does by hand

**What the build changes.** It changes which `gpg` a plain command finds. Afterwards, git signing, the manifest signing and the
backup step all run 2.5 with no config change.

**What it never touches.** The operator's keys, `~/.gnupg`, and any agent: the build never starts, stops or
reconfigures one.

**What the operator does by hand, once.** Fedora's per-user systemd sockets would still start the 2.4 agent and
keyboxd on demand; those are the "server is older than us" warnings. The operator switches those sockets off, and 2.5
then starts its own. The commands are in the 2026-12-07 relay notes.

## Switching signing (a separate, deliberate step)

Signatures in 2.5 are the same classical Ed25519 signatures as in 2.4. Kyber is an *encryption* subkey, so switching
gains no post-quantum signing; it gains a supported GnuPG and the option of a Kyber subkey for backups. The two
versions must not share one key home with two different agents. So the switch is one step: stop the 2.4 agent,
check that git's `gpg.program` (if set) and the gpg-cache alias use plain `gpg` or `/usr/local`, sign a test commit
and verify it, and keep the 2.4 path as the fallback. It is made by the operator when convenient, not inside the
same run that builds 2.5. The same session adds the Kyber encryption subkeys (backup recipient first, then the
operator key) and moves the backup encryption step to 2.5; that is the part that makes GnuPG post-quantum. See the
status table in `docs/PQ_CRYPTO.md`.
