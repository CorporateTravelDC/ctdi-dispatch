# dns-root

**A local, verified copy of the DNS root zone for Unbound (RFC 8806), plus the resolver's cache tightening.**
Operator, 2026-12-01.

Unbound answers the root's part of every lookup from a file on the box and stops asking the root servers. The file is
pulled at install and checked every 6 hours, over HTTPS from IANA's InterNIC copy (conditional on Last-Modified), with
a zone transfer from ICANN's public transfer servers as the fallback. Before a file is used, the engine checks its
structure:
- the root SOA comes first, and a ZONEMD record carries the same serial;
- the zone is signed;
- all 13 root servers are listed;
- the size is sane;
- the serial never goes backwards.

On load, Unbound does the cryptographic check: the ZONEMD digest, with the SOA and ZONEMD signatures verified against
the DNSSEC trust anchor. A file that fails is not used. The engine puts the previous file back, and Unbound keeps
resolving, asking the root servers if it has to. Every run leaves a receipt in `/var/lib/ctdc-dnsroot/receipts.jsonl`.

    sudo config/dns-root/apply.sh install   # engine, units, first pull, drop-in + include, checkconf, restart, checks
    sudo config/dns-root/apply.sh pull      # run the 6-hour pull now
    sudo config/dns-root/apply.sh status
    sudo config/dns-root/apply.sh remove    # back to asking the root servers

## The cache settings (55-ctdc-resolver.conf, included at the end of unbound.conf)

| Setting | Before | Now | Why |
|---|---|---|---|
| `cache-max-ttl` | 86400 | 3600 | No answer is cached longer than an hour |
| `serve-expired-ttl` | 86400 | 3600 | An expired answer is served at most an hour past expiry, and only when a fresh one has not arrived in 1.8 s (RFC 8767) |
| `cache-min-ttl` | 300 | 60 | Short-lived answers are respected; a 0 or 1 s TTL still cannot hammer the resolver |
| `aggressive-nsec` | unset | yes | "Does not exist" is answered from signed proof already in the cache (RFC 8198) |

Pi-hole's own stale-answer window (`dns.cache.optimizer`) is held at no more than 3600 s by the installer.

The DNS latency guard (`config/dns-latency`) times cached lookups, so these settings do not move its threshold. The
6-hour refresh reloads only the root zone (`unbound-control auth_zone_reload .`), never the cache.

## What the local root does and does not hide

- **The root step is gone.** Nothing about a lookup goes to the root servers. The pull itself shows only that this box
  downloads the root zone: a TLS connection to www.internic.net and about 2 MB.
- **The rest of the path is unchanged.** Unbound still asks the top-level servers and each site's own name servers in
  plain DNS, so an ISP on the path can watch those packets. Query-name minimisation (on) limits what each server sees.
  Only a tunnel to a resolver site you trust, or encrypted transport to authoritative servers (RFC 9539, experimental
  and barely deployed), would hide them.

## Interception canary

Each run also sends the root SOA query to 192.0.2.1 (TEST-NET-1, RFC 5737), where no DNS server exists, over UDP and
TCP. No answer is the only correct result. Any answer means something on the path is answering port-53 traffic that
was not addressed to it. That is recorded as a receipt, and the unit exits non-zero, so the platform's failed-unit
checks see it. The box never falls back to an uplink's DNS: `/etc/resolv.conf` is `127.0.0.1` only, and the DNS lock
(`config/dns-lock`) lets only Unbound send DNS off the box.
