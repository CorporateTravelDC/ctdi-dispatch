# Retired 2026-12-10: the standing demo stack (Quadlets)

Operator decision 2026-12-10: the demo is off by default; the standing demo stack is retired and the demo
websites/portals are not wanted. The Quadlets are kept here only as a rebuild spec, as `*.container.retired`
(and the drop-in directory as `*.container.d.retired`): Quadlet also reads subdirectories, so a file still named
`.container` would become a live unit again if this folder were ever copied into the live directory.

| File | What it was | Why retired |
|---|---|---|
| `corporatetraveldc-demo.container.retired` | Recorder (image `localhost/corporatetraveldc-demo:latest`), wrote production `demo_snapshots` every 300 s | Demo off by default |
| `corporatetraveldc-demo-api.container.retired` | Playback API, :8004, over the demo Postgres instance | Same |
| `corporatetraveldc-runner-demo.container.retired` | Runner PWA in `DEMO_MODE`, :8005, behind the public demo hostname | Same; the hostname answers 404 at the tunnel |
| `corporatetraveldc-pgsql-demo.container.retired` | The demo Postgres instance (volumes `corporatetraveldc-pgsql-demo-data`, `-sock`; 127.0.0.1:5433) | Same; a one-off demo stands it up by hand and removes its database afterwards |
| `corporatetraveldc-demo-portal-client.container.retired`, `corporatetraveldc-demo-portal-personal.container.retired` | Password-gated preview portals, :8088 / :8087 (`nginx:alpine`) | Portals not wanted |
| `corporatetraveldc-client-demo@.container.retired` | Per-client preview template (`nginx:alpine`) | Same |
| `corporatetraveldc-second-brain-demo-archiver-daily.container.retired` (+ `.container.d.retired/90-heavy-job-policy.conf`) | Daily ingest of promoted demo windows into the second brain; its heavy-job drop-in | Archiver retired; its `config/heavy-job-policy.json` member was removed |

Nothing replaces them. The scrubber (`scripts/scrub-demo-source.py`) stays live. How a one-off demo is stood
up from these files, and torn down: `scripts/retired-20261210/README.md`. The `nginx:alpine` image has no live
user after this retirement.
