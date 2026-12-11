# DNS lock: Pi-hole and Unbound only (2026-11-27)

**Operator's requirement:** every DNS lookup goes through **Pi-hole, then Unbound**. That covers this box's own
traffic on all three uplinks (`end0`, `wld0`, `enu1`), and everything from tailnet peers, exit-node clients
included. Unbound forwards only **this tailnet's** MagicDNS names to Tailscale.

## Before this change (checked live 2026-11-27)

- **The box's own lookups:** `/etc/resolv.conf` is `nameserver 127.0.0.1` only, and immutable (`chattr +i`).
  So DHCP and router advertisements can't change it.
  - Pi-hole-FTL (user `pihole`) listens on :53 and forwards to Unbound (user `unbound`) on 127.0.0.1:5335.
    Unbound is fully recursive.
  - NetworkManager still accepted DHCP DNS on "Auto Ethernet" and "jorransgateway 1". It was never used, because
    of the immutable file, but the relay switches `ignore-auto-dns` on for every profile anyway.
- **Tailnet peers:** the tailnet's global nameserver is this box (100.x.x.x), so MagicDNS clients already use
  Pi-hole. The exit-node table already dropped DoT/DoQ and known DoH addresses from peers.
- **Gap 1, outside resolvers:** any process, container or peer with a hard-coded resolver could query an outside
  server directly. A test query from the box to 75.75.75.75 over `end0` was answered.
- **Gap 2, the ts.net forward:** Unbound sent all of `ts.net.` to Tailscale's resolver, not just this tailnet's
  names.

## What it changes

- **`ctdc-dnslock.nft`** is its own `inet ctdc_dnslock` table, loaded by `corporatetraveldc-dnslock.service`.
  - **Outbound DNS:** loopback is free. Unbound may reach 53/853. Every other outbound 53/853 packet is logged
    with its UID (rate-limited, prefix `ctdc-dns-bypass`), counted, then accepted (`--audit`) or rejected
    (`--enforce`).
  - **Tailnet peers:** a port-53 query arriving on `tailscale0` is redirected to this box's Pi-hole.
- **`60-tailscale-magicdns.conf.in`** is rendered into `/etc/unbound/conf.d/`:
  - **The forward:** only `<this tailnet's MagicDNS suffix>.` goes to 100.100.100.100.
  - **Rendering:** the suffix is filled in at install from `tailscale status --json`, so it is never written
    into a tracked file, which this repo's public mirror would publish.
  - **Ownership:** this replaces the copy in `pihole-unbound-selinux-internal`.

## Order

1. Run `--unbound`.
2. Run `--audit`, and watch the `ctdc-dns-bypass` log lines for a while.
3. Run `--enforce`, only once nothing but Unbound is counted.

A container or peer that was quietly using an outside resolver shows up in step 2 by UID. Fix it first; an enforced
block would cut it off.

**Undo:** `--remove` unloads the table and the unit. The previous Unbound file is kept as
`60-tailscale-magicdns.conf.bak-<UTC>`.

## Encrypted DNS from this box (2026-11-29)

Operator: "disable encrypted DNS outbound unless it's coming through Pi-hole or Unbound." The same table now also
catches the box's own **DoT** (tcp/udp 853, already in the plain-DNS rule), **DoQ** (udp 8853) and **DoH** (tcp/udp
443 to a known public resolver address). Pi-hole already blocks DoH resolver *names* (the aggressive-encrypted-dns
profile), so a process on this box can't bootstrap DoH by name; this closes the hard-coded-address path.

- **The address list** is HaGeZi's `ips/doh.txt`, the one `config/exit-node` already drops for forwarded peers. It is
  copied from the live exit-node table when that table is loaded, otherwise downloaded at apply time (never on the
  metered hotspot). No copy is committed. Re-run the apply to refresh it.
- **Its own switch.** `--doh-audit` counts and logs by UID (`ctdc-doh-out `) and blocks nothing; `--doh-enforce`
  rejects. Each keeps the plain-DNS mode as installed, and `--audit` / `--enforce` keep the encrypted-DNS mode, so
  neither switch can loosen the other. `--status` shows both modes, the counters, the list size and which UIDs tried
  in the last 24 h.
- **The one exception: the uplink health probes.** The failover watchdog's TCP:443 fallback and the WiFi SDIO
  recovery check connect to 1.1.1.1, 8.8.8.8 and 9.9.9.9 on 443 (Google and Quad9 do not answer on 80, and the probes
  deliberately cover three providers). They run with the `ctdc-probe` group (the watchdog through `sg`, which checks
  `/etc/group`, so no re-login is needed; the root WiFi check sets its effective group for the probe socket). That
  group may reach only the probe addresses (`CTDC_PROBE_IPS`), only on tcp/443.
- **Order:** `--doh-audit`, watch `--status` for a day or two (only expected UIDs, ideally none), then `--doh-enforce`.
- **IPv6 (2026-12-11).** HaGeZi's `ips/doh.txt` has no IPv6 entries at all (1468 IPv4, 0 IPv6 on 2026-12-11), so
  `doh_ip6` was empty and DoH over IPv6 passed unlogged, from this box and from exit-node peers. `doh_ip6_known.txt`
  (tracked, the one exception to "no copy is committed") lists the IPv6 addresses the major resolvers publish on
  their own pages, one block per provider with its source page. `doh_list.py` merges it into every IPv6 list and
  `config/exit-node/apply.sh` merges it into the peers' set. Providers whose own pages list no IPv6 address are not
  in it yet; add an address only from the provider's own documentation.
- **Refresh (2026-12-11).** The IPv4 list was copied once and never refreshed. `--refresh` re-renders both sets from a
  fresh download (never on the metered hotspot; fewer than 500 IPv4 entries or a failed download keeps the older
  list) and keeps both installed modes. `--install-refresh` copies this folder's engine to
  `/usr/local/libexec/ctdc-dnslock` (root-owned, so root never runs the group-readable checkout) and enables
  `corporatetraveldc-dnslock-refresh.timer` (Sundays 06:40 UTC, up to 30 min later). Re-run `--install-refresh` after
  any change here lands, so the copy matches the signed tree.
