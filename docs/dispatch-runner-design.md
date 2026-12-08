# dispatch-runner — Design & Reference

Verified against HEAD 2c3f81b and live state on 2026-10-06 18:25Z / 14:25 ET
(`src/runner/main.py`, 2,883 lines; `src/runner/frontend/`; the two runner
Quadlets; nginx and cloudflared config). Rechecked 2026-10-15 01:40Z against
1491bf5a ~~(`main.py` now 2,915 lines, still 30 route decorators)~~ (corrected 2026-10-25, superseded: at
5f7fca01 `main.py` is 3,647 lines with 33 route decorators): both instances
up, `:8005/healthz` 200, `/manifest.webmanifest` and `/sw.js` 200 on :8001;
corrections marked inline.

## Overview

dispatch-runner is the operator dashboard: a FastAPI backend (container port
8001) serving a React/Vite SPA plus runner-specific API routes, and proxying
the dispatch web API.

**Two instances of the same image run:**

| Instance | Unit | Host port | Exposure |
|---|---|---|---|
| Live ops dashboard | `corporatetraveldc-runner.service` | 8001 on 127.0.0.1 and 100.x.x.x | **Tailnet-only**: `http://100.x.x.x:8001` or `https://corporatetraveldc-dispatch.tailxxxxxxx.ts.net` (nginx 443 → :8001). No public hostname. `DISPATCH_BASE_URL=http://100.x.x.x:8000`. |
| Public demo | `corporatetraveldc-runner-demo.service` | 8005 → 8001 on 127.0.0.1 and 100.x.x.x | `https://dispatch-runner.example.com` (tunnel → nginx → :8005) returns 200 (unverified 2026-10-25: the public edge was not probed; the tunnel ingress to nginx :80 and the vhost's proxy to 127.0.0.1:8005 are in the live config); `:8005/healthz` 200 (unverified 2026-10-25: port 8005 was not probed in this pass; the unit has been active since 2026-10-25 08:39:31Z). `DEMO_MODE=true` in the Quadlet; `DEMO_SESSION_SECRET` from `/etc/corporatetraveldc/demo-secrets.env`. Reads the demo API (`DISPATCH_BASE_URL=http://100.x.x.x:8004`), ~~whose data file has not been refreshed since 2026-08-14 14:21Z~~ (corrected 2026-10-25: which serves the separate demo Postgres instance; `corporatetraveldc-demo-source-refresh` scrubs and promotes production data at least 24 h old into it daily at 03:17 UTC -- the 2026-10-26 03:35:57Z run promoted 1,130 snapshots and 40 briefs, new window_end 2026-10-25 03:15:44Z). Its nginx vhost exists only on the host. |

**Trust model.** `_is_trusted()` is purely IP-based: ~~client IP from
`CF-Connecting-IP` exclusively when present,~~ (corrected 2026-10-15; not true
when written either: since the 2026-08-25 fix `CF-Connecting-IP` is honoured
only when `Host` is in `_CLOUDFLARE_FRONTED_HOSTNAMES`, today just
`dispatch-runner.example.com`, ~~`main.py:357`~~ (corrected 2026-10-25: `main.py:369`); on any other host the
header is ignored) client IP from `CF-Connecting-IP` on the Cloudflare-fronted
host, else the socket peer / first `X-Forwarded-For` hop; trusted nets are Tailscale CGNAT `100.64.0.0/10`,
loopback and RFC1918 (`_TRUSTED_NETS`, ~~`main.py:188`~~ (corrected 2026-10-25: `main.py:200`)). It never reads
`X-CTDI-Public`, and no Cloudflare Access policy fronts the demo hostname (unverified 2026-10-25: Cloudflare
Access is edge configuration, not readable from the box).
App-layer gates regardless of `DEMO_MODE`: `PUT /api/v1/config` (404
untrusted), `GET /api/v1/frontend-config` (untrusted callers get a
placeholder coordinate and empty widget key), `GET`/`DELETE /api/chat/history`
(404 untrusted). ~~`proxy_dispatch()`'s `DEMO_MODE` + session-cookie check is
the only hostname-wide gate, and it is active on the demo instance.~~
(corrected 2026-10-15: since 2026-10-13 (127a2f76, 03:38Z) the hostname-wide
gate is the `demo_gate` middleware, ~~`main.py:415`~~ (corrected 2026-10-25: `main.py:427`), which fronts every `/api/*`
route and `/healthz` for untrusted visitors on the demo instance (open with no
login: `/healthz`, `/api/whoami`, `/api/demo/status`, POST `/api/demo/login`;
~~`main.py:410`~~ (corrected 2026-10-25: `_DEMO_OPEN_PATHS`, `main.py:422`)); see "Demo gate" at the
end. `proxy_dispatch()`'s own check still runs behind it.)

**Retired:** `ops.example.com` (2026-08-02) — hard-404 by
hostname via `_RETIRED_HOSTNAMES` (~~`main.py:349`~~ (corrected 2026-10-25: `main.py:361`)); no vhost, no ingress.

## Stack

| Layer | Choice |
|---|---|
| Frontend | Vite + React SPA; multi-stage build (`node:20-alpine` builder → `python:3.13-slim` runtime, no Node in the final image) |
| PWA | `vite-plugin-pwa`: `/manifest.webmanifest` and `/sw.js` both return 200 — the dashboard is installable |
| Maps | Leaflet. ~~Two ADS-B modes (`App.jsx`): **GLOBE** embeds `globe.airplanes.live` in an iframe (third-party, in the browser); **TACTICAL** draws airspace/TFRs plus traffic from `/api/adsb/live`, which is local-receiver-only. The UI labels still say "airplanes.live" for tactical traffic.~~ (2026-10-24: one aircraft map, `components/aircraftMap/`, no iframe and no GLOBE/TACTICAL toggle; local receiver + SWIM merged by `/api/map/aircraft`, tar1090 altitude colours, source shown by outline. Vessels, trains and drones share `components/mapKit/`; the MarineTraffic embed is gone (external link for the selected vessel only). OSM tiles through `mapTiles.js` with `referrerPolicy: strict-origin`, because OSM blocks Referer-less tile requests and the public domain sends `Referrer-Policy: no-referrer`. `docs/MAP.md`.) |
| Realtime | FastAPI SSE (`/api/stream`, `SSE_INTERVAL_SEC=30`) + ntfy stream proxy |
| Backend | FastAPI/uvicorn on 8001 |
| Chat | llama.cpp via `common.llama_pool` (`http://{llama_pool.HOST}:{port}/v1/chat/completions`); model string `OLLAMA_CHAT_MODEL` (default `corporatetraveldc-pi5-chat:latest`) is only a persona key. Contract: `docs/DISPATCH_PANEL_PARITY.md`. |
| Container | `Containerfile.runner`; Quadlets `.config/containers/systemd/corporatetraveldc-runner{,-demo}.container` |

## Auth model

1. **Trusted-origin check** (`_is_trusted()`, above). The `tailscale_gate`
   middleware (~~`main.py:382`~~ (corrected 2026-10-25: `main.py:394`)) returns 404 (not 403) to an untrusted origin on
   the admin proxy prefix and on any non-GET to `/api/dispatch/api/v1/*`.
2. **Demo gate** (demo instance): `DEMO_MODE=true` + untrusted origin ⇒ the
   `ctdc_demo_session` cookie is required (since 2026-10-13 (127a2f76, 03:38Z) for every `/api/*`
   read except the open paths, 401 without it; writes and `/api/ask` 403 even
   with it; `demo_gate`, ~~`main.py:415`~~ (corrected 2026-10-25: `main.py:427`)) — HMAC-SHA256 keyed with
   `DEMO_SESSION_SECRET`, minted by `POST /api/demo/login` (password checked
   by the demo backend; cookie `httponly`, `secure`, `samesite=lax`, default
   8 h). Signals are sanitized server-side.
3. **Tier-1 token injection**: for `_TIER1_PATHS` (~~`main.py:1803`~~ ~~`main.py:1835` as of 2026-10-15; 5 paths:
   `tfr-enriched`, `radio`, `cui/status`, `watchlist`, `watchlist/history`~~ (corrected 2026-10-25: `main.py:2541`,
   10 paths -- those five plus `swim/positions`, `swim/scope`, `swim/last-leg`, `swim/resolve` and
   `swim/aggregator`, added 2026-10-24 for the map))
   the proxy injects the runner's cert-tier `RUNNER_ENRICHED_TOKEN`
   unconditionally; for `_TIER1_PATHS_TRUSTED_ORIGIN_ONLY` (~~`main.py:1833`~~ ~~`main.py:1865`~~ (corrected 2026-10-25: `main.py:2587`);
   4 paths: `knowledge-graph/html`, `knowledge-graph/meta`, `vault/file`,
   `osint/scopes`) only for trusted origins. A client `Authorization` header
   always wins. Watchlist **reads** are injected on purpose (Ops sees the real
   watchlist read-only); mutations are blocked by `tailscale_gate` before the
   proxy runs. Note `cui/status` is Tier 2 on the web API, so the injected
   Tier-1 token does not satisfy it. Authoritative list:
   `docs/auth-token-proxy-pattern.md` ~~§4~~ (corrected 2026-10-25: section "The two allowlists"; that doc has no
   numbered §4).

## Backend API routes (~~30 decorators, 32 method+path pairs~~ corrected 2026-10-25: 33 decorators, 35 method+path pairs)

| Method | Path | Description |
|---|---|---|
| GET | `/healthz` | `{"status":"ok","service":"dispatch-runner","version":"1.1"}` |
| GET | `/api/whoami` | Caller trust/identity |
| POST | `/api/demo/login` | Demo password → session cookie (404 unless `DEMO_MODE`) |
| GET | `/api/demo/status` | ~~`{demo_mode, authenticated, trusted_origin}`~~ (corrected 2026-10-25: `{demo_mode, authenticated}`; on the demo instance a trusted caller or a valid session also gets `trusted_origin`, and a valid session also `label`, `window_days`, `speed` -- `main.py:518-537`; live :8001 2026-10-26 04:29Z and 14:35Z returned `{"demo_mode":false,"authenticated":true}`) |
| GET | `/api/demo/webhook-log` | Demo webhook activity log |
| GET | `/api/adsb/local` | UltraFeeder `aircraft.json` |
| GET | `/api/adsb/live` | Local receiver only (the airplanes.live proxy was removed 2026-08-27) |
| GET | `/api/map/aircraft` | (added 2026-10-24) Local receiver + SWIM merged for a bbox (`south/west/north/east`, `max_age_s`); `src` per aircraft = `matched` / `local` / `swim`, `conflict` flag; `swim_available: false` ~~when dispatch-web is unreachable~~ (corrected 2026-10-25: whenever the SWIM query fails, answers non-200 or takes longer than 5 s, `main.py:866-880`). SWIM comes from `/api/v1/swim/positions` with the Tier-1 token (`_TIER1_PATHS`) |
| GET | `/api/map/scope` | (added 2026-10-24) Receiver circle + SWIM storage area (`geo_filter.storage_scope()`), their union as `bounds`, `tar1090_url`. Real receiver centre, SWIM centre and `tar1090_url` for trusted callers only; untrusted get the `/api/v1/frontend-config` placeholder |
| GET | `/api/map/focus` | (added 2026-10-24) ~~`?ident=<hex or callsign>`: the live aircraft, else the most recent SWIM leg within 24 h (`/api/v1/swim/last-leg`), else 404~~ (corrected 2026-10-25: `?ident=` hex, callsign in IATA or ICAO form, registration or serial. Order: the receiver + SWIM snapshot; then `/api/v1/swim/resolve` (codeshare callsign, registry hex) and the snapshot again; then the airplanes.live fallback through `/api/v1/swim/aggregator`; then the most recent SWIM leg within 24 h (`/api/v1/swim/last-leg`); else 404. The demo instance stops after the snapshot -- `main.py:1068-1145`) |
| GET | `/api/vdl2/messages` · `/api/acars/messages` · `/api/hfdl/messages` | Decoded message feeds ~~(acarshub; HFDL hardware pending)~~ (corrected 2026-10-25: not from acarshub -- the local step, `_acarshub_messages`, always raises because acarshub serves its data over WebSocket only, so the messages come from the ACARS Drama Jumpseat REST API, then airframes.io; there is no local HFDL decoder -- `main.py:1544-1700`) |
| GET | `/api/ais/vessels` | AIS vessels (hardware pending; AISHub/Kpler sources) |
| GET | `/api/utm/drones` | Remote-ID / UAS view (receiver disabled pending hardware) |
| POST | `/api/ask` | Dispatch Drawer chat (SSE); 2026-10-18: 404 unless `_is_trusted` (tailnet/LAN), same gate as `/api/chat/history`. 2026-11-29 (Ask P1/P2/P4): routed (`common/ask_intents.py`): only the named topics are fetched, a flight number gets FDPS plan, SWIM last position, assignments and (on request) the watch ETA, with no tail or hex and a withheld flight reading like a miss; facts are sent before the model text; `ASK_FIRST_TOKEN_S` fallback; `/model` takes the chat and hot personas only; a watch request ends with a proposal the drawer confirms with the operator's own admin token |
| GET | `/api/ask/capabilities` | 2026-11-29: what Ask offers this caller (topics, models, history scope, watch proposal); trust-gated. 2026-12-03 (Ask P3): also the answer-card kinds (`cards`); the stream sends a `card` event for a flight. Full reference: [ASK.md](ASK.md) |
| GET / DELETE | `/api/chat/history` | Chat history (trust-gated); 2026-11-29: per drawer session (`?session=<uuid>`, `pg_schema/0094_chat_session.sql`); a flight number is stored as `[flight]` and a flight answer is not stored |
| GET / POST / DELETE | `/api/dispatch/{path}` | Proxy → dispatch web API |
| GET | `/api/stream` | SSE: CPS + TFR count + feed health, 30 s |
| GET | `/api/ntfy/stream` | ntfy stream proxy |
| GET | `/api/v1/frontend-config` | Coordinates and widget config for the SPA |
| GET / PUT | `/api/v1/config` | Operator UI config (PUT trust-gated) |
| GET | `/api/rss` | Merged catalog + user feeds (`?category=`, `?limit=` default 200, max 500) |
| GET / POST | `/api/rss/categories` | List / create categories |
| GET | `/api/rss/custom` | Server-side fetch of an arbitrary feed URL |
| POST | `/api/rss/resolve-source` | Resolve a site/channel URL to its feed |
| GET / POST | `/api/rss/user-feeds` | List / add user feeds |
| DELETE | `/api/rss/user-feeds/{feed_id}` | Remove a user feed |
| GET | `/{full_path:path}` | SPA catch-all |

## Intel Feed — RSS/Atom

Catalog `src/shared/rss_catalog.py` (shared with the second-brain RSS poller):
11 built-in categories, 32 feeds (`_RSS_CATALOG`, static count) —
`corporate_intel`, `marketing_intel`, `travel_trends`, `dc_area`, `aviation`,
`advanced_air_mobility`, `gig_economy`, `concierge_luxury_travel`,
`trains_yachts`, `executive_protection`, `osint_cybersecurity_video`, `autonomy_tech_capital` (the last two
via the local RSS-Bridge at `100.x.x.x:3001`) — plus `__custom__` and
user categories. User feeds persist at
`/var/lib/corporatetraveldc/user_rss_feeds.json`, categories at
`user_rss_categories.json`. RSS 2.0 + Atom; dates normalised to ISO 8601; per
feed 100 items pre-merge (`_parse_rss`); enclosure audio/video → `audio_url`.
In-memory cache per feed URL, `_RSS_TTL = 900` s, process-scoped.

## Frontend views (`src/runner/frontend/src/App.jsx`)

| Route | View |
|---|---|
| `/` | Overview — CPS, weather, TFR, feed health, local ADS-B count |
| `/map` | ~~ADS-B map (GLOBE / TACTICAL, above)~~ (2026-10-24: the one aircraft map — receiver + SWIM, altitude fill, source outline, conflict ring, trails, sortable list, click-to-focus from list / watchlist / search, current or last leg, "Open full receiver map" to tar1090 with `?icao=<hex>` when `TAR1090_URL` is set; `docs/MAP.md`) |
| `/trains` | ~~NEC trains with watchlist highlighting~~ (2026-10-24: a real Leaflet map plus the roster list; marker fill = delay state, trails per train, heading and position age from the feed when the writer passes `heading` / `position_updated`, otherwise derived from successive positions) |
| `/ais` | AIS map (2026-10-24: Leaflet only; the MarineTraffic embed is gone, an external MarineTraffic link remains for the selected vessel) |
| `/utm` | UAS / Remote-ID map (2026-10-24: same list / trails / legend / focus pattern via `mapKit/`) |
| `/status` | Feed freshness / errors |
| `/wx` | Meteorology |
| `/tfr`, `/signals` | Signals view (TFRs, NWS alerts) |
| `/brief` | Ops brief / weekly / EP |
| `/feed` | ntfy stream |
| `/intel` | RSS/Atom feeds |
| `/events` | Event intelligence |
| `/graph` | Knowledge graph (Tier-1 data, trusted origins only) |
| `/admin` | Admin panel, rendered only when the client is tailnet-verified |

## Key env vars

| Var | Code default | Live (runner Quadlet / dispatch.env) |
|---|---|---|
| `DISPATCH_BASE_URL` | `http://127.0.0.1:8000` | `http://100.x.x.x:8000` (demo: `:8004`) |
| `ULTRAFEEDER_URL` | `http://127.0.0.1:8080/data/aircraft.json` | `http://100.x.x.x:8080/data/aircraft.json` |
| `ACARSHUB_URL` | `http://127.0.0.1:9081` | `http://100.x.x.x:8092` |
| `NTFY_URL` | `http://host.containers.internal:2586` | same (dispatch.env) (unverified 2026-10-25: the live value was not read; the key is in dispatch.env, and the tracked `config/dispatch.env:41` carries the default) |
| `AIS_CATCHER_URL` | `http://127.0.0.1:8110` | unset (hardware pending) |
| `LLAMA_BASE_URL` (fallback `OLLAMA_BASE_URL`) | `""` | `http://100.x.x.x:8093` (unverified 2026-10-25: the live value was not read; the key is in dispatch.env, and the llama server listens only on 100.x.x.x:8093) |
| `OLLAMA_CHAT_MODEL` | `corporatetraveldc-pi5-chat:latest` | ~~default~~ (corrected 2026-10-25: set in dispatch.env, live value not read; the tracked `config/dispatch.env:129` has `corporatetraveldc-pi5-chat`, the same `chat` persona) |
| `OPENWEBUI_URL` / `OPENWEBUI_API_KEY` | `""` | read but unused by the chat path |
| `DEMO_MODE` / `DEMO_SESSION_SECRET` / `DEMO_SANITIZE_SALT` | `false` / `""` / derived | ~~demo instance only~~ (corrected 2026-10-25: `DEMO_MODE=true` on the demo instance only; `DEMO_SESSION_SECRET` reaches both runners, the live one through `svc/runner.env` and the demo one through `demo-secrets.env`; `DEMO_SANITIZE_SALT` is set on neither, so it is derived) |
| `RUNNER_ENRICHED_TOKEN` | `""` | cert-tier proxy token (scoped `svc/runner.env`) |
| `SSE_INTERVAL_SEC` | 30 | 30 |
| `TAR1090_URL` (added 2026-10-24) | `""` (no link) | the local tar1090 UI behind the map's "Open full receiver map" link; returned by `/api/map/scope` to trusted callers only because it names a box-local address; `config/dispatch.env.example` carries it empty |

## Build / deploy

```bash
scripts/sign-manifest.sh                 # operator; sign before build
bash build-images.sh runner
systemctl --user restart corporatetraveldc-runner corporatetraveldc-runner-demo
```

(corrected 2026-10-25: ~~`bash build-images.sh runner`~~ builds more than the runner -- `build-images.sh` takes no
target argument and rebuilds six images, web, poller, pusher, ingest, amtrak-tracker and runner
(`build-images.sh:53,76`), so the word `runner` has no effect.)

Quadlet resources: `Memory=1536m`, swap = memory, `CPUWeight=100`,
`CPUQuota=300%`, `Slice=production.slice`, ~~`After=corporatetraveldc-web.service`~~ (corrected 2026-10-25: the
live runner has `After=` and `Wants=corporatetraveldc-web.service`; the demo runner is ordered after
`corporatetraveldc-demo-api` and `corporatetraveldc-pgsql-demo` instead);
no `WantedBy=` — startup is owned by `corporatetraveldc-stack-boot-stagger`.
The runner does not run the signed-manifest check at start (its `CMD` is
`uvicorn main:app`); the integrity sweep covers it.

## Deferred / future

- HFDL overlay once the HFDL dongle is acquired
- AIS and Remote-ID local receive (`ais`, `ais-watcher`, `utm-watcher` ship `.disabled`)
- ~~Replace the GLOBE mode's third-party iframe with a local view, if fully-local display is required~~ (done 2026-10-24: the iframe is gone, `docs/MAP.md`)
- ~~Fix the chat context shape mismatch (`docs/DISPATCH_PANEL_PARITY.md` §2)~~ (done 2026-10-18 in relay L1, `20146fae`, held by `tests/runner/test_ask_context_shapes.py`; re-checked 2026-11-29)
- Persistent RSS cache on disk

---

---

## Superseded (kept for the record)

Text removed or replaced by the 2026-10-06 verification pass against the live system, kept in its original wording for the chronological record. It is **not** current. The evidence for each correction is in `docs/docs-refresh-2026-10-06/CHANGES-core.md`.


### dispatch-runner — Design & Reference

~~**Rewritten 2026-08-11 against `src/runner/main.py` (2,876 lines as of 2026-09-03), the live Quadlets, and nginx/cloudflared config.** Supersedes the v2.0 (2026-06-14) design doc, which predated the ops-hostname retirement, demo mode, the AIS/ACARS views, and roughly half the current API surface. (The frontend has also grown views this doc's table predates — UtmMapView, GraphView (knowledge graph), EventIntelView, and the DispatchDrawer chat — see `src/runner/frontend/src/App.jsx` for the live route set.)~~


### dispatch-runner — Design & Reference › Overview

~~dispatch-runner is the operator dashboard for [operator LLC] dispatch operations: a FastAPI backend (port 8001) serving a React/Vite SPA plus runner-specific API routes, proxying the dispatch web API.~~

~~**Two instances of the same image run simultaneously:**~~

| ~~Instance~~ | ~~Unit~~ | ~~Port~~ | ~~Exposure~~ |
|---|---|---|---|
| ~~Live ops dashboard~~ | ~~`corporatetraveldc-runner.service`~~ | ~~8001 (127.0.0.1 + 100.x.x.x)~~ | ~~**Tailnet-only**: `http://100.x.x.x:8001` or `https://corporatetraveldc-dispatch.tailxxxxxxx.ts.net` (nginx 443 vhost → :8001). No public hostname.~~ |
| ~~Public demo (playback)~~ | ~~`corporatetraveldc-runner-demo.service`~~ | ~~8005→8001~~ | ~~**Public hostname, LIVE since 2026-08-24 ~14:52**: `https://dispatch-runner.example.com` (CF tunnel → nginx → :8005) serves 200. The 2026-08-15→08-24 crash loop (`sqlite3.OperationalError` from the 08-14 F6 mount removal) was fixed by commit `0a7f643` — a dedicated `/var/lib/corporatetraveldc-demo` host dir is mounted at the container-internal state path, isolated from production (`NRestarts=0`, stable — re-verified 2026-09-03). **The open `DEMO_MODE` MEDIUM is closed**: the Quadlet now sets `Environment=DEMO_MODE=true` + `DEMO_SESSION_SECRET` explicitly, so the DEMO_MODE-dependent gates (password sessions via `src/demo/profiles.py`, signal sanitization, ntfy suppression) are **armed**. Reads the demo API (:8004) instead of live feeds~~ |

~~**Historical (accurate 2026-08-15 → 2026-08-24 morning, superseded by the fix above):** the crash-loop-era detection guidance — a climbing `NRestarts`, `curl 127.0.0.1:8005` connection-refused, and not trusting a single `podman ps` snapshot — remains good general technique for any `Restart=`-carrying unit, but no longer describes this one.~~

~~**Mechanism note (verified 2026-08-20; updated 2026-08-24):** `_is_trusted()` is purely IP-based — it never checks `X-CTDI-Public`, and **no Cloudflare Access policy fronts `dispatch-runner.example.com`** — don't assume a defense there that doesn't exist. As of the two 2026-08-24 commits (`0a7f643`, `2bb7fbf`) several individual endpoints are now `_is_trusted`-gated at the app layer regardless of `DEMO_MODE`: `PUT /api/v1/config` (404 untrusted), `GET /api/v1/frontend-config` (untrusted callers get a placeholder coordinate + empty widget key), and `GET`/`DELETE /api/chat/history` (404 untrusted — previously readable *and destructively clearable* with no credential). `proxy_dispatch()`'s `DEMO_MODE`+session-cookie check remains the only *hostname-wide* gate — and it is **active** on the demo instance now that its Quadlet sets `DEMO_MODE=true` (updated 2026-09-03; the live runner instance still never sets it).~~

~~**Retired:** `ops.example.com` (2026-08-02) — hard-404'd by hostname in `_RETIRED_HOSTNAMES` (`src/runner/main.py`), no nginx vhost, no tunnel ingress. Do not resurrect; the retirement was part of the XFF-spoofing fix.~~


### dispatch-runner — Design & Reference › Stack

| ~~Layer~~ | ~~Choice~~ |
|---|---|
| ~~Frontend~~ | ~~Vite + React SPA (multi-stage build: Node builder → Python runtime, no Node in final image)~~ |
| ~~Maps~~ | ~~Leaflet + OSM dark basemap; airplanes.live iframe for globe mode~~ |
| ~~Realtime~~ | ~~FastAPI SSE (`/api/stream`, 30 s) + ntfy stream proxy~~ |
| ~~Backend~~ | ~~FastAPI/uvicorn, port 8001~~ |
| ~~Chat~~ | ~~Local llama.cpp chat tier since 2026-08-27 (via `OLLAMA_CHAT_MODEL`, default `corporatetraveldc-pi5-chat:latest` — a persona key in `src/common/personas.py`, not an Ollama model)~~ |
| ~~Container~~ | ~~`Containerfile.runner`; Quadlet in `.config/containers/systemd/`~~ |


### dispatch-runner — Design & Reference › Auth model

1. ~~**Trusted-origin check** (`_is_trusted()`): client IP from `CF-Connecting-IP` exclusively when present (never falls through to loopback), else socket peer; trusted nets = Tailscale CGNAT `100.64.0.0/10`, loopback, RFC1918. Untrusted requests get 404 (not 403) on the admin proxy prefix (`/api/dispatch/admin`) and on any non-GET to `/api/dispatch/api/v1/*`.~~
2. ~~**Demo gate** (demo instance only): `DEMO_MODE=true` + untrusted origin ⇒ requires the `ctdc_demo_session` cookie — an HMAC-SHA256 token keyed with `DEMO_SESSION_SECRET`, minted by `POST /api/demo/login` (password proxied to the demo backend; cookie `httponly`, `secure`, `samesite=lax`, default 8 h). The token never reaches JS. Signals are sanitized server-side (`DEMO_SANITIZE_SALT`).~~
3. ~~**Tier-1 token injection**: for a small allowlist (`_TIER1_PATHS` — 5 paths since 2026-07-21, plus a second set, `_TIER1_PATHS_TRUSTED_ORIGIN_ONLY`, 4 paths injected only for trusted-origin callers) the proxy injects the runner's `cert`-tier service token (`RUNNER_ENRICHED_TOKEN`); a client-supplied `Authorization` header always wins. The authoritative path lists live in `docs/auth-token-proxy-pattern.md` §4 — cross-reference that rather than this doc.~~

> ~~⚠️ **Corrected 2026-08-23 — this bullet used to end "Watchlist reads are deliberately NOT injected — dispatch-web gates them itself." That is the pre-2026-07-21 design and is false against the running code.** `api/v1/watchlist` and `api/v1/watchlist/history` are both **in** `_TIER1_PATHS` (`src/runner/main.py:1508-1509`), i.e. the token is injected **unconditionally**, on purpose: the in-code rationale at `main.py:1498-1507` records the operator direction that the public Ops view should see the REAL watchlist read-only, because "without it every GET from the public hostname 403s at dispatch-web before the runner's own logic matters." Confirmed by reading the frozenset and the injection branch (`_dispatch_proxy_headers`, `elif RUNNER_ENRICHED_TOKEN and path in _TIER1_PATHS`). What is actually gated is **mutation**, not reads — `tailscale_gate`'s `is_v1_mutation` check rejects any non-GET `/api/v1/*` from an untrusted origin before the proxy runs at all.  **Live-code finding for the operator, not fixable from a docs pass:** `src/runner/main.py:1511-1513` still carries a stale `NOTE:` comment saying watchlist is "deliberately excluded from `_TIER1_PATHS`" and pointing at `_WATCHLIST_PATHS` / `_is_tailnet_request()` for "the actual gate" — three lines below the frozenset that includes it. Neither `_WATCHLIST_PATHS` nor `_is_tailnet_request` exists anywhere in the file (`grep -n _WATCHLIST_PATHS src/runner/main.py` → only that comment). This doc's old wording was almost certainly copied from that comment. The comment is what should be deleted; the code is correct.~~

**~~Backend API routes (verified 2026-08-11 — 31 method+path combos)~~** *(former heading)*


### dispatch-runner — Design & Reference › Backend API routes (verified 2026-08-11 — 31 method+path combos)

| ~~Method~~ | ~~Path~~ | ~~Description~~ |
|---|---|---|
| ~~GET~~ | ~~`/healthz`~~ | ~~Service health~~ |
| ~~GET~~ | ~~`/api/whoami`~~ | ~~Caller trust/identity info~~ |
| ~~POST~~ | ~~`/api/demo/login`~~ | ~~Demo password → session cookie (404 unless `DEMO_MODE`)~~ |
| ~~GET~~ | ~~`/api/demo/status`~~ | ~~`{demo_mode, authenticated, trusted_origin}`~~ |
| ~~GET~~ | ~~`/api/demo/webhook-log`~~ | ~~Demo webhook activity log~~ |
| ~~GET~~ | ~~`/api/adsb/local`~~ | ~~Proxy → UltraFeeder `aircraft.json`~~ |
| ~~GET~~ | ~~`/api/adsb/live`~~ | ~~**Local-receiver-only since 2026-08-27** (used to proxy airplanes.live; removed under the "everything is meant to be local" directive after a live 429 — results bounded by the box's own receiver range)~~ |
| ~~GET~~ | ~~`/api/vdl2/messages`~~ | ~~VDL2 decode feed (acarshub)~~ |
| ~~GET~~ | ~~`/api/acars/messages`~~ | ~~ACARS feed~~ |
| ~~GET~~ | ~~`/api/hfdl/messages`~~ | ~~HFDL feed (hardware pending)~~ |
| ~~GET~~ | ~~`/api/ais/vessels`~~ | ~~AIS vessels (AIS-catcher/AISHub/Kpler sources)~~ |
| ~~POST~~ | ~~`/api/ask`~~ | ~~Ollama chat (dispatch drawer)~~ |
| ~~GET/DELETE~~ | ~~`/api/chat/history`~~ | ~~Chat history~~ |
| ~~GET/POST/DELETE~~ | ~~`/api/dispatch/{path}`~~ | ~~Transparent proxy → dispatch web API~~ |
| ~~GET~~ | ~~`/api/stream`~~ | ~~SSE: CPS + TFR count + feed health (30 s)~~ |
| ~~GET~~ | ~~`/api/ntfy/stream`~~ | ~~ntfy topic stream proxy~~ |
| ~~GET~~ | ~~`/api/v1/frontend-config` · `/api/v1/config` (GET/PUT)~~ | ~~Operator UI config~~ |
| ~~GET~~ | ~~`/api/rss`~~ | ~~Merged catalog + user feeds (`?category=`, `?limit=` ≤500)~~ |
| ~~GET/POST~~ | ~~`/api/rss/categories`~~ | ~~List / create categories~~ |
| ~~GET~~ | ~~`/api/rss/custom`~~ | ~~Server-side fetch of arbitrary feed URL (CORS bypass)~~ |
| ~~POST~~ | ~~`/api/rss/resolve-source`~~ | ~~Resolve a site/channel URL to its feed~~ |
| ~~GET/POST~~ | ~~`/api/rss/user-feeds`~~ | ~~List / add user feeds (validated; 422 empty, 409 dup)~~ |
| ~~DELETE~~ | ~~`/api/rss/user-feeds/{id}`~~ | ~~Remove user feed~~ |
| ~~GET~~ | ~~`/{full_path}`~~ | ~~SPA catch-all (static build)~~ |


### dispatch-runner — Design & Reference › Intel Feed — RSS/Atom

~~Catalog lives in **`src/shared/rss_catalog.py`** (split out 2026-07-28, shared with the second-brain RSS poller): **11 built-in categories, 32 feeds** — `corporate_intel`, `marketing_intel`, `travel_trends`, `dc_area`, `aviation`, `advanced_air_mobility`, `gig_economy`, `concierge_luxury_travel`, `trains_yachts`, `executive_protection`, `osint_cybersecurity_video` (the last via the local RSS-Bridge container at `100.x.x.x:3001`) — plus `__custom__` and user-created categories.~~

~~User feeds persist at `/var/lib/corporatetraveldc/user_rss_feeds.json`; custom categories at `user_rss_categories.json`. Parsing handles RSS 2.0 + Atom; RFC 2822 dates normalized to ISO 8601; per-feed cap 100 items pre-merge; default `limit=200`, max 500; `<enclosure audio/video>` items get `audio_url` for the inline podcast player. 15-min in-memory cache, process-scoped.~~


### dispatch-runner — Design & Reference › Frontend views (`src/runner/frontend/src/App.jsx`)

| ~~Route~~ | ~~View~~ |
|---|---|
| ~~`/`~~ | ~~Overview — CPS, weather, TFR, feed-health cards~~ |
| ~~`/map`~~ | ~~ADS-B map (globe.airplanes.live iframe embed / LOCAL UltraFeeder / LIVE — since 2026-08-27 also local-receiver-sourced, see `/api/adsb/live`)~~ |
| ~~`/trains`~~ | ~~NEC train tracking with watchlist highlighting~~ |
| ~~`/ais`~~ | ~~AIS maritime map~~ |
| ~~`/status`~~ | ~~Feed freshness / error state~~ |
| ~~`/wx`~~ | ~~Meteorology (radar, discussions)~~ |
| ~~`/tfr`, `/signals`~~ | ~~TFRs, NWS alerts, signals~~ |
| ~~`/brief`~~ | ~~Ops brief / weekly / EP tabs~~ |
| ~~`/feed`~~ | ~~Live ntfy notification stream~~ |
| ~~`/intel`~~ | ~~RSS/Atom intelligence feeds~~ |
| ~~`/admin`~~ | ~~Admin panel — rendered only for tailnet-verified clients~~ |

~~CPS badge is in the global header, not a route. The app declares `apple-mobile-web-app-capable` (iOS Add-to-Home-Screen works); it does not ship a manifest.json + service worker, so it is not Chrome/Edge install-eligible — known gap.~~

**~~Key env vars (code defaults; live values from Quadlet/env files)~~** *(former heading)*


### dispatch-runner — Design & Reference › Key env vars (code defaults; live values from Quadlet/env files)

| ~~Var~~ | ~~Code default~~ | ~~Live (runner)~~ |
|---|---|---|
| ~~`DISPATCH_BASE_URL`~~ | ~~`http://127.0.0.1:8000`~~ | ~~**`http://100.x.x.x:8000`** (demo instance: `http://100.x.x.x:8004`)~~ |
| ~~`ULTRAFEEDER_URL`~~ | ~~`http://127.0.0.1:8080/data/aircraft.json`~~ | ~~`http://100.x.x.x:8080/data/aircraft.json`~~ |
| ~~`NTFY_URL`~~ | ~~`http://host.containers.internal:2586`~~ | ~~(env file)~~ |
| ~~`ACARSHUB_URL`~~ | ~~`http://127.0.0.1:9081`~~ |  |
| ~~`AIS_CATCHER_URL`~~ | ~~`http://127.0.0.1:8110`~~ | ~~(hardware pending)~~ |
| ~~`OLLAMA_CHAT_MODEL` / `OLLAMA_OSINT_MODEL`~~ | ~~`corporatetraveldc-pi5-chat:latest` / `-osint:latest`~~ |  |
| ~~`DEMO_MODE` / `DEMO_SESSION_SECRET` / `DEMO_SANITIZE_SALT`~~ | ~~`false` / `""` / derived~~ | ~~demo instance only~~ |
| ~~`RUNNER_ENRICHED_TOKEN`~~ | ~~`""`~~ | ~~cert-tier proxy token~~ |
| ~~`SSE_INTERVAL_SEC`~~ | ~~30~~ | ~~30~~ |


### dispatch-runner — Design & Reference › Build / deploy

*Superseded block:*
```text superseded
bash build-images.sh runner
systemctl --user daemon-reload
systemctl --user restart corporatetraveldc-runner corporatetraveldc-runner-demo
```

~~Quadlets: `.config/containers/systemd/corporatetraveldc-runner{,-demo}.container` (Memory 1536m / swap=memory, CPUWeight 100, CPUQuota 300%, production.slice, `After=corporatetraveldc-web.service`; startup owned by the stack-boot-stagger unit, so no `WantedBy=`).~~


### dispatch-runner — Design & Reference › Deferred / future

- ~~Full Chrome/Edge PWA installability (manifest + service worker)~~
- ~~HFDL message overlay when the HFDL dongle is acquired~~
- ~~AIS local receive (`ais`/`ais-watcher` Quadlets ship `.disabled`)~~
- ~~WebSocket upgrade from SSE if volume justifies it~~
- ~~Persistent RSS cache on disk (currently in-memory)~~


## Demo gate (2026-10-12) and how to test it from the box

In demo mode (`DEMO_MODE=true`, the runner-demo instance on port 8005 behind the public
`dispatch-runner.example.com`), one middleware (`demo_gate`, `src/runner/main.py`) fronts every
route for untrusted visitors: the page, assets, `/healthz`, `/api/whoami`, `/api/demo/status` and
`POST /api/demo/login` are open; every other `/api/*` read needs the demo session (401 without it); writes
and `/api/ask` are refused (403) even with a session. Tailnet/LAN requests are untouched.

Trust is decided by `_is_trusted()`: `CF-Connecting-IP` counts only when `Host` is a Cloudflare-fronted
public hostname. So a test from the box must send both headers or it is (correctly) a trusted request:

```
H='Host: dispatch-runner.example.com'; V='CF-Connecting-IP: 203.0.113.9'
curl -s -o /dev/null -w '%{http_code}\n' -H "$H" -H "$V" http://127.0.0.1:8005/api/v1/config        # 401
curl -s -o /dev/null -w '%{http_code}\n' -H "$H" -H "$V" http://127.0.0.1:8005/api/rss/user-feeds   # 401
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H "$H" -H "$V" http://127.0.0.1:8005/api/ask       # 403 (no body needed)
```
Verified 2026-10-13 after `127a2f76`: 401 / 401 / 403. Tests: `tests/runner/test_demo_gate.py`.

## Public = demo, tailnet = live (2026-10-20)

Operator rule: every public caller sees the demo; the live dispatch panel answers only the tailnet (and LAN /
loopback). Three layers:

1. **Network placement.** The live runner publishes only on loopback and the tailnet IP; every Cloudflare
   ingress lands on nginx :80, whose only runner vhost proxies the demo runner; the catch-all returns 444.
2. **App layer, live runner.** `live_trusted_only` (`src/runner/main.py`): with `DEMO_MODE` off, any request
   `_is_trusted()` rejects gets 404 (only `/healthz` stays open). A routing mistake cannot put the live panel,
   live ETAs or LADD-listed aircraft in front of a public caller. Test: `tests/runner/test_demo_gate.py`.
3. **App layer, watch ETAs.** `GET /api/v1/watchlist` carries an ETA only with `include=eta` (tailnet: every
   flight) or `include=eta_public` (LADD-listed flights withheld, LADD lookup failure withholds all); the
   runner proxy rewrites `eta` to `eta_public` for any untrusted caller.

The demo runner reads only cleared, sanitized windows scrubbed from production into the separate demo
database. For LADD-listed aircraft that scrub also buckets every time to 15 minutes after a hidden, rotating
per-leg offset and ends each leg at the dark point (inner marker, else runway threshold, else wheels-on, else
fail closed), so the demo never shows when or where a listed aircraft parks. Design and limits:
`docs/LADD_CUI_HANDLING.md` "Demo timing anti-correlation".
