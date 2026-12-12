# Uplink meter: traffic to watched domains through the exit node

**Added 2026-12-12 (operator).** This measures how much each device sends to, and receives from, a watched
company's addresses. It counts traffic that leaves through this box as the Tailscale exit node.

## Why

The operator's Uber driver export (2026-12-12) shows the Record My Ride machinery running on every driving day:
- recording validation;
- an audio recording state machine;
- an audio upload worker.

That activity runs at about 130–250 events per online hour, some of it while offline. Yet phone recording is not set
up, and the microphone permission is denied. The export has no outcome field, so it cannot show whether anything was
uploaded. The network can: an audio upload is a burst of upload volume, roughly 1 MB per recorded minute.

## How it works

The meter runs as root every minute, from `corporatetraveldc-uplink-meter.timer`.

1. **Resolve.** `meter.py --tick` reads the lines Pi-hole's query log (`/var/log/pihole/pihole.log`) gained since the
   last minute.
   - It adds every address answered for a domain in `watch-domains.txt` to the nft sets `watch4` and `watch6`.
   - Addresses reached through a CNAME from a watched domain count too.
   - Entries time out after 2 h and are refreshed whenever the address is answered again.
   - The log is used because this Pi-hole build has `no-nftset` (`pihole-FTL -vv`).
2. **Count.** `uplink-meter.nft` keeps one byte/packet counter per client address in each direction (`up*`,
   `down*`).
   - It counts forwarded traffic to and from those addresses.
   - It hooks forward at filter + 50 (nft lists that as `security`), after every other forward filter on the box, so
     it counts only traffic that was let through.
   - It has no verdicts.
3. **Log.** Each minute's change per device is written to `/var/lib/ctdc-uplink-meter/<UTC day>.jsonl`.
   - Devices appear only as `dev-<10 hex>`: the DNS leak watch's keyed tag of the tailnet name. No name or address is
     written.
   - Files older than 120 days are deleted.

## Use

- `sudo config/uplink-meter/apply.sh --install` installs the meter. It:
  - copies the engine to `/usr/local/libexec/ctdc-uplink-meter` (root-owned);
  - loads the table and installs the units;
  - enables the timer;
  - can be rerun: a table that is already loaded keeps its counters.
- `--status` shows whether the table is loaded, the timer, the number of watched addresses, and the last tick.
- `--report [YYYY-MM-DD]` shows a UTC day. For each device it gives:
  - the MB sent and received, and MB per hour;
  - **UPLOAD BURSTS**: minutes with at least 256 KiB sent and more sent than received, with ET beside each.
- `--remove` stops the meter and removes the table, the units and the engine copy. The data is kept.
- Rerun `--install` after any change here lands.

## Limits

- It counts only traffic through the exit node. The phone on home Wi-Fi does not pass this box's forward path.
- An address the watched company shares with others, such as a CDN, is counted for any traffic to it while it sits
  in the set. A burst is a lead to check against trip times and the export's recording events. It does not prove
  what was sent.
- It starts counting at install: there is no backfill.

## Tests

`tests/scripts/test_uplink_meter.py` covers:
- answer parsing: CNAME chains, blocked answers, other domains;
- incremental log reading across rotation;
- counter deltas, including a table reload;
- tag-only rows;
- the burst report;
- the nft file: counting only, priority, and that it loads in an unprivileged network namespace.
