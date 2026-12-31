# Device access over Tailscale

`config/device-access/` is the box's own access control for the devices that reach it over Tailscale: a laptop, a
phone, a tablet, and any workstation the operator pins. It sits **inside** two outer layers that it never replaces:

1. **The Tailscale admin console**, authoritative for the whole tailnet. Remove a device, or **expire its key**: an
   expired device drops off the tailnet at once and cannot reach the box from any network; its user's
   re-authentication (a new node key on the same machine key) brings it back. With **Tailnet Lock** on (it is on
   here), a re-authenticated node key also needs a signature from a trusted signing key before it works anywhere.
2. **Cloudflare Access and the agent gateway** for everything that reaches the box from the internet.

## The pieces

| Piece | Runs as | Does |
|---|---|---|
| `scripts/device-release-gate.py` | the operator (a device key's forced command, or the operator's own shell) | keeps the state: pins, locks, lockdown passes, the lockdown record; signs a device's own release or pass |
| `config/device-access/device_access.py` | root, every minute and at once on a state change (`ctdc-devaccess.timer`, `.path`) | maps each live tailnet peer to its machine and node key, and writes the nft table `inet ctdc_devaccess` on `tailscale0` (input and forward) |

## The rules

| | A device that fails a check | Every other device |
|---|---|---|
| **Normal** | **cut off** from the box over Tailscale: every packet dropped, open sessions too | unaffected |
| **Lockdown** | cut off | every pinned device loses its pass and is **gate-only**: only SSH to the gate's own sshd (`SSH_PORT`, tcp/2242, `docs/DEVICE_RELEASE_SSHD.md`), which reaches only the release gate |

A **failed check** is no answer within 10 minutes, a refused signature (a wrong approval passphrase), or a failed
**silent tailnet pass**: the connection is not from the device's own Tailscale address with the machine key pinned
for it. The device only ever sees "locked"; the operator gets a priority-1 push on the private hold topic and a
board post.

**The allowlist** (`ALLOWLIST=yes`): only peers whose machine key is pinned reach the box over Tailscale. Pins are the
release devices (`pin HOST`) and admin pins (`pin HOST admin`, e.g. a workstation that holds the signing keys). A
peer with a pinned **name** on another machine is a stranger. Replies to connections the box opened always pass. In
a lockdown the allowlist applies whatever the setting. It is never applied when it would resolve to zero addresses.

**Getting back in during a lockdown** needs the pinned machine key AND either a pass signed through the gate (the
device's own `ctdc-release`, with the operator's approval passphrase) or a Tailscale re-authentication
(`REAUTH_PASSES=yes`: its node key differs from the one recorded when the lockdown began). With Tailnet Lock on, that
re-authentication already needed a trusted signature. `REAUTH_PASSES=no` leaves only the signed pass.

**Identity (2026-11-28).** "Machine key" on this page means the device's Tailscale identity as the box can read it.
`tailscale whois` here exposes no peer machine key, so it is the **stable node ID** (`Node.StableID`): stable through
renames and re-logins, new on a reinstall, which with Tailnet Lock on needs a trusted signature. Pins hold that ID.

## The binding tripwire (2026-11-28, operator)

For each pinned device, root's ledger keeps a **keyed hash** of its node ID and its current node key (the tag key;
no raw ID or key is stored or shown). Each pass compares the hash with what is live:

| What changed | What it means | What happens |
|---|---|---|
| Same node ID, **new node key** | The device re-logged in to Tailscale: a key renewal, a sign-in, or someone with the device unlocked | **That device is held**: gate-only until a pass is signed on it (`ctdc-release`, the operator's passphrase), or `sudo config/device-access/apply.sh release <name or tag>`. A quiet notice names its tag. |
| A pinned name on a **different node ID**, online | A reinstall, or another device using the name (it needed a Tailnet Lock signature to join) | **Device lockdown**: every device gate-only until a signed thaw. |
| A pinned node **not connected** (offline) for `OFFLINE_HOLD_MIN` minutes (default 15) | The device is off the tailnet, or its Tailscale is stopped | **That device is held** like a re-login: gate-only until a signed pass or a root release. A push and an email name its tag, once per hold. It is never locked. |
| A pinned node **not signed in** (gone from the tailnet) for `OFFLINE_HOLD_MIN` minutes | Logged out, removed or wiped in the admin console | **That device is held** in the same way. A lost phone removed in the console never locks you out of the box. |

Key expiry is off on every device (operator, 2026-12-31: the Tailscale login needs Gmail, a password and a hardware
token), so a disconnect or a sign-out is evidence, not maintenance. A return inside the grace time restarts the clock.
A signed pass or a release also restarts it.

`REAUTH_PASSES` now defaults to `no`: a re-login is a trigger, so only a signed pass brings a device back. A stale
offline node with a pinned name does not count; a replacement has to be online to be a threat.

## The Tailnet Lock pin (the rogue-signer failsafe)

`/etc/ctdc-devaccess/tailnet-lock.pin` (root-owned, outside the repo, like the manifest signing pin) lists the
tailnet's trusted Tailnet Lock signing keys as `name tlpub:<64 hex>`, one of them `pi5` for this box. Every pass
compares it with `tailscale lock status`. A **device lockdown starts automatically**, with a quiet notice and a board
post, when:
- a trusted signing key appears that is not in the pin (a rogue signer);
- a pinned key is no longer trusted;
- Tailnet Lock is off;
- this box's own lock key is not the `pi5` line.

Reports and notices give counts only, never key values. The report (`apply.sh status`), the gate's `locks`
listing, its lock push and board post name every device only by its tag (`dev-<10 hex>`, the DNS leak watch's keyed
hash of its pinned machine key, the same tag the leak watch shows, so a rename does not change it);
`unlock`, `apply.sh release` take a name or a tag. The vault keeps the ledger (contribution task
`tailnet-lock-authority-ledger`). Adding or rotating a signer is two operator steps, in Tailnet Lock and in the pin.
Until both agree, the box stays in lockdown.

## Locked at the firewall: the ledger, the box binding, the boot table, the edge

The gate's files belong to the operator account. The firewall keeps its **own copy**, so a lock still holds if
someone edits those files, boots the box, or copies the install elsewhere. This mirrors the honeypot jail, which bans
an address locally and also pushes the ban to Cloudflare.

| Layer | Where | What it holds |
|---|---|---|
| **Ledger** | `/etc/ctdc-devaccess/ledger.json` (root, 0600) | Locks and the lockdown are **sticky**: they end only when the gate's record is gone **and** the signed approval verifies here. Pins are adopted outside a lockdown and **frozen** during one; a removal still applies. |
| **Receipts** | `STATE_DIR/receipts/` (written by the gate) | Each signed unlock, thaw and lockdown pass is copied here. Root re-verifies it with `ssh-keygen -Y verify` against `/etc/ctdc-devaccess/approval-signers`, which `apply.sh signers` pins (public keys only). Nothing the gate supplies is trusted, and a receipt counts only once. |
| **Box binding** (`BIND=yes`) | the ledger | Records a hash of this box's hardware serial and machine id. On other hardware (a migrated or cloned install), or with the ledger missing beside an installed Tailnet Lock pin, a **lockdown starts**. A new Tailscale node also fails the pi5 Tailnet Lock check. |
| **Boot table** | `/etc/ctdc-devaccess/boot.nft` (root, 0600) | The last table that loaded, put back by `ctdc-devaccess-boot.service` before `tailscaled` starts. Locks hold from the first packet. |
| **Edge** (`EDGE_EXPIRE`) | the Tailscale API | `locked`: expire a locked device's key, so it drops off the tailnet on every network. It is expired again if it re-authenticates while still locked. `all`: also expire every **unpinned** peer during a lockdown. This also catches servers and shared nodes you have not pinned, so pin those first. The token lives in `/etc/ctdc-devaccess/tailscale-api.token` (root, 0600, typed blind with `apply.sh edge-token`) and is only ever sent as a request header. Tailscale API access tokens expire (90 days at most), so renew it. |

Root's own hand steps (`sudo` is the factor; for when a receipt cannot verify):

```
sudo config/device-access/apply.sh release <host>   # drop a ledger lock (the gate's own lock must be gone too)
                                                    # or a re-login hold (2026-12-06: name or tag, lock or not)
sudo config/device-access/apply.sh thaw             # drop the ledger lockdown
sudo config/device-access/apply.sh rebind           # after a DELIBERATE move to new hardware
sudo config/device-access/apply.sh signers FILE     # FILE from: scripts/device-release-gate.sh signers
```

Cloudflare is not part of this. Tailnet traffic never passes through it, and banning a phone's carrier address at
the edge would also block everyone else behind that address.

## Signed operator steps (approval kind `device-access`)

Every step that opens access needs the operator's SSH-signed approval; tightening never does.

```
scripts/device-release-gate.sh pin <host> [admin]   # record a machine key (prints only its last 6 characters)
scripts/device-release-gate.sh lockdown on          # start the lockdown (records each pinned node key)
scripts/device-release-gate.sh unlock <host>        # files device-access-unlock-<host>; sign it; run it again
scripts/device-release-gate.sh thaw                 # files device-access-thaw; sign it; run it again
scripts/device-release-gate.sh locks                # lockdown state, locks, passes, pins
sudo config/device-access/apply.sh status           # the firewall's last pass: who is allowed, gate-only, cut
```

Every one of these refuses to run through a device key. A cut-off device cannot release itself: the unlock is made
from the operator's own shell (another allowlisted machine, the local console, or the Cloudflare operator console).

## What it cannot do

- It cannot see traffic that never reaches the box: a device off the tailnet is the Tailscale console's to judge.
- A missing hardware-key PIN fails on the device before any SSH attempt; the box's fail2ban `sshd` jail (5 failures in
  10 minutes, 1 hour) covers repeated failed attempts.
- It guards the Tailscale interface only. LAN and Cloudflare paths have their own controls.
