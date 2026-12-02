# captive

**Captive-portal detection on the box's own uplinks, with neverssl.com as the trigger.** Operator, 2026-12-01.

The box keeps all DNS on its own resolver (`config/dns-lock`, `config/dns-root`). A hotel, venue or hotspot portal
blocks that until someone logs in, and until now nothing on the box noticed: NetworkManager's connectivity check has
been off since 2026-11-17 (`config/network/zz-ctdc-connectivity.conf`).

`captive_check.py` checks every uplink that has a default route, every 5 minutes and whenever an interface comes up
(the NetworkManager trigger `98-ctdc-captive-check`):
1. It resolves **neverssl.com, the only name it ever asks a venue's DNS**, through that network's own DNS server,
   sent from that uplink's address. It runs as the `unbound` user, which the DNS lock already allows, so the lock
   needs no exception.
2. It fetches `http://neverssl.com/` over that uplink without following redirects. NeverSSL is plain HTTP and never
   redirects on an open network, so a portal always intercepts it.
3. It records each uplink as **open** (the NeverSSL page), **captive** (a redirect, or a different page; the portal
   host is kept) or **no-answer**, in `/var/lib/ctdc-captive/state.json`.

When an uplink has just become captive, the check exits 3. Its `OnFailure=` runs `captive_notify.py` as the operator
account, which holds the push credentials, and that sends one ops-health push naming the uplink and the portal
address, so the portal can be completed from a device on the same network.

    sudo config/captive/apply.sh install    # scripts, units, trigger, 5-minute timer, one check now
    sudo config/captive/apply.sh status
    sudo config/captive/apply.sh remove

Limits:
- Most portals authorize by hardware address, so a phone logging in authorizes the phone, not the box. The push
  says which uplink is held. Completing the portal for the box itself is a separate step: from the box, or a device
  sharing its address, such as the hotspot.
- The check never changes routes; the failover watchdog stays the route arbiter.

## The devices (`config/dns-leak-watch/devices/ctdc-release`)

At a portal, the laptop no longer hands every name to the venue's DNS. For the 5-minute window:
- only neverssl.com and the portal's own host resolve through the venue;
- the redirect from neverssl.com names the portal host, and the portal page opens.

If the portal needs other names, typing `all` in the blank box opens every name until the re-lock, as before.
