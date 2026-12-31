# App shape (2026-12-31)

Operator 2026-12-31: count the phone's traffic to one app's own addresses, alert on video-like uploads and telemetry
spikes, and cap upload speed to those addresses, with a switch.

## Why

On 2026-12-31 the Uber driver app got around name blocks with lookalike names. In the same second that
`cn-dc1.uber.com` was blocked, it asked for `cn-dc1.oojoovae.org`. It also used `cn-cloudflare.pidetupop.com`.
Both answer with addresses inside Uber's own registered ranges (ARIN: `NET-69-48-216-0-1` and
`NET-104-36-192-0-1`, organisation UT-33). Their parent domains give no answer. The same addresses also serve the
names the app needs, so an address block would stop the whole app, and a name block cannot keep up with new names.

## The parts

1. **The SDK canary** (`scripts/sdk_canary.py`, sections 5 and 6, dispatch account, every 2 minutes):
   * finds decoys: a name outside every family suffix whose addresses all sit in the family's registered ranges
     (from this unit's report, `FAMILY` and `RANGES` in the private conf, so the real ranges stay out of the
     tracked code) or in addresses the family's own names use. Each new
     decoy alerts once, priority 5, with email.
   * exports the learned addresses and decoys to `/var/lib/corporatetraveldc/app-shape-learned.json`.
   * reads this unit's report and alerts (priority 5, email, at most once an hour each) on a video-like upload and
     on a telemetry spike.
   * switch: `SDK_CANARY_DECOYS_ENABLED` (0 in the tracked code; the deployment turns it on).
2. **This unit** (`app_shape.py`, root, every 3 minutes): an nft table `inet ctdc_appshape` in the forward hook.
   It counts bytes up and down per phone-address pair, and with `CAP=yes` it drops upload packets above
   `CAP_KBYTES`/s (burst `CAP_BURST_KBYTES`) to those addresses. TCP and QUIC senders then slow to the cap.
   Downloads are never limited. It writes `/var/lib/ctdc-appshape/latest.json` (0640 root:READ_GROUP) and sends
   nothing itself.

## Limits

* Only traffic routed through this host is seen or capped: the box must be the phone's exit node (or gateway).
  On another network, with no exit node, nothing is counted.
* The cap cannot tell a decoy from a needed name: they share addresses. It slows every upload to the app's
  addresses. Normal app traffic (location, offers) is small; a video upload is not.
* The counters show volume and timing, not content (the traffic is encrypted).

## Commands (root)

    config/app-shape/apply.sh init-conf --family uber --clients <phone address> --ranges <ranges> --group corporatetraveldc --cap
    config/app-shape/apply.sh install
    config/app-shape/apply.sh enable
    config/app-shape/apply.sh cap off        # or on; the table follows at the next run
    config/app-shape/apply.sh status
    config/app-shape/apply.sh remove [--purge]
