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
| A pinned node **offline** or **not signed in**, for any time | The device is switched off, or its Tailscale is stopped or logged out | **Nothing.** A device that is off is never held (operator, 2026-12-31: the tablet is almost never on, and the laptop can be off for a day or two). If it comes back with a new node key, the re-login row above holds it. |

Key expiry is off on every device (operator, 2026-12-31: the Tailscale login needs Gmail, a password and a hardware
token). The offline hold of 2026-12-31 (`OFFLINE_HOLD_MIN`) is retired the same day: it held devices that were only
switched off. Holds that it placed are released on the first pass of the new code. The key stays in the config, unused.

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

## The privacy window (2027-01-01, operator)

The operator asked for "a privacy window in multiple phases", "without making the entire network a target. Also, if
something happens, it limits it just to that specific device." A window is for ONE pinned device and a set time.

| Tier | Longest | For | What changes |
|---|---|---|---|
| `captive` | 10 minutes | a captive portal (hotel Wi-Fi) | through Pi-hole and logged, but no block for that device (the default); `--allow` (5 exact names) keeps its blocks |
| `open` | 30 minutes | a demo, research on a few sites | `--allow` with at most 25 exact names, or `--all` |
| `bypass` | 30 minutes | an executive on their own VPN, or who does not trust our DNS filter | the WHOLE device is out of the stack, with no records; needs `--i-understand-no-records` |
| `travel` | 24 hours (1440 minutes) | a long trip or a long board meeting over the device's own VPN | as bypass |

```
sudo config/device-access/apply.sh window captive TAG --reason "hotel Wi-Fi portal"
sudo config/device-access/apply.sh window open TAG --minutes 20 --allow a.example.com,b.example.com --reason "..."
sudo config/device-access/apply.sh window open TAG --all --lan 10.x.x.x --reason "demo"
sudo config/device-access/apply.sh window bypass TAG --reason "..." --i-understand-no-records
sudo config/device-access/apply.sh window travel TAG --minutes 720 --reason "..."
sudo config/device-access/apply.sh window close TAG
sudo config/device-access/apply.sh window status
sudo config/device-access/apply.sh window policy
```

What every tier does:
- **Gate side.** A re-login on that device (the same node ID with a new node key) is accepted, not held, until the
  window ends. At the close, the device's current key becomes the recorded one. If the device is not on the tailnet
  at the close, its key stays as last recorded, and a later re-login is held as usual. Every other device is held as
  before. For bypass and travel, only a re-login with the SAME Tailscale login is accepted (see below).
- **Limits.** One window for each device. At most two captive, open or bypass windows on the box, and one bypass of
  them. Travel windows count apart: `TRAVEL_MAX_CONCURRENT` (default 4). A window never opens during a lockdown, and
  a lockdown closes every window (a travel window with an urgent notice). A LOCKED device is refused, and so is a
  device HELD after a re-login: release it first. A device in the DNS leak quarantine gets no bypass or travel.
- **Close.** The minute pass (`ctdc-devaccess.timer`) closes a window on the first pass after its end. This does not
  depend on the command that opened it. A failed close is tried again each minute. It sends an urgent notice the
  first time and then every tenth try. A failed open undoes itself and refuses. A travel window sends a quiet
  reminder one hour before its end.

### Captive and open: the Pi-hole side

- The device's tailnet addresses, and its home-LAN address with `--lan`, answer from a Pi-hole group of their own,
  `ctdc-window-<tag>`.
  - `--allow`: the group gets every adlist and deny entry that the device had, plus exact allows that belong to this
    group only. Pi-hole's trigger puts each new row in Default, so the window takes it back out in the same
    transaction.
  - `--all`, and captive by default: the group has no adlist and no deny entry.
  - The operator's deny entries and adlists are never edited, disabled or removed.
  - After each change the window runs `pihole reloaddns`. It re-reads the lists and flushes the cache, so no answer
    cached during the window outlives it.
- The close deletes the group and the allows that the window made, and it gives each client back its own groups. An
  allow or client that was there before keeps its row.
- **Records.** The ledger keeps tags, times, counts and Pi-hole row numbers, never an address, a key, a name or the
  reason. The reason is kept as a hash. `window status` shows the open windows and the last 10 events.

### Bypass and travel: the whole device out of the stack

The operator's words: "If bypass or travel is enabled, it is a full device or full user on-device split tunnel.
Beyond the time, the user, and the approval reason, nothing during that period is tracked whatsoever on Pi-hole or
anything." The device is matched by its tailnet addresses (IPv4 and IPv6). `--lan` is refused for these two tiers.

| Recorder on this box | What the window does |
|---|---|
| Egress through this box (exit node) | A table of its own per device, `ctdc_privwin_dev_<hex>`, drops its forwarded traffic to or from anything off the tailnet, ahead of every other forward chain, so it never reaches MASQUERADE and never leaves through our public address |
| Pi-hole query log, Unbound query log | The same table refuses everything from the device to this box except the release gate's SSH port, DNS included: no query reaches Pi-hole or Unbound |
| DNS lock (`ctdc_dnslock` `pre`) | An accept first, so its port-53 traffic is not redirected to Pi-hole |
| DNS leak watch (`ctdc_dnsleak` `pre_dns`, `forward_main`) | Accepts first: no DNS-destination or new-flow records |
| Exit-node DoH drops (`ctdc_exitnode` `forward_aggressive_dns_ip`) | An accept first: no drop and no `ctdc-doh-ip` log line |
| Uplink meter (`ctdc_uplink_meter` `count_flows`) | Accepts in both directions: no byte counters |
| SNI watch | A runtime exclude, `/run/ctdc-privwin/exclude-<tag>.json`: the capture filter leaves the device out (the capture unit restarts at open and close), and the extraction drops any row from it after the window's start |
| DNS anomaly watch, blocklist gap, device labels | These read Pi-hole, which sees nothing from the device |
| Device-access table | No log rules |

- The accept rules carry the comment `ctdc-privwin <tag>`. The minute pass puts back any rule that a table reload
  removed, and it removes any rule, table or exclude file whose window is gone. The weekly DNS-lock reload can leave
  up to one minute before the accept is back. The egress table is also in the boot table, so it is in place at a
  reboot before `tailscaled` starts.
- **The device's own DNS.** The Tailscale DNS setting is tailnet-wide. During the window the device must use its own
  resolver or its own VPN (or turn off "Use Tailscale DNS"), because this box refuses its DNS.
- **Login change.** If the Tailscale login on the device changes during the window, the window closes at once with an
  urgent notice, and the new login is held as a re-login until a pass is signed.
- **Records, the only ones.** The ledger (root 0600) keeps the start and end, the Tailscale login, the device tag, the
  approval (the operator, the operator with the policy override, or "self" with the matched line and class, and a
  signed approval id when the class needs one), the reason as TEXT, and the egress proof. No traffic, no DNS, no
  counters. Notices carry only the tag, the tier and the times, never the reason or the login.

### What bypass proves

The operator's reason: "if something comes down the pipe because they do something sketchy and the DMCA or anything
similar comes down on that IP address, we can prove: that nothing on our sanctioned network ever went to or executed
whatever is on the list; that it was something that went outside of our Tailscale; that we have a name to tie to it."

- **The egress proof.** At the open, the engine installs the device's egress table and records the sha256 of the
  table as `nft list table` prints it, with the time. At the close, it records the sha256 again, just before it
  removes the table, with the removal time. If the table had to be put back during the window, each reinstall is
  recorded with its time and sha256, and an urgent notice goes out.
- **The window record.** The start and end, the login, the tag, the approval and the reason.
- Together they show that our public address could not carry that device in that window, and whose device and
  login it was.
- **Off the home network only.** Bypass and travel are for use OFF the home network. On home Wi-Fi the traffic
  leaves through our IP and is not covered: the home router, which this box does not control, sends it out. The open
  notice says so.
- **Home-network check.** Each pass compares Tailscale's current direct endpoint of the device with the home LAN
  (`HOME_LAN_NETS`: `auto` = this box's own private IPv4 networks off the tailnet). If the device is there, a
  priority notice goes out once, with the tag only: "device on home network during bypass". This is a presence check
  from live Tailscale state, not a traffic record. The device-labels mapping has no LAN addresses (it maps tailnet
  addresses only), so it cannot serve this check. A device relayed through DERP shows no direct endpoint, so the
  check cannot see it.
- **What it does not prove.** Tailscale keeps its own network flow logs for the tailnet (the tailnet has
  `data-plane-audit-logs` on), outside this box. Traffic that leaves through the home router is out of scope.

### The window policy

`WINDOW_POLICY` (`/etc/ctdc-devaccess/window-policy.conf`, root 0644) gives each device a class, much like DHCP
classes. The template is `config/device-access/window-policy.conf.example`. `apply.sh install` writes it only when the
file is not there, and never overwrites it.

- Membership, most specific first: device + user + group, device + user, device + group, device, user, tag, group,
  then `default`. Two classes at one level are refused as ambiguous. A `deny` line wins over everything.
- Bypass and travel need a compound device line: device + user, device + group, or all three.
- A class sets its tiers, its caps (`max_min`, `travel_max_min`), `self` and whether a self-opened bypass or travel
  needs the operator's signature (`approve_bypass`, default operator, and `approve_travel`, default none).
- The operator's own command goes through the policy too. `--override-policy` skips it, and the ledger records it.
- A missing or invalid policy refuses every window (fail closed) until it is fixed, or `--override-policy`.
- `apply.sh window policy` prints the resolved class of each pinned device, by tag only.

### A device opens its own window

Through the release gate: SSH command `window TIER [MINUTES]` on the device's gate key.
- The gate checks the silent tailnet pass (a mismatch locks the device, as for `release`), a lockdown, and the
  policy (the same code the root pass runs).
- When the class needs the operator's signature, the gate files `device-access-window-<host>`, asks for the
  passphrase and signs, as for `release`. A failure locks the device.
- The gate files the request in `STATE_DIR/window-requests/<host>`. The root minute pass checks it again (age at most
  10 minutes, the policy, the signed receipt made after the request, each receipt once only) and opens the window.
  The result goes to `STATE_DIR/window-results/<host>`, and the gate's `status` shows it. The notices say
  "Self-opened by <tag>".

## What it cannot do

- It cannot see traffic that never reaches the box: a device off the tailnet is the Tailscale console's to judge.
- A missing hardware-key PIN fails on the device before any SSH attempt; the box's fail2ban `sshd` jail (5 failures in
  10 minutes, 1 hour) covers repeated failed attempts.
- It guards the Tailscale interface only. LAN and Cloudflare paths have their own controls.
