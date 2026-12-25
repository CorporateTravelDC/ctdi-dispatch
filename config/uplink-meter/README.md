# Uplink meter: per-device traffic per SDK through the exit node

**Added 2026-12-12 (operator). Per SDK since 2026-12-24 (operator).** This measures how much each device sends to,
and receives from, each SDK: the owner of a destination, from `sdk-map.json`. It counts traffic that leaves through
this box as the Tailscale exit node. It is not specific to one company.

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

1. **Resolve.** `meter.py --tick` reads the lines that Pi-hole's query log (`/var/log/pihole/pihole.log`) gained
   since the last minute.
   - For each answer, it finds the SDK of the queried name in `sdk-map.json`: the entry with the longest suffix that
     matches. If the queried name is not in the map, the first mapped name in its CNAME chain gives the SDK.
   - It puts the address in ONE category set (see "Low and slow") and in the set `seen4`/`seen6`, which holds every
     address in any DNS answer.
   - Entries time out after 2 h. Each new answer refreshes the timeout: the tick destroys the element and adds it
     again in one nft transaction. (Measured 2026-12-24 with nft 1.1.6: a plain re-add does not refresh a timeout.)
   - The log is used because this Pi-hole build has `no-nftset` (`pihole-FTL -vv`).
2. **Count.** `uplink-meter.nft` keeps one byte/packet counter per client address in each direction for each
   category set, for `seen`, and for all destinations.
   - It counts forwarded traffic only.
   - It hooks forward at filter + 50 (nft lists that as `security`), after every other forward filter on the box, so
     it counts only traffic that was let through.
   - It has no verdicts.
3. **Log.** Each minute's change per device is written to `/var/lib/ctdc-uplink-meter/<UTC day>.jsonl`, with the
   device's DNS answers per SDK in that minute and the candidate SDKs for each category with bytes.
   - Devices appear only as `dev-<10 hex>`: the DNS leak watch's keyed tag of the device's identity. No name or
     address is written.
   - Files older than 120 days are deleted.

## Use

- `sudo config/uplink-meter/apply.sh --install` installs the meter. It:
  - checks `sdk-map.json` first (`meter.py --check-map`). A bad map installs nothing;
  - copies the engine and the map to `/usr/local/libexec/ctdc-uplink-meter` (root-owned), and removes the old
    `watch-domains*.txt` copies;
  - loads the table and installs the units;
  - enables the timer;
  - can be rerun: a table that is already loaded is reloaded in place (see "Low and slow").
- `--status` shows whether the table is loaded, the timer, the number of addresses in each set, the last tick, and a
  map error if the last tick had one.
- `--report [YYYY-MM-DD]` shows a UTC day, per device, per category and per SDK (see below).
- `--remove` stops the meter and removes the table, the units and the engine copy. The data is kept.
- Rerun `--install` after any change here lands, also after a change to `sdk-map.json`.

## Low and slow

**Added 2026-12-24 (operator).** An app can send a recording low and slow. For example, audio at 16–32 kbit/s is
120–240 KiB a minute, sent in chunks while the app is idle. No minute then reaches the 256 KiB burst bar. The app can
also send to a big shared service, so that its upload hides in that service's traffic. The meter does not block
anything and makes no new outbound request. It only counts and reports.

### Per SDK: the map

`sdk-map.json` lists SDKs. Each entry has these fields:

| field | what it is |
|---|---|
| `id` | a short name: lower-case letters, digits and `-` |
| `name` | what the SDK is |
| `owner` | the company that owns the destination |
| `category` | `first-party` (an app vendor's own domains), `shared-cloud`, `cover` (video and streaming), or any other word |
| `domains` | domain suffixes. A suffix matches itself and every subdomain. The longest match wins |
| `shared` | `true` for a big cloud or CDN that serves many owners |

- The shipped map is a short starter:
  - Uber's 5 suffixes as one first-party entry. They are now data, not the only target.
  - Big shared clouds and CDNs as `shared-cloud`, `shared: true`: Amazon (`amazonaws.com`, `cloudfront.net`),
    Google (`googleapis.com`, `gstatic.com`, `googleusercontent.com`), Akamai, Cloudflare, Fastly and Azure.
  - Video and streaming as `cover`: YouTube (`googlevideo.com`, `youtube.com`) and Netflix.
- The operator extends it. A suffix can be in one entry only, and an id can be used one time only.
- The per-app tool in the agentic repo ships a fuller map in the same JSON shape (`{"entries": [...]}`; a bare list
  of entries also loads, and other keys are ignored). Copy that file over `sdk-map.json`, then rerun `--install`.

### Per SDK: the counters

nft cannot keep one counter per SDK without one set per SDK. So the table has one address set per **category**, and
`meter.py` gives the bytes to SDKs:

| set | holds |
|---|---|
| `fp4`/`fp6` | first-party addresses |
| `cloud4`/`cloud6` | shared-cloud addresses |
| `cover4`/`cover6` | cover addresses |
| `other4`/`other6` | the addresses of every other category |
| `seen4`/`seen6` | every address in any DNS answer, in the map or not |
| `allup*`/`alldown*` | (counters only) every byte of each tailnet device to and from outside the tailnet |

- Each mapped address is in one category set only, so a byte never counts in two categories.
  - An address that a shared entry answered for goes in `cloud`.
  - An address from a CNAME chain through a shared entry also goes in `cloud`, but keeps the SDK of the queried name.
    For example, an Uber name that points to an Akamai edge counts as `cloud`, with Uber as its SDK.
  - A cover address stays in `cover`.
  - An address in two categories goes in the wider one: `cloud`, then `cover`, then `other`, then `fp`.
- **The attribution rule.** For each device, the meter keeps the SDKs that had addresses answered to that device in
  each category in the last 2 h. These are the "candidates". The 2 h is the set timeout. A phone keeps DNS answers in
  its own cache, so a flow can start long after its DNS answer.
  - One candidate in a category for that minute: the minute's bytes in that category go to that SDK.
  - No candidate, or more than one: the bytes go to "shared/ambiguous" for that category.
  - A query from a client that is not a tailnet device counts as a candidate for every device.
- **No hostname.** All destinations minus `seen`: bytes to addresses that no DNS answer gave. That is a hard-coded
  address, a flow that outlived its 2 h entry, or DNS that went around Pi-hole.
- **Names not in the map.** `seen` minus the categories: bytes to addresses that DNS gave for names that the map does
  not list.

### The report

For each device:
- **All destinations**: the bytes sent and received.
- **Share of upload to shared clouds**: the `cloud` upload as a share of all upload.
- **No-hostname upload**: the bytes sent to addresses never seen in a DNS answer, and their share of all upload.
- **COVER TRAFFIC**: a note for a UTC hour with heavy downloads from the cover category (at least 20 MiB;
  `UPLINK_METER_COVER_HOUR_BYTES`), when the upload to shared clouds plus unattributed destinations (names not in the
  map and no hostname) in that hour rises:
  - to at least 1 MiB (`UPLINK_METER_COVER_RISE_BYTES`),
  - and to at least 2 times the median of the device's other hours of that day.
- Then a block for each **category** (first-party, shared-cloud, cover, other-known, names not in the map, no
  hostname) and each **SDK** (with its DNS answers for the day, and "shared/ambiguous" for each category), with:
  - the bytes sent and received, and MB per hour;
  - **UPLOAD BURST**: a minute with at least 256 KiB sent and more sent than received;
  - **upload minutes per hour**: the minutes in each hour with any upload. A steady trickle shows as many small
    minutes;
  - **SUSTAINED UPLOAD**: a UTC hour with at least 2 MiB sent and more sent than received. Set a different bar with
    `UPLINK_METER_SUSTAINED_HOUR_BYTES` (bytes). 2 MiB in an hour is an average of about 4.7 kbit/s;
  - **SUSTAINED RUN**: 2 or more flagged hours in a row in the same UTC day;
  - **day ratio**: sent/received for the day. A ratio above 1 means more was sent than received.
- A line lists the SDKs with DNS answers but no bytes.

Each time shows UTC with ET beside it (the system zone database, `America/New_York`). Devices show only as
`dev-<tag>`. A row from before 2026-12-24 (the Uber-only watch list) shows as first-party bytes of the SDK
`legacy-watch-list`.

### The table reload

The table file loads in place, in one transaction:
1. The first block declares the table, the sets and the base chain. An existing set keeps its elements and counters.
2. The flush empties only the chain.
3. The destroy lines remove the 2026-12-12 sets (`watch*`, `up*`, `down*`). No rule uses them after the flush.
4. The second block adds the rules again (24 rules).

So `--install` updates a loaded table, never doubles a rule, and keeps the counters of the sets it keeps. The old
sets' counters stop at the install. Their minutes are already in the day files.

### The stock phone

A stock phone gives no per-app network data to this box. The box sees only the device, the destination address and
the DNS name that gave the address. So the meter counts **per device and per SDK**, not per app. Two apps that use
the same SDK or the same shared cloud look the same here. The per-app view needs the phone's own data. The separate
tool in the agentic repo does that.

### The controlled 24-hour test

1. Run `--install` and confirm with `--status` that the table and the timer run.
2. On the phone, close the app. Set **Record My Ride** to off. Deny the microphone and the camera to the app.
3. Keep the phone on the exit node (not home Wi-Fi) for 24 hours, and do not open the app. Do not stream video for
   the first 12 hours. Stream video for at least 1 hour in the second 12 hours, so the cover check has data.
4. Run `--report <UTC day>` for each UTC day that the test touches.
5. Read these lines:
   - the SUSTAINED lines and the upload minutes for each SDK, mainly first-party and shared/ambiguous;
   - the share of upload to shared clouds;
   - the no-hostname upload;
   - any COVER TRAFFIC note.
6. Use these rules to read them:
   - With the app idle and recording off, a sustained hour or run for an SDK is a lead to check.
   - Many upload minutes in an hour with small totals is the trickle shape.
   - Upload to shared clouds or to no hostname that rises in the video hour, and not in the quiet hours, is a lead.
7. Compare each lead with the export's recording events for the same hours.

## Limits

- It counts only traffic through the exit node. The phone on home Wi-Fi does not pass this box's forward path.
- **Shared addresses.** One address of a shared cloud or CDN serves many services and many owners. The box cannot
  split the bytes to that address by owner. Bytes in a category go to an SDK only when one SDK is the only
  candidate. All other bytes stay "shared/ambiguous".
- **Candidates are not proof.** A single candidate means that only one mapped SDK had addresses in that category for
  the device in the last 2 h. An unmapped service on the same address can also carry bytes.
- **Per SDK, not per app.** The box cannot see which app opened a flow.
- **DNS log order.** The parser reads the log line by line. It links an answer to the last query line before it.
  Lines of two queries that mix can link an answer to the wrong query.
- **Timeouts.** An address leaves its set 2 h after its last answer. A longer flow then counts as no hostname. So the
  no-hostname figure is an upper bound.
- **DNS around Pi-hole.** A device that uses encrypted DNS that the box does not block shows its traffic as no
  hostname.
- It starts to count at install: there is no backfill. The per-category, seen and all-destinations counters start at
  the 2026-12-24 install.
- A sustained run ends at the end of the UTC day. A run across midnight shows as one run in each day's report.
- All destinations counts only tailnet addresses (`100.64.0.0/10`, `fd7a:115c:a1e0::/48`), and never traffic
  between two tailnet addresses.
- A lead is a lead to check against trip times and the export's events. It does not prove what was sent.

## Tests

`tests/scripts/test_uplink_meter.py` covers:
- the map: the parser, errors, the shipped starter, the longest-suffix match and the shared flag;
- DNS answers: CNAME chains, blocked answers, unmapped names, the category of each address;
- the nft batch: one category set per address, the widest category, the timeout refresh, and one transaction that
  loads in an unprivileged network namespace;
- candidates per device, the `*` client, and their expiry;
- incremental log reads across rotation, counter deltas, a table reload, and tag-only rows;
- the attribution rule (one candidate, more than one, none);
- no-hostname and unmapped-name bytes;
- the report: bursts, sustained hours and runs per category and per SDK, upload minutes, the day ratio, the share to
  shared clouds, cover traffic notes, and old rows;
- the nft file: counts only, priority, the sets and the 24 rules, and that it loads in place over the 2026-12-12
  table with no doubled rule, no old set and no lost element;
- `apply.sh`: the map check before install, the copy, and greps that cannot end the script.
