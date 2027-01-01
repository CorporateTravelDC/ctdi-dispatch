# SNI watch (2027-01-01)

Operator 2027-01-01: record the server name of every new TLS and QUIC connection that leaves the box as the
Tailscale exit node, for every device, for 90 days. Back it up the same way as the LADD tables.

## Why

Pi-hole logs the DNS question only. On 2026-12-31 the Uber driver app kept working through lookalike names when its
own names were blocked, and the question "which name did the app actually connect to" could not be answered. A
connection to a cached address leaves no DNS question at all. The server name (SNI) in the first TLS packet, or in
the QUIC Initial packet, names the server that the connection used.

## The parts

1. **Capture** (`ctdc-sniwatch-capture.service`, root): `dumpcap` on `tailscale0`. The capture filter keeps packets
   from the tailnet to port 443 (TCP and UDP), never to a tailnet address and never from this host. Only the upload
   direction is kept, in a ring of `RING_FILES` files of `RING_SECONDS` each (default 48 x 5 min), 0700 root.
2. **Extraction** (`ctdc-sniwatch.timer`, every 5 minutes, root): `sni_watch.py run`.
   * Waits for load headroom through the shared gate (`common.load_baseline.bringup_bar`). It skips the run if
     there is no headroom. The ring keeps 4 hours, so a skipped run loses nothing unless the load stays high.
   * Runs `tshark` on each closed ring file, keeps one row per ClientHello, then deletes the file. No payload is
     kept. Columns: time, client, source port, destination, port, TCP or QUIC, SNI, ALPN, ECH offered.
   * Maps a device's tailnet IPv6 address to its tailnet IPv4 address, the same key that Pi-hole logs.
   * Joins Pi-hole read-only: seconds since that client last asked for that name (within `DNS_WINDOW_S`) and the
     FTL status of that query. Empty means no question first.
   * Flags: 1 destination in `FLAG_RANGES`, 2 name under `FLAG_SUFFIXES`, 4 served certificate organisation is
     `FLAG_ORG`. A row with flag 1 or 4 and no `FLAG_BRAND` token in its name is **unbranded**.
   * Fetches the served certificate once per name and destination (`CERT_MAX_PER_RUN` a run, refreshed after
     `CERT_REFRESH_DAYS`): subject, organisation, issuer, serial, dates, SHA-256, CRL points, verified or not.
   * Deletes rows older than `RETENTION_DAYS`.
   * Writes `latest.json` (24-hour counts, flagged and unbranded names) and, at most hourly, a plain snapshot
     `snapshot/sni.sqlite` for the backup.
3. **Backup** (`scripts/backup/ctdi-backup.sh`): the snapshot is stamped in the LADD `#` stamp and kept local-only
   (docs/BACKUP.md).

The database, report and snapshot are 0640 `root:READ_GROUP`, plus a read ACL for each `READ_USERS` account.
The real flag values live only in `/etc/ctdc-sniwatch/sniwatch.conf`.

## Limits

* It sees only traffic that uses this box as its exit node.
* A connection that offers ECH hides its real name. The row then carries the outer name and `ech = 1`.
* The certificate is fetched by the box, not by the device. A CDN can serve a different certificate to another
  location.

## Operate

    sudo bash config/sni-watch/apply.sh init-conf --group G --users A --ranges NET,NET --suffixes D,D --brand T --org NAME
    sudo bash config/sni-watch/apply.sh install
    sudo bash config/sni-watch/apply.sh enable
    sudo bash config/sni-watch/apply.sh status
    sudo bash config/sni-watch/apply.sh remove [--purge]

Needs `wireshark-cli` (dumpcap and tshark) and `setfacl`.
