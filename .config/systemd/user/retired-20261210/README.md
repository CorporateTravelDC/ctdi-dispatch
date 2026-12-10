# Retired 2026-12-10: the standing demo stack (user units)

Operator decision 2026-12-10: the demo is off by default; the standing demo stack is retired. Nothing here is
installed or run; systemd does not read this subdirectory, and the files carry a `.retired` suffix as well.
Indexed in `docs/RETIRED.md`.

| File | What it was | Why retired |
|---|---|---|
| `corporatetraveldc-demo-source-refresh.{service,timer}.retired` | Nightly 03:17 UTC `scrub-demo-source.py --refresh` into the demo instance | No standing demo; the scrubber is run by hand for a one-off demo |
| `corporatetraveldc-demo-archive.{service,timer}.retired` | Daily 05:20 UTC off-box archive of `demo_snapshots` (`scripts/backup/demo_archive.py`, 2026-12-08) | Recorder retired, nothing to archive |
| `corporatetraveldc-second-brain-demo-archiver-daily.timer.retired` | Timer for the daily demo-archiver ingest Quadlet | Archiver retired |
| `corporatetraveldc-demo-portals-boot.service.retired` | Started the two demo portals after the boot rollout | Portals retired |
| `corporatetraveldc-client-demo-webdev-expiry@.{service,timer}.retired` | Per-client preview webdev-credential expiry template | Client demos retired |

Rebuild spec: `scripts/retired-20261210/README.md`.
