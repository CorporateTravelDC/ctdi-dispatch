# The release gate's own sshd (`config/device-release-sshd`, 2026-11-29)

## Why

The device release flow (`docs/DNS_LEAK_WATCH.md`, "release", and `scripts/device-release-gate.py`) relies on one
property: a device's release key can run **only** the gate, for **only** that device. It was written as an OpenSSH
forced command in the operator's `authorized_keys`:

    restrict,command="<repo>/scripts/device-release-gate.sh <host>" ssh-ed25519 AAAA... ctdc-release-<device>

That line never applied. **Tailscale SSH** (`RunSSH: true`, the box's primary admin path, `docs/HEADLESS_ACCESS.md`)
answers every SSH connection to the box's tailnet addresses on port 22. It authorizes from tailnet identity and the
tailnet policy, and never reads `authorized_keys`. On 2026-11-29 the phone's release-key test (`ssh -i <release key>
... status`) received a plain shell: `bash: status: command not found`. With `IdentitiesOnly=yes` the result was the
same, because no key was being checked at all.

## What it is

A second OpenSSH daemon, `ctdc-release-sshd.service` (root unit), on **tcp/2242**, with these properties:

- **Tailnet addresses only.** `listen.conf` is rewritten before every start from `tailscale ip -4/-6` (only
  `100.x` / `fd7a:115c:a1e0:` addresses are accepted). With no tailnet address the start fails and retries. It never
  falls back to listening on every address.
- **Release keys only.** `AuthorizedKeysFile /etc/ctdc-release-sshd/keys/%u` is a root-owned list. Every line must have
  exactly the gate shape (`restrict[,verify-required],command="<gate> <host>" ssh-ed25519|sk-ssh-ed25519@openssh.com
  <base64> [comment]`). One foreign line makes the whole list refused.
- **The gate only.** `ForceCommand` runs `release_sshd.py force`. With `ExposeAuthInfo`, that reads the key that
  actually authenticated, finds that key's single line in the list and executes the gate for that line's host. With
  an unknown key, two matches or odd auth info, it prints `refused` and runs nothing. The per-key `command=` and the
  ForceCommand are independent locks.
- **No shell, no forwarding.** The config sets `PermitTTY no`, `DisableForwarding yes`, `PermitUserRC no`,
  `AllowUsers corporatetraveldc` and `PermitRootLogin no`, and accepts public keys only (ed25519, or FIDO2 ed25519-sk).
- **SELinux.** The port is labelled `ssh_port_t` (`semanage port -a -t ssh_port_t -p tcp 2242`; tcp/2207 was not used
  because it is already `hplip_port_t`). The stock `sshd_t` policy covers the daemon. The config lives under `/etc`
  (`etc_t`) and the host key is the box's own.
- **The device firewall.** `config/device-access` `SSH_PORT` is now 2242, so in a device lockdown a gate-only device
  reaches only this listener.

The normal sshd and Tailscale SSH on port 22 are untouched.

**The tailnet policy must admit tcp/2242.** The policy's grant to the server tag lists its ports explicitly, so
until `tcp:2242` is added there, tailscaled drops the traffic before it reaches the box. The tracked copy
(`tailscale/policy.hujson`) carries the line. Apply it in the Tailscale admin console (Access controls), then
re-export as `docs/HEADLESS_ACCESS.md` describes.

## Operator use

    sudo config/device-release-sshd/apply.sh install          # also copies existing gate lines from your authorized_keys
    sudo config/device-release-sshd/apply.sh add <tailnet-name>   # paste that device's .pub line when asked
    sudo config/device-release-sshd/apply.sh status

On each device, `~/.config/ctdc-release.conf` may set `PORT=` (default 2242). The first connection records the host
key for `[<box>]:2242`, which is separate from port 22's:

    ssh -p 2242 -i <release key> -o IdentitiesOnly=yes corporatetraveldc@<box> status     # -> open

## Still open (not fixed by this)

- **Tailscale SSH and the device firewall.** The tracked policy's SSH rule is `action: check`, `src` the owner identity,
  so every device signed in as the owner, a held phone included, may open a Tailscale SSH session.
  Also, by Tailscale's design, port-22 Tailscale SSH sessions are handled inside
  tailscaled. A gate-only or cut device that the tailnet SSH policy admits may therefore never meet this box's
  `ctdc_devaccess` table (unverified here). The controls are in the tailnet policy:
  - narrow the `ssh` rule's `src` from the owner identity to the admin devices (a tag on each), keeping `check`; or
  - make a plain sshd the primary path and keep Tailscale SSH for break-glass.
- **SELinux for tailscaled.** `selinux/corporatetraveldc-tailscaled.te` grants the stock **`sshd_t`** domain wide
  rights (write to all `var_lib_t`, netfilter sockets, iptables, TPM, NetworkManager D-Bus). tailscaled runs as
  `unconfined_service_t`, not `sshd_t`, so those rules only widen the real sshd. `corporatetraveldc-tailscale-ssh-login.te`
  (pihole repo only, outside the signed manifest) lets any `unconfined_service_t` process transition to `unconfined_t`.
  A real `tailscaled_t` module, permissive first, is the next step.
