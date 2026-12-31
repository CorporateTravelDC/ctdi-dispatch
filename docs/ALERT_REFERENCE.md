# Alert Reference — ntfy topics, triggers, and dedup logic

Verified against HEAD db64018 and live state on 2026-10-06 18:12Z / 14:12 ET.
Re-verified 2026-10-15 ~01:35Z against the guard worktree (HEAD 1491bf5a plus
the batch staged for the next relay) and the live system. Changes are marked
"(corrected 2026-10-15: ...)"; behaviour that exists only in the staged batch
is marked "(next relay)". (Superseded 2026-10-25: that batch has since been relayed; checked live 2026-10-26 21:58Z:
`watchlist_history` has 231 `gate_assignment` rows since 2026-10-19, the schema has `tfrs.vip_push_reason`,
`acars_messages.acars_flags`, `gate_baggage_observations` and `aeroapi_gate_calls`, and the runner-health and
failover-guardrail timers run at `*:02/5` and `*:01/5`. Read "(next relay)" below as "added in that batch, now live";
items not individually re-checked are not asserted either way.)

Catalog of ntfy publishers: what fires, which topic, what priority, what
stops repeats. Design rationale is in `ALERT_ARCHITECTURE.md`. This catalog
is not guaranteed complete; the reliable enumeration is a fresh grep for
`send(`, `send_dual(`, `send_run_status(`, `fire_family_alert(`,
`_fire_ntfy_dual(`, `ntfy_send`, `ntfy_alert`, `hot_push(` and raw
`curl`/`urllib`/`requests.post` to the ntfy base across `src/` and
`scripts/`. ~~Line numbers below are as of db64018~~ (corrected 2026-10-15:
line numbers below were re-derived against the guard worktree; they move with
every batch); re-derive with `grep -n`.

## 1. Publishing paths

| Path | Used by | Retry | Fallback |
|---|---|---|---|
| `shared/watchlist.py::_fire_ntfy_dual(domain_topic, title, detail, dispatch, priority)` — full body to the domain topic, one-liner to `dispatch` | ingest parsers (also via `fire_family_alert`), web webhooks/watchlist routes, `watchlist_event_hit`, `poller/tools/watchlist_import.py` | 3 attempts, exponential backoff; since 2026-10-13 a 401/403 gets one delayed retry and is then logged as NOT delivered | none |
| `common/ntfy_push.py::send()` / `send_dual()` (defaults `dispatch-debriefs` + `dispatch-ops`) / `send_run_status()` | poller skills, pusher, `aim_parser` direct sends | 3 attempts; ~~ambiguous 401/403 guard~~ (corrected 2026-10-15: since 2026-10-13 a 401/403 gets one retry after `_AUTH_RETRY_DELAY_SECS` (2 s) and is then a failure. The old guard logged it as "known false-negative, treating as delivered"; 3 of 3 such messages checked had never been stored by ntfy). Bodies are capped at 60,000 bytes (`_MAX_BODY_BYTES`) with a truncation note | `NTFY_FALLBACK_URL` — **not set** in the live `dispatch.env` (re-checked 2026-10-15); the ntfy quadlet publishes only `2586:2586` |
| `src/pusher/main.py::hot_push()` | ~~pusher priority-5 events~~ (corrected 2026-10-15: the VIP TFR push and the wind ≥ 30 kt alert only; CPS RED is p5 through plain `send_ntfy()`, with no Pushover) | via `send()` | co-fires **Pushover Emergency** (`common/pushover.py`, `PUSHOVER_TOKEN`/`PUSHOVER_USER_KEY` on the pusher allowlist) — the only out-of-band channel in code. `push_vip_tfrs` calls `hot_push` once per topic (`tfr-alert`, then `hot-alerts`), so each VIP TFR fires two Pushover Emergencies. ~~`[UNVERIFIED: whether the Pushover keys have values]`~~ (2026-10-25: all five `PUSHOVER_*` keys are non-empty in `svc/poller.env` and `svc/pusher.env`, but every Pushover call in the prior 24 h failed with HTTP 400 -- 8 `common.pushover ERROR` lines in the pusher journal, paired per hot push -- so the out-of-band channel is not delivering; NEEDS-OPERATOR-DECISION, see the sweep register) |
| Hand-rolled Python: `ingest/local_airspace.py::_fire_ntfy` (~~`:123`~~ ~~`:136`~~ `:267`, 2026-10-25), `acars_watcher`, `ais_watcher`, `scripts/thermal-ingest-guard.py`, `governor-watch.py`, `dns-anomaly-watch.py`, `failover-kickover-guardrail.py`, `dependency-audit.py`, `relay-nudge.py` | — | none | none |
| Standalone shell scripts (§7) | each defines its own `ntfy_send` | none (most `|| true`) | none |

Since the 2026-10-05 argv sweep, scripts pass the ntfy token on a private fd
(`authhdr` / `-H @<(...)`), never on the curl command line.

**Root-run scripts (2026-10-14).** `watchdog.sh`, `lockdown.sh`,
`restore-network.sh`, `restart-stack.sh`, `threat-initiate.sh`,
`threat-resolve.sh` and `renew-tailscale-cert.sh` publish with the token of
the publish-only ntfy account `root-alerts`, which can write to `ops-health`
and `hot-alerts` and nothing else. The token is read from the root-only file
`/etc/corporatetraveldc/ntfy-root.token` (live 2026-10-15: present, 0600,
root-owned) and sent through a private fd. A failed send is now logged. Before
this, every send from these scripts got a 403 that `|| true` hid; see
`NTFY_TOPIC_AUDIT_2026-10-13.md`. The installed copies in
`/usr/local/libexec/ctdc/` (watchdog, lockdown, restore-network,
renew-tailscale-cert) carry the change (checked 2026-10-15).

**Server (live 2026-10-15).** `/etc/ntfy/server.yml` and the tracked
`config/ntfy/server.yml` both set `auth-default-access: deny-all`,
`cache-duration: "72h"` (2026-10-14; it was the 12 h default, so a phone
offline overnight missed messages) and `message-size-limit: "65536"`.

~~`ntfy-container-alert.service`, named by `ntfy.container`'s
`OnFailure=`, does not exist (re-checked 2026-10-15)~~ (corrected 2026-10-25: `ntfy.container`, tracked and live, has no
`OnFailure=` directive -- only a comment at `:6` saying it was removed -- and no `ntfy-container-alert` unit exists) — if ntfy itself dies
nothing alerts (only the pusher's Pushover co-fire for `hot_push` events is
independent of ntfy).

### Dedup semantics (`common/push_dedup.py`, redesigned 2026-09-03)

`PushDedup.should_push(key, content_key)` is **forward-only**: fires on first
sighting or a changed content hash; an unchanged hash stays suppressed until
the retention horizon `max(dedup_secs × 10, 7 days)`. `hot=True` bypasses.
`should_push_periodic()` keeps the old "changed OR window elapsed" semantics
for time-based uses (TTL guards, episode gates, still-active heartbeats).
`bucket_count()` bands counts by 5 so ±1 churn hashes the same.

Rule (operator 2026-10-14): a content key is built from the event's own
stable fields only, never from timestamps, narratives or counts. The VIP TFR
re-fire of 10-13/14 came from hashing a narrative that starts with a fresh
`[HH:MMZ]` stamp.

## 2. Topic index

| Topic | Publishers | Priority |
|---|---|---|
| `hot-alerts` | `aim_parser` VIP NOTAM (p5); pusher VIP TFR (`hot_push`, p5) and wind ≥ 30 kt CPS NO-GO (`hot_push`, p5); pusher VIP window correction (p4, once, no Pushover; next relay); `route_impact.py` (DC-area VIP TFRs, p5, once per VIP set); ~~`tfr_enrichment.py` (VIP TFR, p5)~~ (corrected 2026-10-15: no VIP push since 2026-10-14, see §6); `board_sweep.py`; `lockdown.sh` (p4); `threat-initiate.sh` (p5); `watchdog.sh` (p5 "System Restart Needed (manual run required)", once per distinct problem; p4 "Full Stack Restart" on a manual `--allow-system-restart` run); ~~`runner-health-watchdog.sh` (p4/p5, also `X-Email`); `net-failover-watchdog.sh`~~ (corrected 2026-10-15: both publish to `ops-health` only; the runner watchdog moved off `hot-alerts` on 2026-09-05) | 4–5 |
| `tfr-alert` | `fdps_parser` Marine One / VIP callsign (p5, title "POTUS MOVEMENT"); pusher ~~VIP TFR~~ VIP-class TFR (2026-10-18, next relay, tiered: type VIP, or type SECURITY with presidential language, at a protected residence, or in ZDC -- p5, with `hot-alerts`; type SECURITY outside ZDC with only the 49 USC 40103(b)(3) / 14 CFR 99.7 basis -- **p3, `tfr-alert` only**, no `hot-alerts`, no Pushover; title "VIP TFR: <id>" or "SECURITY TFR: <id>"); pusher VIP window correction (p4, next relay); pusher 6/0100 widening correction (p4, once, marker `tfr-security-widen-2026-10-18`, next relay); ~~`tfr_enrichment.py`~~ (corrected 2026-10-15: no longer publishes) | 4–5 |
| `nas-alerts` | `aim_parser` residual NOTAMs only (p3, ~~`aim_parser.py:482`~~ `aim_parser.py:534`, 2026-10-25) | 3 |
| `wx-alerts` | ~~`itws_parser` (p4, `:772`)~~ (corrected 2026-12-26: ITWS no longer pushes here) NWS storm-based warnings from `ingest/nws_warnings.py` (TO/EW p5, SV/FF/SQ/DS p4, MA p3) whose polygon holds a tier 1-3 airport, one push for each VTEC event and again only on an escalation; pusher METAR wind/direction change (p3) and a routine update at most hourly while any primary station has wind | 3–5 |
| `tbfm-alerts` / `tbfm-<zone>` | `tbfm_parser` via `fire_family_alert` (~~`:497`~~ `:428`, `:501`, 2026-10-25) | 2 (+1 escalating) |
| `tfms-alerts` / `tfms-<zone>` | `tfms_parser` (~~`:603`~~ `:633` RSTR/GDP/GS, ~~`:1501`~~ ~~`:1538`~~ `:1548` APTC, ~~`:1600`~~ ~~`:1637`~~ `:1647` GADV; also `:559`; 2026-10-25) | 3 (+1) |
| `fdps-alerts` / `fdps-<zone>` | `fdps_parser` (~~`:1841`~~ ~~`:1857`~~ `:1889` watchlist/proximity; ~~`:1184`~~ ~~`:1200`~~ `:1207` alt saturation; ~~`:1391`~~ ~~`:1407`~~ `:1414` diversion continuation; 2026-10-25); `aim_parser` flight restrictions (~~`:472`~~ `:524`, 2026-10-25). Since 2026-10-13 K-prefixed center codes (`KZDC`) normalise, so ZDC restriction NOTAMs reach `fdps-zdc` | 3–5 |
| `itws-alerts` / `itws-<zone>` | `itws_parser` (`:778`); 2026-12-26: the only ITWS topics, behind the episode gate, `escalating_only=False` | 4 (+1) |
| `aim_fns-alerts` / `aim_fns-<zone>` | `aim_parser` residual (~~`:490`~~ `:542`, 2026-10-25) | 3 (+1) |
| `stdds-alerts`, ~~`stdds-dca`/`-iad`/`-bwi`, `stdds-<zone>`~~ (corrected 2026-10-15: since 2026-10-13 every tracked airport fires its zone topic `stdds-<zone>`, so DCA/IAD/BWI now reach `stdds-zdc`; per-airport topics exist only in the priority zones zdc, zny, zatl, zob: `stdds-dca`/`-iad`/`-bwi`, `-jfk`/`-lga`/`-ewr`, `-atl`, `-cle`/`-pit`/`-dtw`) | `smes_parser` (`:407` PCT, ~~`:607`~~ `:623` surface, ~~`:1031`~~ `:1048` safety — silenced, ~~`:1283`~~ ~~`:1310`~~ `:1323` taxi; 2026-10-25) | 1–3 |
| `flight-alerts` | `watchlist_event_hit` (flight entries, incl. `identity_resolved`, OOOI, `departure_overdue`, inbound tracker `inbound_*`, `fdps_tail_change` / `tdes_tail_change` and their `_rejected` notes; §5); web watchlist add/remove; pusher landings (p4); `local_airspace` proximity; `acars_watcher` and `ais_watcher` (`NTFY_TOPIC` default `flight-alerts`; 2026-10-16: `acars_watcher`'s ACARS Drama Jumpseat thread polls only the LADD-filtered list from `GET /api/v1/watchlist/registrations` -- ~~every watched registration from `GET /api/v1/watchlist`~~ -- and polls nothing when that route is unavailable; local UDP and airframes.io matching keep the full set); ingest ACARS flag pushes `acars_tfr_area` / `acars_diversion` for watched flights (2026-10-18, next relay; p4, p5 when VIP-listed; §5) | ~~2–4~~ 2–5 |
| `train-alerts` | `watchlist_event_hit` (train entries); web watchlist add/remove; pusher retries (`push_watchlist_retries`~~; by a code bug it also sends vessel and drone retries here, §4~~ (corrected 2026-10-16: train retries only; vessel retries moved to `vessel-alerts` on 2026-10-15 and drone retries to `drone-alerts` on 2026-10-16, ~~`pusher/main.py:641`~~ `pusher/main.py:839-887` (2026-10-25))) | 2–4 |
| `vessel-alerts` | `watchlist_event_hit` vessel branch (~~`shared/watchlist.py:665`~~ ~~`:708`~~ (corrected 2026-10-25: `:758`)); web watchlist add/remove (~~`web/routes/watchlist.py:469`, batch `:558`~~ ~~`web/routes/watchlist.py:511`, batch map `:600`~~ (corrected 2026-10-25: `web/routes/watchlist.py:694`, batch map `:783`)). No vessel watches and no AIS source live, so silent by design | 2–3 |
| `drone-alerts` | (added 2026-10-16) `watchlist_event_hit` drone branch (`shared/watchlist.py`, `UAS ` title, "Drone <id>" dispatch copy); web watchlist remove map (`web/routes/watchlist.py`, no drone add route exists); pusher retries (`push_watchlist_retries`); `utm_watcher` Remote ID hits (`NTFY_TOPIC` default, was `flight-alerts`). Until 2026-10-16 drone events fell through to the train branch and reached `train-alerts` with `TRN ` titles. Not in `ntfy_push.TOPIC_CLICK`, the runner's `ntfy_stream` default list or `NtfyFeedView` (neither is `vessel-alerts`), so a tap opens the runner root. No drone watches live | 2–4 |
| `bellwether-alerts` | (added 2026-10-20, operator; next relay) every watch-keyed push for an entry whose permanent record sets `"alert_topic": "bellwether-alerts"` (`watchlists/permanent_flights.json`: BA293 and the bellwether set, 47 entries). One rule, `shared/watch_topic.py` `topic_for_entry` (the file by entry id where it is mounted, else the `watchlist_entries.alert_topic` copy, pg_schema/0082; a transient watch never inherits it): `watchlist_event_hit` flight branch (so OOOI, identity, inbound, tail-change, gate/baggage `gate_assignment`, ACARS `acars_tfr_area` / `acars_diversion`), pusher retries and landings, web watchlist remove. **No `dispatch` copy** (`watch_topic.NO_DISPATCH_TOPICS`, applied in `_fire_ntfy_dual` and the pusher retry). Also the daily route-continuity relink notice (`atc_callsign_relink`, p3, `common/callsign_lookaside.py`, run by the `flight-cleanup` skill). Tap target = `flight-alerts`'s (`ntfy_push.TOPIC_CLICK`). Not in the runner's `ntfy_stream` default list or `NtfyFeedView` | 2–5 |
| `dispatch` | the concise leg of every `_fire_ntfy_dual` (2026-10-20: except `bellwether-alerts` pushes); `local_airspace` Marine One / emergency squawk (`dispatch` only, ~~`:272`, `:305`~~ ~~`:288`, `:321`~~ (corrected 2026-10-25: `:419`, `:452`)); `dispatch_desk_memo.py` (p2); `board_sweep.py`; `watchlist_import.py`; pusher retries (second leg) | matches pair |
| `dispatch-debriefs` / `dispatch-ops` | `send_dual` defaults: `weekly_summary.py:210` (both legs, p3, `email=True`); `ops_brief.py` full leg; `send_run_status()` pings on `dispatch-ops` (p2 ok / p4 fail) from 11 skills: aam daily/weekly, aviation, concierge-travel, executive-protection, gig-economy, trains-yachts daily watches, second-brain daily/weekly, disruption-weather-digest, transport-pattern-digest; ~~`watchdog.sh`~~ (corrected 2026-10-15: the watchdog publishes only to `ops-health` and `hot-alerts`, and its `root-alerts` token can reach nothing else). Bodies over 60,000 bytes are truncated (2026-10-13; two ~46k-character briefs had been rejected) | 2–4 |
| `ops-brief` | `ops_brief.py` concise leg (`:866`, p3, `email=True`) and deferral notice (~~`:460`~~ (corrected 2026-10-25: `:461`)); ~~`brief-fallback-monitor.sh`~~ (corrected 2026-10-15: it publishes to `BRIEF_FALLBACK_TOPIC`, default `ops-health`, which neither its unit nor `dispatch.env` overrides) | 3 |
| `ops-health` | most guards and scripts (§6, §7); thermal guard; `brief-fallback-monitor.sh` (max); `tmp-headroom-guard.sh` (p4); `claude-login-expiry-check.py` (p4); `runner-health-watchdog.sh` (p4/p5); `net-failover-watchdog.sh`; `unit-failure-notify@` (p4); `dependency-audit.py` (p4/p3); `apt-snapshot-guard.py` (p3 at 48 h, p4 at 24 h and 12 h with the prepared relay, p5 at 6 h / expired; a failed preparation p4 once due; 2026-11-18, 2026-12-06); `relay-nudge.py` (default p4); the integrity sweep (p5); 2026-11-18 platform-side sentinels (`docs/PLATFORM_SENTINELS.md`): plan coverage step (p4), wide ground stop on/cleared (p4), equipment-coded stops at 2 facilities in 30 min (p3) / 3 (p4, 2026-12-08), per-centre first-message drop (p4), agent lapse nudge (p2, 6 h) / email (p3, 12 h) / escalation (p4 + email + console button, 24 h) | 1–5 |
| `ep` / `ep-advance` | `ep_advance_brief.py` (`ep` p3 concise, `ep-advance` p4 full); `ep_advance_venues.py` (`ep-advance`) | 3–4 |
| `cps` | pusher on CPS score change ~~(p3) and wind change ≥ 10 kt / ≥ 45° (p3)~~ (corrected 2026-10-15: priority by score, GREEN 3 / YELLOW 4 / RED 5, plain ntfy with no Pushover. Wind changes never go to `cps`: they go to `wx-alerts`, or `hot-alerts` at ≥ 30 kt. The `push_wx_change` docstring still says "cps") | 3–5 |
| `osint-alerts` | `osint_monitor.py` (`PUSH_PRIORITY[score_label]`) | varies |
| `reservations` | `web/routes/webhooks.py` LimoAnywhere (`:220`); no vendor connected, 0 `webhook_events` rows live | 3 |
| `calls` | `web/routes/webhooks.py` RingCentral (`:257`) and 3CX (`:287`); not connected | 3 |
| `approval-gate` | `sudo-approval-gate.sh` (p4; p5 if the command contains `kill`/`ollama-governor` or `APPROVAL_GATE_DR=1`; `APPROVAL_GATE_PRIORITY` overrides); also `rotate-credential.sh`, `serialized-rollout.sh`, `sign-manifest.sh`, `cowork-coord-24h-check.sh` | 4–5 |
| ~~`dispatch-alerts`~~ | ~~`check-pat-expiry.sh` only (token from `~/.secrets/ntfy.token`)~~ | ~~4–5~~ | RETIRED 2026-10-14 with the script (`docs/RETIRED.md`) |

`ep-briefs` is reserved; nothing publishes to it. `osint-marketing` is retired
(merged into `osint-alerts` with a `[MKT]` prefix).

### Escalation: what "[ESCALATING]" means (2026-11-01)

Family alerts (`fire_family_alert`, escalating-only on tbfm/tfms/stdds) used to tag every push
`[ESCALATING/<sector>]`, because the non-escalating events were dropped before the tag was
applied, so the tag was on 100% of what reached the phone. Now:

- **Time-of-day baseline.** TBFM passes the meter fix's live queue size and ASDE-X surface
  alerts pass surface movements in the last hour (`activity=`). Each is judged against its
  own baseline cell in `/var/lib/corporatetraveldc/escalation-baseline.json`: weekday/weekend
  by local (America/New_York) hour, switching a cell to day of week by hour once it holds 20
  weeks. Escalating = above that slot's p90; surge = at least 2x the floor, 2x p90 and above
  p99. Built weekly by `corporatetraveldc-escalation-baseline.timer`
  (`scripts/build-escalation-baseline.py`, read-only). Module: `src/shared/escalation_baseline.py`.
- **Rolling fallback.** Without a usable cell (TFMS programs, PCT tracks, a new fix), the
  15-minute comparison applies, against the higher of the prior window and the mean of the
  four windows before it.
- **`[ESCALATING/<sector>]` and +1 priority mean a surge only.** Other alerts that pass the gate
  carry a plain `[<sector>]` tag. Every push's detail ends with the numbers behind it, e.g.
  "(14 now; typical 6, high 9 for weekday 17:00)".

## 3. Ingest parsers

### FDPS (`ingest/parsers/fdps_parser.py`)

- **Marine One / VIP** (`check_marine_one` → `_fire_marine_one_ntfy`, ~~`:1792`~~ ~~`:1798`~~ `:1830`, 2026-10-25):
  `is_marine_one()` = callsign in `MARINE_ONE_CALLSIGNS`, or matching
  `^CRANE\d{2}$` (AF1/AF2 training callsigns, 2026-10-05), or squawk
  7700/5000/5001. Source `FH` alerts on callsign alone; `TH` must be within
  `MARINE_ONE_RADIUS_NM` (50) of DCA. `tfr-alert`, p5, no dedup. Writes a
  30-minute `swim_alert` row. Since 2026-10-13 a CRANE sighting is not
  labelled Marine One; the push title is "POTUS MOVEMENT: <callsign>".
- **Watchlist** (`check_fdps_watchlist`): `FH` → `watchlist_event_hit` p3,
  `CL` → p4, each plus `_fire_fdps_nas_alert` (despite its name it calls
  `fire_family_alert("fdps", "fdps", …, base_priority=3)`). `TH` →
  `_maybe_alert_on_approach` within 50 nm of destination, deduped by
  `_FDPS_PROX_DEDUP` (600 s). Since 1491bf5a a hit must match the watched leg
  (the shared instance matcher in `common/flight_instance.py`), not only the
  flight number.
- `fdps_alt_saturation` and `fdps_diversion_continuation`: first occurrence,
  isolated, p4, no zone (facility `None`).

### ITWS (`itws_parser.py`)

~~`check_itws_alerts`: severity ≥ `ITWS_ALERT_SEVERITY` (4) → `wx-alerts` p4,
deduped by `PushDedup("itws-alerts", dedup_secs=1200)` via
`should_push_periodic()` on `{airport}:{product_type}` — a changed content
hash fires at once, an unchanged still-active hazard re-fires after 20 min;
plus
`fire_family_alert("itws", …, base_priority=4)`.~~

(corrected 2026-12-26, operator) `check_itws_alerts`: severity ≥ 4 →
`fire_family_alert("itws", …, base_priority=4, escalating_only=False)`, so
`itws-alerts` and `itws-<zone>` only. The gate is an episode for each airport
and family (`atis` = microburst + wind shear, `gust_front`, `storms` = SM SEP +
hazard text), kept as `ep:<airport>:<family>` in the same state file. The
countdown minutes and the cell position are not in the key. One push for each
episode, and again only for a countdown that resets to its peak or higher, a
higher severity, a closer range, a new ATIS status or a cell count above its
peak. An episode ends after a clear that holds 3 min or 30 min with no active
report. No still-active reminder.

Cross-links (`shared/wx_crosslink.py`): an ITWS push adds
"NWS: <warning> <office> #<ETN> until HH:MMZ (see wx-alerts)" when an active
NWS warning polygon holds the airport, or comes within 10 nm of the ITWS cell.
An NWS push on `wx-alerts` adds "ITWS: <airport> <families> (see itws-alerts)"
when an ITWS episode is open at an airport inside the polygon. Each push is
complete without the other source.

### TBFM (`tbfm_parser.py`)

`check_tbfm_alerts`: one alert per meter fix per band of sequence count —
slot `tbfm:{fix}`, content `content_hash(f"tbfm:{fix}:{bucket_count(n)}")`,
`_TBFM_ALERT_DEDUP` (300 s, forward-only) → `fire_family_alert("tbfm", …, 2)`.
Watchlist hits: `_TBFM_WATCHLIST_DEDUP` (1800 s).

**Watch ETA and fix labels (2026-10-20, next relay; operator decision 2026-10-16).**
The arrival estimate shown for a watched flight comes from SWIM only, resolved
by `common/watch_eta.py`: TBFM at the destination center first (only for a
destination TBFM covers here, `DC_AREA_APTS`), then TFMS's own estimate
(`flight_ooooi_times.tfms_eta`, pg_schema/0083, never an etaType SCHEDULED),
then FDPS's `flight_events.arrival_time` (a TBFM-derived runway estimate). No
FIDS, AeroAPI, ADS-B, ACARS or airline schedule time can select it. TBFM's arc
decides the wording, through one labeller (`watch_eta.label_tbfm_sequence`)
used by the `tbfm_sequenced` push, the metering alert's lead aircraft and the
API: `rwy` → "runway ETA … (sequenced at meter fix X)"; `mfx` → "ETA … at
meter fix X", plus "runway ~… estimated from meter fix X" when CIFP geometry
allows; `dfx`/`sfx` → "ETA … at a descent/speed fix on the X arrival — not a
runway time". Times are UTC with ET beside. The `tbfm_sequenced` detail
carries `eta_kind`, `eta_fix`, `eta_label`, `eta_source`.
`GET /api/v1/watchlist?include=eta` adds `eta` to each flight entry (`source`, `tier`,
`point`, `fix`, `facility`, `label`, `eta_utc`, `runway_eta_utc`,
`runway_from_fix`), null when no SWIM source has one. Opt-in on purpose
(operator 2026-10-20): an ETA goes out only in answer to a request for it; the
runner panel's 60 s background poll sends no `include=` and never carries one. Before this the push read
"meter fix X, ETA t" for every arc and appended a runway estimate computed from
any of the flight's sequences, not necessarily fix X.

### TFMS (`tfms_parser.py`)

| Path | Gate | Dedup |
|---|---|---|
| RSTR / GDP / GS (`check_tfms_alerts`) | `is_tracked_facility()` — 8 zones | `_TFMS_ALERT_DEDUP` (1800 s) |
| APTC (arrival-rate drop ≥ 20 % or VMC→IMC/LVMC) | `_DC_FACILITIES` — DC only | `_APTC_ALERT_DEDUP` (900 s), slot per airport, content rate+weather |
| GADV (ATCSCC advisory) | `is_tracked_facility()` over the advisory's facilities | `_GADV_ALERT_DEDUP` (3600 s), slot advisory number, content title+text |
| Per-flight watchlist events (TMI flight list, flight times/OOOI, departure/arrival info, track proximity within 30 min ETA, plan amendments, reroutes, routes) | watchlist membership | per event; reroutes `_REROUTE_WATCHLIST_DEDUP` (21600 s); amendments keyed `tfms:amendment:{entry_id}:{route_text}` |

Airline-posted OOOI times arrive as source `tfms_airline` and are subject to
the authority gate (§5).

### AIM / NOTAM (`aim_parser.py::_fire_notam_alert`)

Dedup: `_NOTAM_DEDUP` (`PushDedup("notam", 86400)`), slot = NOTAM ID, content
= hash of classification + effective window + text. Byte-identical
rebroadcasts never re-fire; an amendment under the same ID does; retention
10 days. Recorded only if a push fired.

Routing:

1. **VIP** (`_is_vip_notam`: VIP keywords, VIP callsign pattern, or
   `CRANE` + two digits as a callsign — never the word "crane") →
   `hot-alerts` p5.
2. **Flight restriction** (cites a TFR authority, or
   `_is_flight_restriction_notam`) → `fire_family_alert("fdps",
   "fdps_notam", …, base_priority=tfr_priority() or 4,
   escalating_only=False, isolate=True)`. `tfr_priority()`: 14 CFR 91.141,
   91.143, 99.7 or 49 USC 40103(b) → 5 everywhere; 91.137 and 91.145 → 5 in
   a home zone (`NOTAM_HOME_ARTCCS`), 4 in a monitor zone
   (`NOTAM_MONITOR_ARTCCS`), else 3; highest wins. No code default; live
   `dispatch.env` sets home `ZDC`, monitor `ZNY,ZID,ZOB,ZLA,ZTL`. FDC TFRs
   citing one of these authorities are alerted nationwide.
3. **Residual** (IAP / ASDE-X / other NOTAM-D) → `nas-alerts` p3 **and**
   `fire_family_alert("aim_fns", …, 3)`.

Changes 2026-10-20 (operator):

- **VIP callsigns need a number.** `_VIP_CALLSIGN_RE` was
  `\b(?:VENUS|SAM|MCM)\d*\b`; the `\d*` let the bare words match, and a
  McMurdo Station helipad NOTAM (its text abbreviates McMurdo to the same three letters)
  was stored and pushed to `hot-alerts` p5 as VIP movement on that alone. Now
  a number is required (one optional space: `SAM41`, `MCM47`, `VENUS 2`,
  `SAM 28000`), and a measurement after it (`NM`, `FT`, `MSL`, `AGL`, a
  decimal) does not count — the same rule as `CRANE`.
- **US Antarctic stations are a keep class** (`aim_parser.is_us_antarctic`):
  stored whatever the watch set says, never VIP, never alerted by this rule
  alone. Test: designator `NZ**` (or FIR `NZZO`/`NZCM`) **and** a position
  south of 60 S — from any coordinate in the text (both FAA shapes), else
  from the designators seen live on 2026-10-20 (`NZCM` McMurdo Station,
  `NZWD` Williams Field, `NZFX` Phoenix Airfield). No designator is listed
  before it is seen.
- **Event_ duplicates.** FNS sends some NOTAMs with an empty year; they were
  keyed by their GML id (`Event_1_…`) and stored again when a copy with the
  year arrived (1,788 such rows on 2026-10-20). The year now comes from
  `issued`, and a canonical `LOC/YEAR/NUMBER` write deletes any `Event_` copy
  with the same facility, number and issued time
  (`db.delete_notam_event_aliases`). Existing rows: one-off
  `scripts/notam-event-dedupe.py` (dry run 2026-10-20: delete 1,559, re-key
  229, leave 0).
- DoD/military NOTAMs: out of scope (operator decision 2026-10-20).

### STDDS (`smes_parser.py`)

| Call site | feed_name | Topics | Escalation | Base | Dedup |
|---|---|---|---|---|---|
| `:407` PCT track-count trend | `stdds` | `stdds-alerts` only (`zone_split=False`) | escalating | 2 | `_STDDS_PCT_DEDUP` 300 s |
| ~~`:607`~~ `:623` ASDE-X surface congestion | `stdds_surface` | + zone topic, + airport topic in zdc/zny/zatl/zob | escalating | 2 | `_STDDS_SURFACE_DEDUP` 300 s |
| ~~`:1031`~~ `:1048` SafetyLogic hold-bar | `stdds_safety` | + zone topic, + airport topic in zdc/zny/zatl/zob | first occurrence/change | 3 | none — `check_incursion_alert` returns early on an unchanged bitmask (~~`:982`~~ `:1000`) |
| ~~`:1283`~~ ~~`:1310`~~ (corrected 2026-10-25: `:1323`) surface-movement taxi | `stdds_taxi` | + zone topic, + airport topic in zdc/zny/zatl/zob | escalating | 2 | `_STDDS_TAXI_DEDUP` 300 s |

~~Topics "+ per-airport/zone"~~ (corrected 2026-10-15: since 2026-10-13 the
zone comes from `_stdds_sector_for()` (DCA/IAD/BWI → `zdc`) and the airport
topics from `_stdds_airport_topics()`, limited to
`_STDDS_AIRPORT_TOPIC_ZONES` = zdc, zny, zatl, zob. Taxi alerts used to
overwrite the zone with the bare airport code (since 752e0e0e, 2026-08-03),
which produced undocumented topics such as `stdds-las`.)

`stdds_safety` is **silenced live** (`silenced_feeds` in
`/var/lib/corporatetraveldc/sector_coalesce_silence.json`, 2026-09-04
decision; re-checked 2026-10-15). Non-DC airports fire one priority lower
(floor 1). SMES OOOI watchlist events: `_SMES_OOOI_DEDUP` (1800 s); since
1491bf5a they match by leg (departure events at the watch's origin, arrival
events at its destination, inside the instance window). TDES/TDLS watchlist
(`tdes_departure`, `tdls_clearance`): 1800 s. ~~The TDES dedup key was
`tdes:{entry}:{event_time}:{parking_gate}`~~ (2026-10-18, next relay: leg +
gate only, so a re-clearance at the same gate does not push again; a
placeholder gate `G` / `N/A` is not shown as a gate; the TDES gate is also
stored as SWIM departure-gate evidence, see "Gate / baggage assignments" in
section 5).

## 4. Pusher (`src/pusher/main.py`, 30 s loop)

| Function | Topic | Priority |
|---|---|---|
| `push_vip_tfrs` (2026-10-18, next relay: every row with `tfrs.vip_push_reason` non-NULL, or a pre-classifier `is_vip` row; SECURITY-only rows wait for the cutover marker below, 6/0100 for its correction) | hot tier (`vip_type`, `vip_text`, `security_presidential`, `security_residence`, `security_zdc`): `tfr-alert` + `hot-alerts`, each via `hot_push` (ntfy + Pushover); legal-basis-only tier (`security_legal_basis` alone): `tfr-alert`, plain ntfy | 5 / 3 |
| `tfr_security_cutover` (2026-10-18, next relay; once ever, marker `pusher-tfr-security-cutover-2026-10-18`) | none: once a poller run after the pusher start has written the 10-18 classification (`raw_json.class_v`), records every active SECURITY TFR except 6/0100 as already alerted, without pushing (41 SECURITY TFRs in the list on 2026-10-18, some from 2015); gives up waiting after 2 h | — |
| `tfr_security_widen_corrections` (2026-10-18, next relay; once ever, marker `tfr-security-widen-2026-10-18`) | `tfr-alert` + `hot-alerts`, plain ntfy, no Pushover: one "CORRECTED:" alert for 6/0100 Palm Beach once it is in the hot tier (`security_residence`) and its window is known; recorded in the TFR dedup; dropped if it leaves the list; gives up after 24 h | 4 |
| `vip_cutover_baseline` (2026-10-14, once ever, marker `pusher-vip-cutover-2026-10-14`, present live) | none: recorded the VIP TFRs active at cutover as already alerted, without pushing | — |
| `vip_window_corrections` (next relay; once ever, marker `pusher-vip-window-fix-2026-10-15`) | `tfr-alert` + `hot-alerts`, plain ntfy, no Pushover | 4 |
| `push_cps_update` | `cps` | ~~3~~ (corrected 2026-10-15: 3 / 4 / 5 for GREEN / YELLOW / RED; no Pushover) |
| `push_wx_change` (METAR primaries KDCA/KIAD/KBWI; ≥ 10 kt or ≥ 45° change, or a routine update at most hourly while any has wind; suppressed if METAR > 1200 s old or 3 failures) | `wx-alerts` p3, or `hot-alerts` via `hot_push` at ≥ 30 kt | 3 / 5 |
| `push_flight_watchlist_landings` (periodic landing dedup) | `flight-alerts` (2026-10-20: `bellwether-alerts` for a bellwether entry, `shared/watch_topic.py`) | 4 |
| `push_watchlist_retries` (unfired `watchlist_history` rows < 15 min old) | ~~`flight-alerts`/`train-alerts` + `dispatch`~~ ~~(corrected 2026-10-15: `flight-alerts` for flights, `train-alerts` for every other entry type, vessel and drone included, + `dispatch`; the vessel case is a code bug, `:639`)~~ (corrected 2026-10-16: `flight-alerts` / `vessel-alerts` / `drone-alerts` / `train-alerts` by entry type, same topic, title prefix and noun as the original send, + `dispatch`; ~~`pusher/main.py:641`~~ `pusher/main.py:839-887` (2026-10-25)) (2026-10-20: the topic comes from the row's watch entry through `shared/watch_topic.py`, so a bellwether retry goes to `bellwether-alerts` with no `dispatch` copy) | per event |
| `send_test_alert` (admin trigger `push_test_alert`, ~~`poller/main.py:436`~~ (corrected 2026-10-25: `:437`)) | caller-chosen, default `ops-health` | caller-chosen |

**VIP TFRs (2026-10-14).** FAA `type: "VIP"` decides what is VIP. Each VIP
TFR alerts once, with its own FAA text and its active window (UTC + ET), and
again only if the FAA changes it: the dedup is forward-only `should_push` on
the TFR id + its FAA text + the FAA mod time, never a narrative or a stamp.
There is no hourly re-fire. ~~(hourly active-VIP-TFR re-push)~~ (corrected
2026-10-15: the periodic re-push ended 2026-10-14.) No weather appears in any
VIP output.

**VIP windows (next relay).** The FAA list feed carries no times, so every
VIP push since the cutover read "Active ? to ?" (live 2026-10-15: 0 of 8 VIP
`tfrs` rows have a window). The staged `poller/fetchers/tfr.py` reads each VIP
TFR's FAA detail record (UTC `dateEffective`/`dateExpire`, plus each area's
schedule window), fetched once per (NOTAM, FAA mod time). The push then shows
the window, the area windows when there is more than one, or "Active window
not published by the FAA yet". `vip_window_corrections` sends each VIP TFR
that was pushed with "? to ?" and is still active one alert headed
"CORRECTED TIMES" at p4 on `tfr-alert` + `hot-alerts`, without Pushover. It
waits for the poller to fill the window, drops TFRs that expired or left the
list, gives up after 2 h, then writes its marker. The TFR dedup is untouched.

**TFR widening (2026-10-18, next relay; operator decision).** 6/0100 Palm
Beach (type SECURITY, 'NTL DEFENSE AIRSPACE', 49 USC 40103(b)(3), 2026-10-20 to
2027-10-20) was stored `is_vip=0` with no window and never pushed. Now
`poller/fetchers/tfr.py` fetches the FAA detail record for every VIP **and
SECURITY** TFR (once per NOTAM + FAA mod time; a failed refresh keeps the last
parsed detail) and stores the window, the area windows and the area geometry
(`raw_json.areas_geo`, `common/tfr_geo.py`). The push is tiered (operator,
2026-10-18). Hot tier, VIP-class p5 with `hot-alerts` and Pushover: type VIP
(`vip_type`); type SECURITY whose list or detail text carries presidential
language (`security_presidential`; the "PRESIDENTIAL THREAT PROTECTION ACT"
UAS boilerplate is ignored); type SECURITY at a protected residence
(`security_residence`: `PROTECTED_RESIDENCES` in `poller/fetchers/tfr.py`,
maintained by the operator, seeded with Palm Beach, FL and Bedminster, NJ;
matched on the detail record's city + state, the list description, or an area
centre within 3 nm, no external lookup); type SECURITY whose FAA facility is ZDC
(`security_zdc`: stadiums and events included, for their effect on
DCA/IAD/BWI); and, as before, any other type whose list text matches a VIP
pattern (`vip_text`). P3 tier, `tfr-alert` only: type SECURITY whose only
reason is the legal basis -- 49 USC 40103(b)(3), 'NTL/NATIONAL DEFENSE
AIRSPACE', 14 CFR 99.7 or "99.7 SPECIAL SECURITY INSTRUCTIONS" (TfrNot/codeType
99.7 counts; `security_legal_basis`). A SECURITY TFR with none of these (a
stadium outside ZDC with no legal-basis text) gets the window treatment only.
The first reason is stored in `tfrs.vip_push_reason` (migration 0081), all of
them in `raw_json.vip_push_reasons`. `is_vip` keeps its old meaning for the
briefs and route impact. ZDC is decided by the record's own facility; only a
record with no ARTCC facility (nationwide FDC NOTAMs) falls back to a coarse,
over-inclusive box around ZDC on its area centres, then to the state/city text
(DC, MD, VA, DE). Live check 2026-10-18 18:46Z: every one of 10 sampled
SECURITY TFRs cites 40103(b)(3) and 99.7, so almost every new SECURITY TFR
nationwide pushes: at p3 on `tfr-alert` outside ZDC, at p5 inside ZDC or at a
protected residence. Push text: "<VIP|SECURITY>
TFR <id>: <FAA text>", a "Why:" line in words (absent for a plain type-VIP TFR,
whose 10-14 text is unchanged), the UTC + ET window, and each area window when
there is more than one or the one differs from the overall window. Dedup
unchanged: TFR id + FAA text + FAA mod time.

**Test alerts.** ~~`poller/main.py:436-446` resolves the `push_test_alert`
trigger as `success` whatever `send_test_alert` returns, so a failed send is
recorded as a success (code bug, open; live `trigger_log`: 320 success,
3 failed).~~ (corrected 2026-10-25: fixed 2026-10-15 -- `poller/main.py:447-451`
resolves the trigger `failed` ("ntfy and Pushover both failed") when
`send_test_alert` returns false; live `trigger_log` 2026-10-25 15:51Z:
397 success, 3 failed.)

## 5. Watchlist OOOI events (poller, `src/poller/main.py`)

Authority rules live in `common/db.py::_oooi_authority_check` and gate the
assertive phases `off`/`on`/`in`:

- FIDS never asserts a phase (enrichment only: gate and baggage). FIDS is
  also never a tail or identity source.
- **ADS-B never asserts `on` or `in`** (`_OOOI_ADSB_SOURCES` = `adsb`,
  `local_adsb`, `dump1090`), 2026-10-05.
- **`tfms_airline` is denied `out`/`off` at an SMES origin and `on`/`in` at
  an SMES destination** (`_SMES_AIRPORTS` = KDCA, KIAD, KBWI): SWIM surface
  observation beats airline-posted times there; elsewhere airline times
  still count.
- Inference (tier 0: `schedule`, `schedule_inference`) may never assert.
- Local receivers assert only when SWIM is down (no SWIM push feed fresh
  within 900 s) and the same receiver already held a track on the entry.

Push labels: `pre_departure → off` seen from ADS-B is labelled
"first seen airborne (takeoff not observed)", p4 (~~`:1094`~~ ~~`:1098`~~ (corrected 2026-10-25: `poller/main.py:1106`)).

**Which flight pushes are p4/p5 (operator 2026-12-09).** Only the actual milestones and active events page:
OUT p4, OFF p5, ON p5, IN p4 (whichever source advances the phase), the TFMS inbound check
(`tfms_track_approach`, once per leg, normally 10-25 min out) p4, and an airborne/unknown TFMS diversion
(`tfms_diversion`) p4, beside the existing diversion, destination-change, cancellation and first-TBFM-ETA
milestones. Time and position updates stay p3 (`tfms_ooooi` airline time moves, FDPS/meter-fix approach
notes, route re-files). Why landings were p3 before: TFMS airline times are tier 40 and usually took the phase
lock first, so the poller's same-phase write was rejected by the authority gate and its OUT/OFF/ON/IN push never
fired; the only push was TFMS's "OOOI update" at p3 (4 days to 12-09: one `oooi_off`, no `oooi_on`/`oooi_in`, 30
`tfms_ooooi` at p3). `tfms_parser._handle_flight_times` now fires the milestone for the phase a message advances,
with the poller's wording and priorities, once per phase. A TFMS airborne diversion asked p4 but
`tfms_flight_route` is a p3 status rule (push_policy passes only a requested 5 through); it now goes out as
`tfms_diversion`. During a SWIM catch-up, `common.swim_catchup` still lowers the approach push one level.
**Departure overdue (db64018, deployed — poller image built 17:46Z):** at
scheduled departure + 90 min with the entry still `pre_departure`,
`_departure_overdue_check` asks ACARS, then FDPS, then TFMS airline times;
a confirming source moves the phase to `off` through
`update_watchlist_oooi_phase_authoritative` and pushes "OFF -- <source>; not
seen by ADS-B" (p4); otherwise it pushes "departure overdue -- not observed
90+ min after scheduled departure; no OFF asserted" (trigger
`departure_overdue`, p4) and leaves the phase. The old schedule-inferred
OFF is gone. ~~The schedule-based **IN** inference remains, requires ACARS
`on`/`in` confirmation (FIDS cannot confirm it), and writes through
`db.update_watchlist_oooi_phase` (not the authority-gated writer).~~
(corrected 2026-10-16: OOOI authority is hard-set to SWIM for every writer.
The schedule-based **IN** inference still requires ACARS `on`/`in` agreement
but **never writes the OOOI phase**: it records the inferred phase once per
entry in the `watchlist_history` row only (`oooi_in_inferred`,
`event_detail.inferred_phase="in"`, `asserted=false`, `source=
"schedule_inference"`; push text "IN (inferred, not asserted)", p4) and the
asserted phase is left to the SWIM surface/airline parsers (SMES/TFMS) and
the gated ACARS path. The poller OOOI block (`_check_flight_airplanes_live`)
and the sweep-time ACARS phase (`sweep_landed_flights`) now write through
`update_watchlist_oooi_phase_authoritative` naming their confirming source
(`acars` or `fdps`), and the OOOI block fires only when the gate accepted
the write; `db.update_watchlist_oooi_phase` itself requires a `source` and
delegates to the gate, so no caller can write a phase without naming one.
The gate's rules apply to all of them: FIDS and inference never assert;
ADS-B never asserts ON or IN; a source below the lock holder's tier cannot
overwrite a SWIM-asserted phase while SWIM is live. Tests:
`tests/poller/test_oooi_writers_gated.py`.)

### Bellwether routing and the ATC-callsign relink (2026-10-20, next relay)

Every trigger in this section goes through `watchlist_event_hit`; for a
bellwether entry (permanent record `alert_topic`, `shared/watch_topic.py`) it
reaches `bellwether-alerts` only, never `flight-alerts` or `dispatch`. One new
trigger, `atc_callsign_relink` (p3, bellwether entries only): the daily
route-continuity pass (`common/callsign_lookaside.relink_by_route_continuity`,
run by the poller `flight-cleanup` skill) moved the public number's ATC-callsign
link -- the old callsign absent on the route 2 consecutive UTC days, exactly one
new same-carrier callsign in its +/-30 min slot on both days. Dedup: the
watchlist content hash (old + new callsign). Links learned from FIDS leg matches
push nothing.

### Identity and inbound triggers (2026-10-13/14)

These go through `watchlist_event_hit`, so they reach `flight-alerts` +
`dispatch` (2026-10-20: `bellwether-alerts` alone for a bellwether entry). None
of them writes an OOOI phase.

| `watchlist_trigger` | Fires when | Priority | Dedup |
|---|---|---|---|
| `fdps_tail_change` | FDPS shows a different aircraft address on this flight and `decide_tail_change` accepts it; the watch is repointed | 4 | per change |
| `fdps_tail_change_rejected` | a candidate tail was not accepted (reason in the body) | 3 | once per (watch, candidate hex), `PushDedup("fdps_tail_guard")` |
| `tdes_tail_change` | for a watch departing DCA/IAD/BWI, the TDES departure clearance links by GUFI to an FDPS plan whose aircraft address differs, and the guard accepts it; checked at most every 10 min per watch | 4 | per change |
| `tdes_tail_change_rejected` | as above, not accepted | 3 | as for FDPS |
| `inbound_on_time`, `inbound_at_origin` | from 6 h before the watch's scheduled departure, the assigned tail's inbound leg into the origin is on time or already in | 2 | one push per status transition; content = status + inbound instance key, never times or slack |
| `inbound_late_beyond_turn`, `inbound_diverted`, `inbound_cancelled` | the inbound will not make the turn for its airframe class, diverted, or cancelled | 4 | as above |

Tail sources are SWIM only: FDPS, the TDES-linked FDPS plan, TBFM, TFMS.
`unknown` inbound status (usually an inbound outside DC FDPS coverage) is
logged, not pushed. In 1491bf5a both the inbound tracker and the TDES check
needed the watch's own `scheduled_departure`, which 13 of the 16 live flight
watches lack (the three added 2026-10-15 00:41-00:43Z carry one); neither has
fired yet (live 2026-10-15: no `inbound_*` or `tdes_tail_change*` rows in
`watchlist_history`). In the next relay they fall
back to today's TFMS/FDPS instance when it is unique (`_watch_sched_dep`).
Also in the next relay, a TDES-accepted repoint is recorded with
`hex_source='tdes'` (it was stored as `fdps`).

Other `watchlist_trigger` values in the code: `identity_resolved`,
`identity_mismatch`, `identity_mismatch_reg`, `oooi_<phase>`,
`oooi_in_inferred`, `oooi_off`, `oooi_seeded_at_add`, `diversion`,
`fdps_fh`, `fdps_cl`, `fdps_th_approach`, `fdps_th_meterfix_approach`,
`fdps_cancelled`, `fdps_destination_change`, `fdps_status`, ~~`fids_update`~~ (retired 2026-10-18, next relay: replaced by `gate_assignment`; 21 of its 40 pushes in 30 days carried a FIDS status word),
`smes_oooi`, `tdes_departure`, `tdls_clearance`, `tbfm_sequenced`,
`tfms_*` (tmi, tmi_update, ooooi, departure, arrival, amendment, edct,
reroute, flight_route, flight_create, flight_schedule_activate,
flight_plan_cancellation, oceanic_report, track_approach), `acars_<type>` (2026-10-18, next relay: its detail carries `acars_flags`, see the next paragraph),
`watchlist_proximity`, `train_sweep`, `vessel_position`.

**Gate / baggage assignments (2026-10-18, next relay -- superseded 2026-10-25: live, 231 `gate_assignment` rows; operator decisions).**
Trigger `gate_assignment`, p3, `flight-alerts` + `dispatch` through
`watchlist_event_hit`. Evidence from SWIM TDES (`parkingGate`, departure; ingest),
ACARS (airframes.io, Jumpseat, local -- the acars-watcher forwards parsed gate
announcements to `POST /api/v1/gate-observations/acars`), the AeroAPI fallback
and MWAA FIDS (poller) goes into `gate_baggage_observations` (migration 0079);
`common/gate_assignments.py` resolves one value per leg, side and field --
precedence SWIM > ACARS > AeroAPI > FIDS, a lower tier never replaces a live
higher-tier value, same-tier disagreement is `conflicting`. The poller's flight
sweep (`_check_flight_gates`) pushes a CHANGED, KNOWN resolved value: arrival
gate (terminal in the text), arrival baggage claim, departure gate, each its own
slot (`event_detail.slot`). Dedup: `PushDedup("gate_assignment")` per watch and
slot, keyed on a hash of leg + side + field + value + status only (never a time
or a source; a TDES clearance push that already named the gate marks the slot).
No push for `unknown` or `conflicting`. The text carries the value, our status
(`provisional` when not observed) and the source tier -- never a FIDS status
word or time. LADD-listed legs are dropped before storage. AeroAPI: called only
when no SWIM/ACARS value exists for a watched leg's arrival gate (or a non-DC
baggage claim), at most twice per leg (~45 min before ETA, after ON), daily cap
`AEROAPI_GATE_DAILY_CAP` (default 50), ledger `aeroapi_gate_calls`.
~~FIDS `fids_update`: gate/baggage/status push from `_check_flight_fids`, read
from the arrivals board even at the watch's origin~~ (2026-10-18: FIDS writes
evidence only; the origin side reads the departures board).
2026-10-19 (Gate-1b, operator): the push text no longer repeats the watch's own
callsign after the title. ~~Title `FLT UAL1627: UAL1627 arrival gate C10 at DCA
(provisional) [MWAA FIDS]`~~ -> `FLT UAL1627: arrival gate C10 at DCA
(provisional) [MWAA FIDS]` (`push_text` in `common/gate_assignments.py` leaves the
flight out when it is the watch's identifier, same string or the same flight in
IATA/ICAO form; a different operating flight is still named). The bodies lose
the repeat too. The word `provisional` is unchanged (operator has not decided).
The 60-character title cut still applies (the source label can be cut short).

**ACARS type flags (2026-10-18, next relay).** `common/acars_flags.py`
(byte-identical copy in `src/acars_watcher/`) labels each ACARS/VDL2 message,
deterministically from label, sublabel, direction and text shape, with any of
`oooi`, `eta`, `gate_assign`, `gate_request`, `baggage`, `weather`, `atis`,
`cpdlc_adsc`, `maintenance`, `position_report`, `free_text`,
`tfr_notam_mention`, `diversion`, `tfr_area`. The ingest writer
(`local_airspace.py`) stores them in `acars_messages.acars_flags` (migration
0081) and adds them as `acars_flags` to the detail of the `acars_<type>`
events it already fires (same `flight-alerts` + `dispatch` topics; no new
topic, no new push). `oooi` is a label only: it never asserts a phase, which
stays with `update_watchlist_oooi_phase_authoritative` on the gated paths.
TFR ties use the stored `tfrs.raw_json.areas_geo` (VIP and SECURITY TFRs only;
other TFR types have no stored geometry, so only the text rule applies to
them): `tfr_notam_mention` = the text names a TFR/NOTAM/restricted area, or
DIVERT/HOLD with a position within 30 nm of an active TFR area; `tfr_area` = a
watched flight's position report inside an active TFR area (lateral only).
The acars-watcher adds the flags to its `flight-alerts` title in braces
(`{oooi}`), and since 2026-10-18 reads the dumpvdl2-nested registration
(`vdl2.avlc.acars.reg`), so local UDP matches can fire at all; its log lines
carry counts and flags, never a registration.

**ACARS flag pushes (2026-10-18, next relay).** For a WATCHED flight,
`local_airspace._flag_pushes` turns two flags into `watchlist_event_hit` pushes
(`flight-alerts` + `dispatch`): `acars_tfr_area` (position inside an active TFR
area; body "<callsign> inside active TFR <id>" + the TFR's window, UTC + ET)
and `acars_diversion` (body "<callsign> ACARS: diverting to <dest>", or
"destination not stated"). Priority 4, or 5 when the entry is VIP-listed
(`shared/vip_listed.py`: a `permanent_flights.json` entry whose route_name is
VC-25A, VC-25B, C-32, C-37, C-40, C-40C or E-4B, or whose notes mention
AF1/AF2/SAM/Nightwatch; read from the file where it is mounted, else from the
permanent-tier `watchlist_entries` row the poller copies from it -- ingest-core
does not mount the file). Dedup on content only, `PushDedup("acars_flag_push")`:
(watch id, TFR id) and (watch id, new destination). The body and detail carry
no position, registration, hex or message text. Unwatched flights never push;
OOOI phases are untouched.

## 6. Poller skills

| Skill | Topic | Priority | Notes |
|---|---|---|---|
| `ops_brief.py` | `dispatch-debriefs` + `ops-brief` | 3 | hourly |
| `weekly_summary.py` | `dispatch-debriefs` + `dispatch-ops` | 3 | docstring says `ops-brief` — wrong |
| `daily_brief.py` | **none** | — | writes `daily-brief.txt` only; docstring claims `ops-brief`; no timer |
| `freshness_audit.py` | **none** | — | writes `freshness-audit.txt` only; docstring claims `ops-health`; timer daily 06:00 America/New_York (10:00Z while EDT) |
| `ep_advance_brief.py` / `ep_advance_venues.py` | `ep` / `ep-advance` | 3 / 4 | |
| `route_impact.py` | `hot-alerts` | 5 | ~~VIP TFRs only, dedup on VIP TFR IDs~~ (corrected 2026-10-15: DC-area VIP TFRs only; one alert per VIP set, forward-only dedup on the VIP TFRs' ids + FAA text; the message leads with each TFR's window (UTC + ET; area windows in the next relay); plain ntfy, no Pushover) |
| `tfr_enrichment.py` | ~~`tfr-alert` + `hot-alerts`~~ none | — | ~~VIP only, `hot=True`~~ (corrected 2026-10-15: since 2026-10-14 `build_inputs()` sets every TFR `vip: False`, so the skill makes no VIP model call and no push; it writes its summary to the DB only) |
| `osint_monitor.py` | `osint-alerts` | by score | 900 s skill |
| `cps_recompute.py` | none (pusher sends `cps`) | — | |
| `feed_db_integrity_check.py`, `ingest_feed_watch.py`, `pull_path_verify.py` (p4 fail / p1 ok), `nms_v240_post_deploy_check.py`, `faa_cifp_pull.py`, `faa_cifp_parse.py` | `ops-health` | — | |
| `board_sweep.py` | `hot-alerts` p5 (`email=True`), `ops-health` p3 (dormant agent session), `dispatch` | 3–5 | |
| `dispatch_desk_memo.py` | `dispatch` | 2 | |
| six `*_daily_watch.py` | `ops-health` (cross-link auto-promote) + `send_run_status` | 2 | |

## 7. Standalone scripts

All post to `ops-health` unless noted; no retry. Root-run scripts
(`watchdog.sh`, team liveness, cert renewal, lockdown, restore-network)
execute from the installed copies in `/usr/local/libexec/ctdc/`; the seven
root scripts named in §1 publish with the `root-alerts` token.

| Script | Topic / priority | Notes |
|---|---|---|
| `watchdog.sh` (root timer `corporatetraveldc-watchdog.timer`, 90 s) | `hot-alerts` p5 when `pihole-FTL`/`cloudflared`/`tailscaled` need a restart (alert-only without `--allow-system-restart`); `ops-health` p3→p2 around automatic restarts of `web`/`poller`/`pusher` (300 s cooldown), "Restart Suppressed" p3/p2 during the cooldown; CRIT feed staleness alert-only ("Warning", p2) | Since 2026-10-14: the repeating alerts (Warning, Restart Suppressed, System Restart Needed) are sent once per distinct problem (key = title + issue names with ages stripped; cleared when healthy); REST feeds `nws`/`notam`/`amtrak` are ignored while their push feed is current; the DNS check asks the local resolver for an answer (the `dns-stack-ready.target` it used to check does not exist). Does not write `watchdog-last-run.json` (absent, re-checked 2026-10-15), so `GET /admin/watchdog/status` always reports unavailable |
| `tmp-headroom-guard.sh` (user timer `corporatetraveldc-tmp-headroom-guard.timer`, 5 min; 2026-10-14) | `ops-health` p4, once per distinct problem (key = names of the largest `/tmp` entries, never sizes or times), cleared when healthy; only when `/tmp` is still under 10% free after reclaiming this user's stale test DBs, old pytest dirs and 24 h-old mktemp entries | `--dry-run`, `--status`; log `/var/lib/corporatetraveldc/tmp-headroom-guard/guard.log` |
| `claude-login-expiry-check.py` (user timer `corporatetraveldc-claude-login-expiry.timer`, daily 13:00Z / 09:00 ET; 2026-10-15) | `ops-health` p4, ONCE per login, at the first daily check with <= 48 h left (so 24-48 h before the Claude Code refresh token expires; 28-day lifetime from sign-in, not extended by renewals); key = the login's own expiry, cleared by a new sign-in. Reads only `refreshTokenExpiresAt`, never a token | `--status`; log `/var/lib/corporatetraveldc/claude-login-expiry/check.log` |
| `team-liveness.sh` authority hold (root timer, hourly; 2026-10-15) | `ops-health` p4, once per hold episode (marker `team-liveness/authority-hold`, cleared when nothing is held): an inert action was due but the network was not verifiably live and no lockdown + signed `liveness` approval existed; nothing changed | `team-liveness.sh --status`; `board-signer-ctl.sh liveness-approval NAME ACTION SINCE` |
| `demo-isolation-check.sh` (run by `scheduled-integrity-sweep.sh`, 15 min; 2026-10-16) | `ops-health` p4 "DEMO ISOLATION CHECK FAILED", every sweep while the finding stands (no cooldown: the sweep's own OK/FAILED state file is the record) | Live demo/production database boundary: a RUNNING demo container (`corporatetraveldc-demo-api`, `corporatetraveldc-runner-demo`, or any container with `DISPATCH_ROLE=demo`) mounting `corporatetraveldc-pgsql-sock`, `/var/lib/corporatetraveldc` or `/etc/corporatetraveldc/svc`, or carrying the env NAME `DISPATCH_PG_PASSWORD`; a demo application session or a `demo`/`demo_owner` role on the production instance; on the demo instance a superuser other than `demo_owner`, a `dispatch` role, or a table outside the six demo tables (+ `schema_migrations`). Findings name containers, roles and tables, never a value. A demo instance that is not running is reported, not failed (relay 1). Also fails the sweep (exit 1, state file `FAILED`) |
| `healthcheck-ping.sh` (user timer `corporatetraveldc-healthcheck-ping.timer`, 5 min; 2026-10-15) | **external**: healthchecks.io (not ntfy). Success ping when local `/healthz` is ok, `/fail` otherwise (2026-10-18, next relay: optional enrichment feeds -- `dca_fids`, `iad_fids`, `ingest.failover.OPTIONAL_FEEDS` -- go to `/healthz`'s own `optional_stale` list and never change its status, so a stale MWAA scrape no longer sends `/fail`; `/api/v1/feeds` rows carry `optional`, and `ingest_feed_watch` reads it); healthchecks.io itself alerts the operator when pings stop, which covers the box being offline (ntfy cannot: it runs on the box). Set the check's period 5 min, grace 10 min | ping URL in `~/.secrets/healthchecks_ping.url` (0600, untracked), passed to curl on stdin; `--dry-run` |
| `thermal-ingest-guard.py` | ~~p5~~ p4 LOCKDOWN shed (2026-12-07), ~~p4 tier-1 shed,~~ p5 RESTORE FAILED, p3 verified restore; 2026-12-07: p4 soft tier (new heavy jobs queued), p3 soft tier cleared, p5 degraded (load1 >= 48, once per episode), see `LOAD_BUDGET.md` | (corrected 2026-10-15: since 2026-10-13 it is a load guard: LOCKDOWN only at load1 ≥ 40, and temperature never sheds, so the tier-1 shed and its p4 alert can no longer fire.) The action silences other publishers; see `DATA_SOURCES.md` §9 |
| `runner-health-watchdog.sh` (5 min; ~~`*:0/5`~~ `*:02/5` from 2026-10-19, next relay) | ~~`hot-alerts`~~ `ops-health` p4 auto-restart / p5 failed restart (30-min cooldown), `X-Email` relay | skips at guard tier 2 |
| `failover-kickover-guardrail.py` (5 min; ~~`*:0/5`~~ `*:01/5` from 2026-10-19, next relay) | ~~p4,~~ p5 on push+REST double failure for `nws`/`notam` (force-fires a `refresh_feed` trigger) | (corrected 2026-10-15: there is one alert, p5; the p4 was never sent, it is only the helper's unused default. Coverage is `nws`, `notam` and, since 2026-09-06, `amtrak`. Since 2026-10-14 the forced trigger is written into the poller's `corporatetraveldc-triggers` volume; the host `/run` directory it used before was never seen by the poller, so its triggers had been dead since 2026-09-18. Live 2026-10-15: no `trigger_log` row left unresolved) |
| `lockdown.sh` / `restore-network.sh` | `hot-alerts` p4 / `ops-health` p3 | `root-alerts` token |
| `threat-initiate.sh` / `threat-resolve.sh` | `hot-alerts` p5 / `ops-health` p3 | `root-alerts` token |
| `renew-tailscale-cert.sh`, `restart-stack.sh` | p3 | same priority for success and failure; `root-alerts` token |
| `container-mem-watch.sh`, `scheduled-ingest-restart.sh`, `nextcloud-health-check.sh`, `scheduled-integrity-sweep.sh` (p5: "BUILD PROVENANCE FAILED", "INTEGRITY SWEEP FAILED", "AUDIT CHAIN BROKEN", "ENV QUOTING REGRESSION"; p4: "DEMO ISOLATION CHECK FAILED", added 2026-10-16, see its own row above), `sdr-crashloop-guard.sh`, `claude-md-drift-daily.sh`, `ntfy-topic-count-watchdog.sh` (warn > 140) | variable | (2026-10-19, next relay: same thresholds and alerts; `container-mem-watch` reads the kernel journal from a saved cursor and publishes its one `podman stats` snapshot, which `scheduled-ingest-restart` reads when <= 150 s old -- ~~one `podman stats` per ingest service, 7 per run~~ -- else one `podman stats` per run) |
| `brief-fallback-monitor.sh` (hourly at :50) | `max`, topic `BRIEF_FALLBACK_TOPIC` (default `ops-health`; not overridden live) | (2026-10-14) fires only when a brief fell back on its LATEST run, with a short narrative: which briefs fell back, each brief's fallbacks over the last 6 runs, and whether the trend is improving, worsening or steady. The old "≥ half the window" rule kept paging for hours after the model recovered (2026-10-19, next relay: same rule and window; each run reads only the entries after a per-unit journal cursor and keeps a small per-unit outcome history, ~~`--since "2 days ago" -n 1000` every hour~~). (2026-10-20, next relay) The summary and alert text add `lanes 24h long=N hot=N skipped=N` per brief from `src/common/brief_lane.py`'s one-line lane log: `hot` = promoted to llama's second slot on long-runner contention, `skipped` = no lane within 600 s (exit 75). Skips write no "brief generated" line, so before this they never reached the monitor (the hourly ops-brief skips of 2026-10-20 14:15-19:15Z) |
| `swim-session-health-watch.sh` (5 min) | p4 "SWIM session health: DEGRADED" | summed keep-alive failures ≥ 15 per sample, sustained 600 s, 1800 s cooldown (2026-10-19, next relay: same thresholds; reads only the journal entries after a saved cursor for the 8 `corporatetraveldc-ingest-*` units by exact name -- ~~`-u 'corporatetraveldc-ingest-*' -S <last run>`~~, which mapped 2.5-4.5 GB of journal per run -- via `scripts/lib/journal-cursor.sh`) |
| `dependency-audit.py` (daily timer) | p4 vulnerable packages / p3 could not run (2026-12-26: a missing or crashed pip-audit, or output with no dependency list, now counts as "could not run" even when other targets ran; before, it read as clean, and the venv was broken from about 2026-12-18 after the host Python moved to 3.15) | |
| `backup_freshness.py` (6-hourly timer) | through `unit-failure-notify@` (p4) | exits 1 when backups, the off-box sync, a restore test or an agent snapshot is stale |
| `relay-nudge.py` | default `ops-health` p4 (`--topic`, `--priority`) | used by relays and `uplink_reminder.py` |
| `governor-watch.py` | p3, p5 on FIX FAILED | |
| `dns-anomaly-watch.py` | p4, p5 on anomaly / denylist gap | |
| `dns-anomaly-watch.py` SDK canary (`scripts/sdk_canary.py`, 2026-12-31) | p4 deep-CNAME block of any SDK; p5 for a family name, canary or shared CNAME target (`config/sdk-canary/families.json`); p3 new family names (no email). p4/p5 also by email (`X-Email`, `config.operator_email()`). One alert per name per day, at most 6 a run | |
| `sdk-attribution.py` (user timer `corporatetraveldc-sdk-attribution.timer`, daily 04:20 ET; 2026-10-24) | `approval-gate` p3 via `relay-nudge.py` | once per brand-new SDK/telemetry host and once per host whose top attributed app changed with n >= 15 shared bins; first run and `--backfill-days` seed state silently; reports in `/var/lib/corporatetraveldc/sdk-attribution/`; names hosts and apps only, never a client IP |
| ~~`check-pat-expiry.sh`~~ | ~~`dispatch-alerts` p4/p5~~ | RETIRED 2026-10-14 (`scripts/retired-20261014/`) |
| `sudo-approval-gate.sh` | `approval-gate` | **Deny-only** push (one `Deny` action button); allowing requires `scripts/approve.sh allow <id>` (SSH signature); `db.resolve_approval_request` refuses an unsigned allow |
| `acars-feed-silence-watchdog.sh`, `adsb-feed-silence-watchdog.sh`, `adsb-link-watchdog.sh` | `ops-health` | ~~timers **disabled** (re-checked 2026-10-15)~~ (corrected 2026-10-25: all three user timers are enabled and active -- `acars-feed-silence-watchdog` `*:0/5`, `adsb-feed-silence-watchdog` `*:1/5`, `adsb-link-watchdog` `*:0/5`; `systemctl --user is-enabled/is-active` 15:50Z) (2026-12-26: a channel can be put on hold, `acars-feed-silence-watchdog.sh --hold VDLM "reason"`. A held channel logs its silence and never pushes. When traffic comes back, the script clears the hold and pushes one `<CHANNEL> feed back` message at priority 2. VDLM is on hold from 2026-12-26, because the VDL antenna failed on 2026-12-25.) |
| Not previously catalogued, priorities not reviewed: `net-failover-watchdog.sh` (~~`hot-alerts` +~~ `ops-health` only; p5 alerts, p3 "restored"), `stack-refresh.sh`, `maintenance-dispatch.sh`, `team-liveness.sh`, `skill-grants.sh`, `scheduled-dns-restart.sh`, `scheduled-podman-prune.sh`, `scheduled-llama-restart.sh`, `weekly-external-image-update.sh`, `watchdog-tune.sh`, `second-brain-weekly-dump.sh`, `gui-window.sh`, `cowork-coord-7d-check.sh`, `cowork-coord-24h-check.sh`, `unit-failure-notify.sh` (`ops-health` p4, title "<unit> failed"; `OnFailure=` handler on ~~7 units: tbfm-arrival-enrichment, docs-drift-weekly, weekly-external-image-update, stack-refresh-tripwire, second-brain-weekly-dump, quiet-window-report, codeshare-seed~~ ~~(corrected 2026-10-15: 11 units, tracked and installed: agent-timecard, backup, backup-freshness, backup-restore-test, codeshare-seed, dependency-audit, docs-drift-weekly, quiet-window-report, second-brain-weekly-dump, stack-refresh-tripwire, weekly-external-image-update; tbfm-arrival-enrichment no longer has it)~~ (corrected 2026-10-25: 16 live user units/quadlets carry it: agent-pamphlet-weekly-refresh, agent-timecard, backup, backup-freshness, backup-restore-test, claude-weekly-llama-fallback, codeshare-seed, demo-source-refresh, dependency-audit, docs-drift-weekly, quiet-window-report, second-brain-weekly-dump, semantic-compile-daily, stack-refresh-tripwire, tbfm-arrival-enrichment, weekly-external-image-update; `grep -l OnFailure=corporatetraveldc-unit-failure-notify@` over `~/.config/systemd/user/*.service` and `~/.config/containers/systemd/*.container`)), `rotate-credential.sh`, `serialized-rollout.sh`, `sign-manifest.sh` (`approval-gate`) | | `[UNVERIFIED: per-script priorities]` |

**Schedule and verdict changes (2026-10-19, lean-out L2, next relay).** Same
alerts, thresholds and priorities; only the start minute moves (off the shared
:00/:30 seconds): `failover-kickover-guardrail` `*:01/5`, `runner-health-watchdog`
`*:02/5`, `sdr-crashloop-guard` `*:03/5`, `thermal-sample` `*:04/5` (all ~~`*:0/5`~~),
`board-sweep` `*:06/15`, `tbfm-arrival-enrichment` `*:07/15`,
`ntfy-topic-count-watchdog` `*:08/15` (all ~~`*:0/15`~~), `feed-db-integrity-check`
`*:26/30` (~~`*:0/30`~~; still every 30 min). `stack-refresh.sh --weekly`
(`weekly-external-image-update`): a failed unit OUTSIDE the rollout list (or any
system unit) is now reported in the log and the ntfy summary ("reported-only
drift N") and no longer holds the refresh as an audit finding (~~exit 2, p5
"AUDIT FINDINGS -- updates HELD"~~); the end verdict (p4 "ATTENTION", exit 1)
counts failed units IN the rollout only (~~any failed user unit~~); every other
drift kind still holds. SWIM ingest: during a backlog replay a feed pauses while
load1 >= 30 (`SWIM_REPLAY_MAX_LOAD`), at most 900 s per connection; it logs a
warning and sends no push.

**Transcript leak scan (2026-10-20, next relay).** No ntfy push of its own,
before or after this change. The operator-side callers stop the action instead:
`scripts/pre-push` rejects the push (exit 1), `push-public.sh` exits 6 and
`relay-preflight.sh` fails step 5, now also when the LADD class could not be
checked (the scan runs through `scripts/with-dispatch-env.sh` with
`--require-ladd`; exit 3 = LADD list unreadable). The hourly root unit
`corporatetraveldc-agent-leak-scan.service` has no `OnFailure=`: a leak it cannot
redact, or an unreadable LADD list (piped from `corporatetraveldc-pgsql` by
`agent-leak-scan.sh`), shows only as a failed system unit. A credential file the
running account cannot read is named in the output as "not checked" and does not
fail anything (the root run reads root-only files).

## 8. Push reliability history

- 2026-07-20: intermittent 403s from ntfy with no server-side cause; both
  Python helpers gained 3-attempt retry. Root cause unconfirmed.
- ntfy visitor rate limits raised in `config/ntfy/server.yml` (429s from
  internal traffic collapsing to a few visitor buckets).
- 2026-07-19: `container-mem-watch.sh` / `scheduled-ingest-restart.sh` read
  `NTFY_TOKEN` from the wrong file and silently 403'd — fixed.
- 2026-08-20: approval-gate notifications delivered but not alerting on
  Android (stale notification channel) — fixed by resubscribing; ~~this ntfy
  server has no per-topic ACLs~~ (corrected 2026-10-15: since 2026-10-14 the
  `root-alerts` account has write-only access to `ops-health` and
  `hot-alerts` (operator setup; the ACL itself was not read in this pass)).
- 2026-10-13 (`NTFY_TOPIC_AUDIT_2026-10-13.md`): the seven root scripts had
  published with no token and every send 403'd behind `|| true` (five p5
  "System Restart Needed" pages lost in 30 days); intermittent 401/403s on a
  valid token were real drops, not false negatives; two ~46k-character briefs
  were rejected for size. All fixed 2026-10-13/14 (§1).

---

---

## Superseded (kept for the record)

Text removed or replaced by the 2026-10-06 verification pass against the live system, kept in its original wording for the chronological record. It is **not** current. The evidence for each correction is in `docs/docs-refresh-2026-10-06/CHANGES-data.md`.


### Alert Reference — ntfy topics, triggers, and dedup logic

~~_Compiled 2026-07-20, extended 2026-07-27, **reconciled against live code and live ntfy state 2026-08-19**. This catalogs the ntfy push paths in the corporatetraveldc codebase: what fires it, what topic it goes to, at what priority, and what stops it from spamming. Originally written after a session that fixed FDPS/ITWS/TFMS parsers, added GDP/GS/APTC/GADV/sector coalescing, and found + fixed an intermittent ntfy 403 that was silently dropping alerts — see "Push reliability" at the end. Extended 2026-07-27 to cover the approval-gate topic and every standalone ops script that pushes ntfy directly rather than through the two shared Python helpers below — that surface had grown since the original sweep and had never been swept the same way._~~

> ~~**Scope honesty (2026-08-19).** Earlier revisions of this file described themselves as "a full sweep of every ntfy push in the codebase." They were not, and the claim was doing real harm — it made the catalog's silence about a publisher read as evidence the publisher didn't exist. The per-parser / poller-skill / standalone-script sections below are accurate for the paths they cover, but roughly a dozen-plus additional live publishers were never listed. They are now enumerated in **"Publishers this catalog previously missed"** near the end of this file. Treat that section plus the sections above it as the catalog; treat neither as a guarantee of completeness. The reliable way to enumerate publishers is a fresh grep for `send(`, `send_dual(`, `fire_family_alert(`, `_fire_ntfy_dual(`, `ntfy_send`, `ntfy_alert`, and raw `curl`/`urllib`/`requests.post` against the ntfy base across `src/` and `scripts/` — this pass did exactly that, and cross-checked the result against 12 hours of `/var/lib/ntfy/cache.db`.~~

> ~~**Line-reference re-verification, 2026-08-23 (live-system-first pass).** Every code line number in this file was re-checked against the current tree.  **Follow-up, later the same day: that sweep missed two, now fixed.** The topic index's `vessel-alerts` row still cited `shared/watchlist.py:187-193` for the vessel branch (those lines are now inside `resolve_flight_identity()`'s FAA-registry lookup — the branch moved to `:371-381` when that function was extracted on 2026-08-22) and `web/routes/watchlist.py:425` for the vessel add (actually `:444-445`). Read "every line number was re-checked" as "most were"; re-derive with `grep -n` rather than trusting any figure here.  Four groups had drifted and are corrected inline: the entire `thermal-ingest-guard.py` entry (all four alert line numbers *and* all its thresholds — that script was redesigned the same day), the three `tfms_parser.py` `fire_family_alert()` call sites, `local_airspace.py`'s `_fire_ntfy` sites, and the `poller/main.py` / `web/main.py` / `sector_coalesce.py` references. The "Publishers this catalog previously missed" tables were checked line-by-line and were **exactly** right (all 12 poller skills, all four non-poller Python services, all the standalone-script priorities including the six corrected on 2026-08-19). Also re-confirmed unchanged: `daily_brief.py` and `freshness_audit.py` still contain no ntfy code beyond their (still wrong) docstrings; `ntfy-container-alert.service` still does not exist on this host; `NTFY_FALLBACK_URL` is still unset in both env files and the ntfy Quadlet still publishes only `2586:2586`; `/var/lib/corporatetraveldc/watchdog-last-run.json` still does not exist, so `/admin/watchdog/status` still always reports `available: false`.~~

> ~~**2026-08-11 addendum — read this first.** The per-parser catalog below is the 2026-07-27 sweep and remains accurate for the paths it covers, but it **predates the escalating family-alert rollout (2026-08-02/03)**, which changed how SWIM-parser alerts reach ntfy:  - New topic families with per-zone siblings: `tfms-alerts`/`tfms-<zone>`, `tbfm-alerts`/`tbfm-<zone>`, `fdps-alerts`, `itws-alerts`, `aim_fns-alerts` (zones: zny, zdc, zid, zob, zatl, zhu, zla, zse) — all routed through `shared/sector_coalesce.py::fire_family_alert()`, escalating-only, with a per-topic throttle (default 60 s min interval), per-topic enable/sanitize switches, and per-(feed, sector) escalation thresholds. The *settings* (enable/throttle-interval-override/sanitize/ escalation-threshold-override) are JSON-persisted to `/var/lib/corporatetraveldc/sector_coalesce_silence.json`; the throttle's live "last fired" clock is a SEPARATE file, `/var/lib/corporatetraveldc/sector_coalesce_throttle.json` (added 2026-09-04 -- see `docs/ALERT_ARCHITECTURE.md` §2 Layer 1 for why the clock needed its own cross-process-shared file). Admin API: `GET/POST /api/v1/sectors/topic/{topic}[/throttle|/enabled|/sanitize]` (`web/routes/sectors.py`). Design rationale: `docs/ALERT_ARCHITECTURE.md`. **Note (2026-08-19): the per-topic enable/throttle/sanitize switches only govern topics fired through `fire_family_alert()` — they are consulted in exactly one place (`sector_coalesce.py:301-309`) and neither `ntfy_push.send()` nor `watchlist._fire_ntfy_dual()` checks them. See ALERT_ARCHITECTURE.md §1 for the full scope caveat.** - **CORRECTED 2026-08-19: `stdds` IS wired.** The "deliberately not wired (no alert-worthy criteria defined yet)" line above was true when written and became stale on 2026-08-03. `src/ingest/parsers/smes_parser.py` now has four live `fire_family_alert("stdds", ...)` call sites — PCT track-count trend (`smes_parser.py:390`, feed_name `stdds`, `zone_split=False`), ASDE-X surface congestion (`:584`, feed_name `stdds_surface`), SafetyLogicHoldBar incursion (`:902`, feed_name `stdds_safety`, `escalating_only=False`), and taxi-phase (`:1047`, feed_name `stdds_taxi`) — three of the four fronted by a 300-second `PushDedup` (`_STDDS_PCT_DEDUP`/`_STDDS_SURFACE_DEDUP`/ `_STDDS_TAXI_DEDUP`, `smes_parser.py:540-542`); the incursion path deliberately has none and is gated on a real bitmask change instead (see the STDDS section below). Live traffic confirmed on `stdds-alerts` and `stdds-zatl` in the ntfy cache. STDDS also uses the only per-*airport* zone split on the platform (`stdds-dca`/`stdds-iad`/ `stdds-bwi` instead of a pooled `stdds-zdc`) — see `docs/ALERT_ARCHITECTURE.md` §6. - `vessel-alerts` now carries vessel add/remove **and position events**: vessel *position* events used to misroute to `train-alerts` (`watchlist_event_hit()` had no vessel branch) — **fixed 2026-08-11** with an explicit vessel branch (`VSL ` title prefix). See `src/shared/watchlist_README.md`. - **TFMS `flightPlanAmendmentInformation` gained content-hash dedup 2026-08-10**: keyed `tfms:amendment:{entry_id}:{route_text}` against the 30-min `_TFMS_ALERT_DEDUP` window, so unchanged rebroadcasts are suppressed indefinitely while a genuinely new amendment fires immediately. It was previously the one TFMS watchlist path with no dedup beyond the generic 5-minute window. - The brief-class pipeline gained `brief-fallback-monitor` (hourly, loud alert on deterministic-fallback degradation, 2026-08-08).~~

> ~~**2026-09-03 addendum — `common/push_dedup.py` was redesigned to forward-only semantics.** Root cause: a watched flight [flight number redacted 2026-10-15] — three unchanged TFMS TMI assignments each re-paged 7× in 42 min, because TFMS rebroadcasts active TMIs every ~5–8 min and the old "content changed OR window elapsed" semantics re-fired on the clock. `should_push(key, content_key)` now fires on first sighting or a genuine content-hash change only; an unchanged hash stays suppressed indefinitely (up to a `max(dedup_secs*10, 7 days)` retention horizon, past which one deliberate slow re-fire occurs). `hot=True` (VIP/POTUS p5) bypasses dedup entirely. The old OR semantics survive under an explicit name, `should_push_periodic()`, reserved for genuinely time-based designs: TTL idempotency guards (the ntfy ambiguous 401/403 guard), constant-content episode gates (fdps proximity, flight landing), and deliberate still-active heartbeats (severe ITWS, feed health, pusher's hourly active-VIP-TFR re-push). Where a per-parser entry below describes a dedup *window* re-firing on elapse, read it against this: only `should_push_periodic()` callers still do that; plain `should_push()` callers are forward-only now. New alert paths should default to `should_push()`.~~

**~~How to read this~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › How to read this

~~Alert paths in this codebase come from three places. Two are shared Python helpers, never a raw `requests.post` in the calling code:~~

- ~~**`shared/watchlist.py` → `_fire_ntfy_dual(domain_topic, title, detail_body, dispatch_body, priority)`** Fires two pushes at once: the full-detail body to `domain_topic`, and a concise one-liner to `dispatch` (the "everything" feed). Used by the ingest-side parsers (FDPS, ITWS, TFMS, TBFM) and the web-side webhooks.~~
- ~~**`common/ntfy_push.py` → `send(topic, message, ...)` / `send_dual(full, concise, ...)`** Single-topic send, or a full+concise pair to two explicit topics (default `dispatch-debriefs` + `dispatch-ops`). Used by the poller-side skills (ops-brief, ep-advance, daily-brief, weekly-summary, freshness-audit, AIM/NOTAM alerts, route-impact, TFR enrichment, OSINT monitor). This is the only one of the three paths with a configured (if currently unused) fallback URL and a 401/403 ambiguous-status guard — see "Push reliability" below.~~

~~The third is **not** a shared helper at all: a dozen-plus standalone ops scripts (`scripts/*.sh`) and `scripts/thermal-ingest-guard.py` each define their own small `ntfy_send()`/`ntfy_alert()` function and hit ntfy with a raw `curl` or `urllib` call. These don't share any code with each other or with the two helpers above — no shared retry logic, no shared fallback, each one independently reads `NTFY_BASE_URL`/`NTFY_TOKEN` (or, in one case, an entirely different token file — see below) and rolls its own `curl -H "Title: ..." -H "Priority: ..."` call. See "Standalone bash/script alerts" below for the full list — this path was not covered in the original 2026-07-20 sweep.~~

~~Both Python helpers retry on failure (3 attempts, 0.5s/1s backoff) as of 2026-07-20 — see the reliability note at the bottom. The standalone scripts do not retry at all; most wrap the curl call in `|| true` or `|| log "warn" ...`, so a failed push there is silently dropped, not retried.~~

~~**Correction 2026-08-19: there is a fourth path, not three.** `src/ingest/local_airspace.py:110` defines its own `_fire_ntfy()` using `requests.post` — in-tree Python, but sharing nothing with either helper above and not a `scripts/` file either. `src/acars_watcher/` and `src/ais_watcher/` each roll their own JSON-payload POST as well. None of these three retry or fall back. Any statement in this doc of the form "all push paths do X" should be read as covering the two shared helpers only.~~

**~~Topic index~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Topic index

| ~~Topic~~ | ~~Fired by~~ | ~~Typical priority~~ | ~~Purpose~~ |
|---|---|---|---|
| ~~`tfr-alert`~~ | ~~fdps_parser (Marine One), tfr_enrichment~~ | ~~3–5~~ | ~~TFR / VIP movement narratives~~ |
| ~~`hot-alerts`~~ | ~~fdps_parser (Marine One only, via tfr-alert not this), tfr_enrichment, route_impact, aim_parser (VIP NOTAMs)~~ | ~~5~~ | ~~VIP-only escalation feed — never fires for routine traffic. (This table lists `hot-alerts` twice; the second row below is the fuller one, covering the non-VIP severe-ops publishers added 2026-07-27.)~~ |
| ~~`nas-alerts`~~ | ~~aim_parser only (**not** tfms_parser — corrected 2026-08-19)~~ | ~~3~~ | ~~Residual NOTAM bucket: IAP / ASDE-X / other NOTAM-D content, fired directly by `aim_parser._fire_notam_alert()`'s third branch at priority 3. **`tfms_parser.py` no longer fires `nas-alerts` at all** — every TFMS path now goes through `fire_family_alert("tfms", …)` (`tfms-alerts`/`tfms-<zone>`) or `watchlist_event_hit`; the only surviving `nas-alerts` strings in that file are stale docstrings. Also NOT metering/proximity since 2026-07-21 — see tbfm-alerts.~~ |
| ~~`tbfm-alerts`~~ | ~~tbfm_parser (meter-fix sequencing) — **fdps_parser no longer, see below**~~ | ~~2~~ | ~~**Added 2026-07-21.** Metering congestion signal. Also fires to a per-sector topic below when the event's controlling facility is one of the 8 tracked ARTCCs. **Corrected 2026-08-19:** FDPS DCA-proximity/watchlist track events were moved off this topic onto `fdps-alerts`/`fdps-<zone>` on 2026-08-03 (`fdps_parser._fire_fdps_nas_alert()` → `fire_family_alert("fdps", "fdps", …)`, `fdps_parser.py:923`); this topic is TBFM-only now.~~ |
| ~~`tbfm-zny` / `tbfm-zdc` / `tbfm-zid` / `tbfm-zob` / `tbfm-zatl` / `tbfm-zhu` / `tbfm-zla` / `tbfm-zse`~~ | ~~tbfm_parser only (corrected 2026-08-19 — fdps_parser moved to the `fdps-*` family)~~ | ~~2~~ | ~~**Added 2026-07-21.** Per-ARTCC copy of the tbfm-alerts push (ZNY/ZDC/ZID/ZOB/ZATL/ZHU/ZLA/ZSE=Seattle), so a sector-specific subscription shows only that sector's metering trend. See `shared/sector_coalesce.py::sector_ntfy_topic()`.~~ |
| ~~`fdps-alerts` / `fdps-<zone>`~~ | ~~fdps_parser (watchlist + DCA-proximity track events, `feed_name="fdps"`, escalating-only, base priority 3); aim_parser (non-VIP flight-restriction NOTAMs, `feed_name="fdps_notam"`, `escalating_only=False`, `isolate=True`, base priority 4 -- or by citing authority since 2026-10-05: 14 CFR 91.141 / 91.143 / 99.7 / 49 USC 40103(b) = 5 nationwide; 91.137 and 91.145 = 5 in the home zone (`NOTAM_HOME_ARTCCS`), 4 in a monitor zone (`NOTAM_MONITOR_ARTCCS`), else 3 -- both per-deployment settings in dispatch.env, no built-in default; every such FDC TFR is alerted nationwide, `aim_parser.tfr_priority`)~~ | ~~3–5~~ | ~~**Added 2026-08-03; previously undocumented in this table.** Two isolated contributing feed_names sharing one topic family — see `docs/ALERT_ARCHITECTURE.md` §2 "Isolation between siblings".~~ |
| ~~`itws-alerts` / `itws-<zone>`~~ | ~~itws_parser (`fire_family_alert("itws", …)`, `itws_parser.py:696`)~~ | ~~4~~ | ~~**Added 2026-08-03; previously undocumented in this table.** Escalating-only aggregate + per-zone copy, fired *in addition to* the legacy direct `wx-alerts` push (deliberately retained, not replaced).~~ |
| ~~`aim_fns-alerts` / `aim_fns-<zone>`~~ | ~~aim_parser (`fire_family_alert("aim_fns", …)`, `aim_parser.py:335`)~~ | ~~3~~ | ~~**Added 2026-08-02/03; previously undocumented in this table.** Fires alongside the direct `nas-alerts` push for the same NOTAM, escalating-only.~~ |
| ~~`tfms-alerts` / `tfms-<zone>`~~ | ~~tfms_parser (RSTR/GDP/GS at `:583` feed_name `tfms`, APTC at `:1262` feed_name `tfms_aptc`, GADV at `:1348` feed_name `tfms_gadv` — line numbers re-verified 2026-08-23)~~ | ~~3–4~~ | ~~**Added 2026-08-02; previously undocumented in this table.** The topics TFMS program alerts moved *to* when they left `nas-alerts`.~~ |
| ~~`stdds-alerts` / `stdds-dca` / `stdds-iad` / `stdds-bwi` / `stdds-<zone>`~~ | ~~smes_parser (four call sites: PCT trend, ASDE-X surface, SafetyLogicHoldBar incursion, taxi phase)~~ | ~~2–3~~ | ~~**Wired 2026-08-03; this table previously said "deliberately not wired".** Live traffic confirmed. DCA/IAD/BWI get individual topics rather than a pooled `stdds-zdc`.~~ |
| ~~`wx-alerts`~~ | ~~itws_parser~~ | ~~4~~ | ~~High-severity terminal weather (microburst, wind shear, etc.). Deduped since 2026-07-28 — see the ITWS section below.~~ |
| ~~`flight-alerts`~~ | ~~web/routes/watchlist.py (add/remove); **also** `ingest/local_airspace.py` (watched-aircraft proximity, paired with `dispatch`), `acars_watcher/acars_watcher.py` and `ais_watcher/ais_watcher.py` (both default `NTFY_TOPIC=flight-alerts`); **also** `shared/watchlist.py::resolve_flight_identity()` `identity_resolved` events (added 2026-08-22, deployed 2026-08-23 — priority 3, dual push with `dispatch`, one-time per entry on first hex-lock, body carries resolved hex/registration + a `globe.airplanes.live` tracking URL)~~ | ~~2–3~~ | ~~Flight watchlist add/remove events, plus local ADS-B/ACARS/AIS watcher hits (the last three were missing from this table before 2026-08-19) and one-shot identity-resolution hits~~ |
| ~~`train-alerts`~~ | ~~web/routes/watchlist.py (add/remove)~~ | ~~2–3~~ | ~~Train watchlist add/remove events~~ |
| ~~`vessel-alerts`~~ | ~~web/routes/watchlist.py (add/remove — `_fire_ntfy_dual(domain_topic="vessel-alerts")` at `:444-445`; batch-remove resolves it from the `{"vessel": "vessel-alerts"}` map at `:534-535`); **also** `shared/watchlist.py::watchlist_event_hit`'s `elif etype == "vessel"` branch (`:371-381`) for vessel position/status events~~ | ~~2–3~~ | ~~**Added 2026-07-21** alongside the vessel entry_type stub — previously misrouted into train-alerts, now its own topic. **Row corrected 2026-08-19:** the position/status leg was described in the 2026-08-11 addendum above but never reflected here, so this row still read as add/remove-only. `watchlist_event_hit`'s vessel branch (`VSL ` title prefix) is the fix for the old misroute into `train-alerts`.~~ |
| ~~`dispatch`~~ | ~~every `_fire_ntfy_dual` call (paired with domain topic); `ingest/local_airspace.py` Marine One / squawk 7700-7500-7600 local alerts (`dispatch` only, no paired domain topic); `poller/skills/dispatch_desk_memo.py` (priority 2); `poller/tools/watchlist_import.py`~~ | ~~matches paired topic~~ | ~~Concise everything-feed — one line per event across all domains~~ |
| ~~`dispatch-debriefs` / `dispatch-ops`~~ | ~~`common.ntfy_push.send_dual` default topics — **`weekly_summary.py` only** for real report content (see the poller-skills section) plus `ops_brief.py`'s full leg on `dispatch-debriefs`. **Added 2026-08-30:** `dispatch-ops` also now carries a lightweight `common.ntfy_push.send_run_status()` health-check ping ("skill ran, report at `<vault path>`" / "skill failed, check `journalctl --user -u <unit>`") from every daily/weekly digest skill that was previously vault-only-silent for its actual report content: `aam_daily_watch.py`, `aviation_daily_watch.py`, `concierge_travel_daily_watch.py`, `executive_protection_daily_watch.py`, `gig_economy_daily_watch.py`, `trains_yachts_daily_watch.py`, `aam_weekly_watch.py`, `second_brain_daily.py`, `second_brain_weekly.py`, `disruption_weather_digest.py`, `transport_pattern_digest.py`. This is deliberately NOT the report content itself (that stays vault-only, per each skill's own module docstring) — just a per-run success/failure signal, added by operator directive so dispatch-ops reflects whether today's/this week's reports actually ran, not just weekly_summary's own cadence. `ops_brief.py` was deliberately left off this list — it runs hourly, not daily/weekly, and its own topic split (`ops-brief`, separate from `dispatch-ops`) was an explicit 2026-08-02 operator directive to avoid exactly the topic-name collision this change is otherwise trying to consolidate.~~ | ~~2 (success) / 4 (failure) for the health-check pings; 3 for the original full/concise pair~~ | ~~Generic full/concise pair when a skill doesn't specify its own topics, plus (as of 2026-08-30) the daily/weekly digest fleet's run-status health checks.~~ |
| ~~`ops-brief`~~ | ~~**`ops_brief.py` only** (`_send_ntfy_dual` → `topic_brief="ops-brief"`, `ops_brief.py:764`; also the webinar-defer path at `:450`)~~ | ~~3~~ | ~~Hourly operational brief, concise leg. **Corrected 2026-08-19: `daily_brief.py` does NOT push here — it does not push anywhere.** See the poller-skills section.~~ |
| ~~`ops-health`~~ | <del>container-mem-watch.sh, scheduled-ingest-restart.sh, thermal-ingest-guard.py, restore-network.sh, threat-resolve.sh, renew-tailscale-cert.sh, restart-stack.sh, nextcloud-health-check.sh, **plus** scheduled-integrity-sweep.sh, feed_db_integrity_check.py, brief-fallback-monitor.sh, ingest_feed_watch.py, ~~ollama-swap-alert.sh, ollama-wedged-detector.sh~~ (retired at the 2026-08-27 llama.cpp cutover), pull_path_verify.py, sdr-crashloop-guard.sh, nms_v240_post_deploy_check.py, claude-md-drift-daily.sh, governor-watch.py, dns-anomaly-watch.py, ntfy-topic-count-watchdog.sh, acars/adsb-feed-silence-watchdog.sh, adsb-link-watchdog.sh, board_sweep.py, the six `*_daily_watch.py` skills, scripts/watchdog.sh (p2/p3 container-restart and warn-only paths), and scripts/failover-kickover-guardrail.py</del> | ~~1–5~~ | ~~Feed staleness, container memory pressure, preventive restarts, thermal/load tier shed+resume, network lockdown lift, cert renewal, stack restart status, Nextcloud health, integrity-sweep failures, Ollama swap/wedge, SDR guard, cross-link digests. By far the busiest topic — 63 messages in the 12 h before the 2026-08-19 reconciliation (dated observation, not a current count). The publishers in bold were absent from every prior revision of this table; see "Publishers this catalog previously missed" below. **`freshness_audit.py` is NOT a publisher** despite its own docstring — corrected 2026-08-19, see the poller-skills section.~~ |
| ~~`hot-alerts`~~ | ~~fdps_parser (Marine One only, via tfr-alert not this), tfr_enrichment, route_impact, aim_parser (VIP NOTAMs, priority 5), lockdown.sh (lockdown engaged, priority 4), threat-initiate.sh (manual threat response, **priority 5**), watchdog.sh (p5 manual-run-required alert; p4 full-stack-restart notice only on an operator `--allow-system-restart` run), **runner-health-watchdog.sh** (added 2026-09-05 — p4 on successful auto-restart, p5 + 30-min cooldown on a failed restart; both relay via ntfy's `X-Email` header to the operator inbox, the first *scheduled* script to use that channel)~~ | ~~4–5~~ | ~~VIP-only / severe-ops escalation feed. Originally documented as VIP-only (fdps/tfr/route); as of 2026-07-27 also carries non-VIP severe-ops events (network lockdown, manual threat response) — same "wake someone up now" intent, different domain. Worth deciding later whether ops-severity events belong on a separate topic from VIP-movement events, since they're currently sharing one feed for two different kinds of urgency. See "Standalone bash/script alerts" below.~~ |
| ~~`ep` / `ep-advance`~~ | ~~ep_advance_brief.py~~ | ~~3 / 4~~ | ~~Executive-protection concise / full narrative~~ |
| ~~`ep-briefs`~~ | ~~(reserved, on-demand EP snapshots)~~ | ~~—~~ | ~~—~~ |
| ~~`cps`~~ | ~~pusher (from cps_recompute.py's written score)~~ | ~~—~~ | ~~Critical Predictability State change~~ |
| ~~`osint-alerts`~~ | ~~osint_monitor.py~~ | ~~scope-dependent (`PUSH_PRIORITY` by score_label)~~ | ~~Keyword/RSS/marketing intel hits above `push_threshold`~~ |
| ~~`reservations`~~ | ~~web/routes/webhooks.py (LimoAnywhere)~~ | ~~3~~ | ~~Reservation created/updated/cancelled~~ |
| ~~`calls`~~ | ~~web/routes/webhooks.py (RingCentral, 3CX)~~ | ~~3~~ | ~~Call events from phone system integrations~~ |
| ~~`approval-gate`~~ | ~~scripts/sudo-approval-gate.sh~~ | ~~4~~ | ~~**2026-10-04 (Wave 2): Deny-only.** The push no longer carries an Allow button or link; allowing takes a human SSH signature over the exact request (`scripts/approve.sh allow <id>`, approval key separate from the board key -- docs/AGENT_SEGMENTATION.md "Approvals, council/arena and the shared workspace"); council requests and the Cowork token gate push here the same way. History: **Added 2026-07-27.** Allow/Deny push for the two approval-gated sudo grants (`ollama.service` start/stop/restart, `dnf remove`/`autoremove`) — see `docs/SUDO_JUSTIFICATION_PROPOSAL.md`. Uses ntfy's `actions` field for inline Allow/Deny buttons that hit `/admin/approval-requests/{id}/resolve` directly from the notification, no need to open the app. No response within the request's TTL (600s default) is treated as a denial. Two independent failure layers were found and fixed 2026-08-20: a stuck Android notification channel (delivery worked, alerting didn't; fixed only by unsubscribe+resubscribe — Android channels ignore ntfy per-message `priority` after creation) and a hostname-wide Cloudflare Access gate intercepting the resolve links (fixed with the narrowly-scoped `dispatch-approval-resolve-bypass` Access app). Diagnose delivery separately from alerting; note this ntfy server has no per-topic ACLs at all (admin role = every topic), so per-topic-ACL theories are always wrong here.~~ |
| ~~`dispatch-alerts`~~ | ~~scripts/check-pat-expiry.sh~~ | ~~4–5~~ | ~~**Inconsistent, flagged 2026-07-27** — this is the only alert path in the codebase that (a) uses this topic name instead of `ops-health`/`dispatch`, and (b) reads its ntfy token from `~/.secrets/ntfy.token` instead of `NTFY_TOKEN` in `dispatch-secrets.env` like every other script. Functionally fine (fires correctly for GitHub PAT expiry warnings within 5 days), but worth normalizing to `ops-health` + the standard token source next time this script is touched, purely for consistency — not urgent.~~ |

**~~Ingest-side parsers (push-primary, `shared/watchlist.py` path)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Ingest-side parsers (push-primary, `shared/watchlist.py` path) › FDPS (`ingest/parsers/fdps_parser.py`)

- ~~**Marine One / POTUS detection** (`check_marine_one` → `_fire_marine_one_ntfy`): fires when `is_marine_one(callsign, squawk)` matches AND (source is FH, callsign alone is enough) OR (source is TH, position is within `MARINE_ONE_RADIUS_NM` of DCA). Topic `tfr-alert`, **priority 5**, no dedup window (every detection fires — this is deliberately not throttled; a real POTUS movement should never be silenced). Also writes a 30-minute `swim_alert` row.~~
- ~~**Watchlist matches** (`check_fdps_watchlist`): matches a parsed FDPS event's callsign/gufi against active flight watchlist entries.~~
    - ~~`FH` (filed) → `watchlist_event_hit` priority 3, plus a family alert via `_fire_fdps_nas_alert`.~~
    - ~~`CL` (cancelled) → `watchlist_event_hit` priority 4, plus a family alert via `_fire_fdps_nas_alert`.~~
    - ~~`TH` (track) → `_maybe_alert_on_approach`: fires only when the watched flight is within 50nm of its destination — deduped via `_FDPS_PROX_DEDUP` on `fdps:prox:{hex_id or callsign}` so continuous position updates don't spam once a flight is in the approach cone. On a hit it also calls `_fire_fdps_nas_alert` with `dist_nm`.~~

> ~~**Corrected 2026-08-19 — `_fire_fdps_nas_alert` no longer fires `nas-alerts`, and its name is now a misnomer.** Despite the function name, `fdps_parser.py:923` calls `fire_family_alert("fdps", "fdps", facility, …, base_priority=3)`, so these events land on **`fdps-alerts` / `fdps-<zone>`**, escalating-only, subject to the family throttle. This moved on 2026-08-03; before that the same events had briefly been on `tbfm-alerts`/`tbfm-<zone>`, and before *that* on `nas-alerts`. The `fdps-*` topics were new subscriptions at the time of the move, so anyone still subscribed only to `nas-alerts` or `tbfm-alerts` stopped seeing FDPS watchlist/proximity events on 2026-08-03 without any other signal. Marine One is unaffected — it still fires `tfr-alert` directly at priority 5 and is deliberately never folded into a family topic.~~

**~~ITWS (`ingest/parsers/itws_parser.py`)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Ingest-side parsers (push-primary, `shared/watchlist.py` path) › ITWS (`ingest/parsers/itws_parser.py`)

- ~~`check_itws_alerts`: fires for any parsed alert with `severity >= ITWS_ALERT_SEVERITY` (4). Topic `wx-alerts`, priority 4, **plus** a second push through `fire_family_alert("itws", "itws", airport, …, base_priority=4)` → `itws-alerts` / `itws-<zone>` (added 2026-08-03; the direct `wx-alerts` push was deliberately retained, not replaced, because `wx-alerts` is shared with NWS/METAR-derived content and dropping ITWS from it would be a visibility regression).~~

> ~~**Corrected 2026-08-19 — the dedup this section asked for has shipped.** The paragraph above used to read "No explicit dedup in this function… genuinely worth adding a PushDedup here." That was fixed on 2026-07-28: `itws_parser.py:657` now constructs `_itws_dedup = PushDedup("itws-alerts", dedup_secs=1200)` and gates on `should_push(f"{airport}:{product_type}", content_hash(f"{sev}:{detail}"))`, recording only after a successful push. The 20-minute window is deliberately shorter than the 1-hour default used elsewhere (an hour of silence on a still-active severe weather hazard is too long), and any real content change — new severity or new detail text — fires immediately regardless of the window via the content-hash comparison. The trigger was a confirmed-live case of ITWS re-broadcasting the same "N active hazard cell(s)" state roughly every 2 minutes for one ongoing condition. Note the `PushDedup` namespace string is `"itws-alerts"`, which is *also* a topic name — they are unrelated; the dedup covers the `wx-alerts` push, and the family push has its own throttle.~~

**~~TBFM (`ingest/parsers/tbfm_parser.py`)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Ingest-side parsers (push-primary, `shared/watchlist.py` path) › TBFM (`ingest/parsers/tbfm_parser.py`)

- ~~`check_tbfm_alerts`: groups sequences by meter fix, fires one alert per fix per distinct sequence count. Topic `tbfm-alerts` (moved off nas-alerts 2026-07-21), **priority 2**, plus a duplicate push to the matching `tbfm-<sector>` topic when the fix's facility is one of the 8 tracked ARTCCs (ZNY/ZDC/ZID/ZOB/ZATL/ZHU/ZLA/ZSE) (lowest of any NAS alert — metering updates are routine, high-volume, and only useful as a trend signal, not an individual-event alert). Deduped via `_TBFM_ALERT_DEDUP.should_push()` (forward-only): slot key `tbfm:{fix}`, content key `content_hash("tbfm:{fix}:{bucket_count(seq_count)}")` — the sequence count is band-of-5 bucketed (`common/push_dedup.py::bucket_count`, 2026-09-03) so the +/-1 churn on nearly every incremental TBFM update hashes identically. A fix holding steady within the same band never re-fires; a jump to a different band (real queue growth/shrink) fires immediately.~~

**~~TFMS (`ingest/parsers/tfms_parser.py`) — most alert paths of any single feed~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Ingest-side parsers (push-primary, `shared/watchlist.py` path) › TFMS (`ingest/parsers/tfms_parser.py`) — most alert paths of any single feed

~~**Corrected 2026-08-23: the gate is no longer uniformly `_DC_FACILITIES`.** This section used to open "All of the following are gated by `_DC_FACILITIES` (ZDC, PCT, DCA, IAD, BWI)". The 2026-08-03 eight-zone extension replaced that hardcoded DC-only set with `shared.sector_coalesce.is_tracked_facility()` on two of the three program paths; only APTC still uses `_DC_FACILITIES`. Verified against `src/ingest/parsers/tfms_parser.py`:~~

| ~~Path~~ | ~~Gate~~ | ~~Line~~ |
|---|---|---|
| ~~RSTR / GDP / GS~~ | ~~`is_tracked_facility(facility)` — all 8 zones~~ | ~~`:541`~~ |
| ~~APTC (airport config)~~ | ~~`airport_upper in _DC_FACILITIES` — DC-only~~ | ~~`:1232`~~ |
| ~~GADV (general advisory)~~ | ~~`is_tracked_facility(f)` over the advisory's facilities — all 8 zones (the local variable is still named `dc_hit` for historical reasons)~~ | ~~`:1311`~~ |

~~`_DC_FACILITIES` itself still exists at `:136` as `{"ZDC","PCT","KDCA","KIAD","KBWI","DCA","IAD","BWI"}`. Non-tracked events are written to `nas_programs` (if applicable) but never alerted.~~

- ~~**RSTR / GDP / GS** (`check_tfms_alerts`, called from `parse_tfms_message` whenever any program was extracted): deduped via `_TFMS_ALERT_DEDUP` on `{type}:{facility}`. **As of 2026-07-20, routes through `shared/sector_coalesce.py`** instead of firing `nas-alerts` directly — see "Sector/corridor coalescing" below for what that changes. Base priority 3, escalated to 4 when the sector is trending.~~
- ~~**APTC** (airport config): not a program alert, doesn't share the RSTR/ GDP/GS dedup. Fires only on a *change* for a DC-area airport — arrival rate drop of >=20% from the last-seen config, or weather category degrading to IMC/LVMC from VMC/unknown. Deduped via `_APTC_ALERT_DEDUP.should_push()` (forward-only): slot key `content_hash("aptc:{airport}")` (per-airport identity), content key `content_hash("{arr_rate}:{weather}")` — a repeat of the same rate/weather for an airport never re-fires regardless of elapsed time; a changed rate or weather fires immediately. Also sector-coalesced.~~
- ~~**GADV** (ATCSCC general advisory): fires only when the advisory's `facilities` field names one of the 8 tracked ARTCCs/airports (`is_tracked_facility()`, `:1311` — not DC-only, despite the `dc_hit` variable name). Deduped via `_GADV_ALERT_DEDUP.should_push()` (forward-only): the slot key is the advisory number (falling back to a hash of the title if the number is missing), and the content key is a content hash of `advisoryTitle|advisoryText`. A new advisory number fires once; ATCSCC's verbatim rebroadcasts of the same numbered advisory never re-fire, no matter how much time passes; a revision under the same number (extensions/amendments are rebroadcast under the same advisory number) fires immediately on the content change. Also sector-coalesced.~~
- ~~**Per-flight watchlist events** (TMI_FLIGHT_LIST, FlightTimes/ FlightModify OOOI, departureInformation, arrivalInformation, trackInformation approach-proximity, flightPlanAmendmentInformation, TMI_UPDATE reroute status, FlightRoute SID/STAR): all couple into `watchlist_event_hit` (priority 3–4 depending on event type) rather than firing `nas-alerts` directly — these only matter for flights an operator has actually put on the watchlist, so there's no DC-area gate; the watchlist membership itself is the gate. `trackInformation` additionally only fires when the watched flight's TFMS ETA is within 30 minutes, deduped per-entry so continuous position pings don't spam.~~
- ~~**Identity-resolved notification** (added 2026-08-22, deployed 2026-08-23): `shared/watchlist.py::resolve_flight_identity()` fires one `identity_resolved` `watchlist_event_hit` per entry (priority 3, dual push `flight-alerts` + `dispatch`) the first time a watched flight hex-locks; the body carries the resolved hex/registration plus a `https://globe.airplanes.live/?icao={hex}` tracking URL (appended to the push body only, never the title). Call sites: the poller flight sweep (`source="sweep"`) and `tfms_parser.py::_handle_flight_times` on the OUT transition (`source="tfms_out"`). One-time per entry — an already-hex-locked entry never re-fires.~~

**~~AIM/NOTAM (`ingest/parsers/aim_parser.py`)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Ingest-side parsers (push-primary, `shared/watchlist.py` path) › AIM/NOTAM (`ingest/parsers/aim_parser.py`)

- ~~`_fire_notam_alert`: fires for any NOTAM matching the operator's watch set (facility/keyword scope, evaluated upstream of this function). Deduped via `_NOTAM_DEDUP.should_push()` (forward-only): the slot key is the NOTAM ID, the content key is a content hash of `classification|effective_start|effective_end|text_body`. A NOTAM re-transmitted byte-identical never re-fires regardless of elapsed time; an amendment under the SAME NOTAM ID (changed classification, effective window, or text) re-fires immediately — as does a new ID. Note the dedup is only `record()`ed when at least one of the pushes below actually fired, so a total push failure leaves the NOTAM eligible to retry.~~

~~**Corrected 2026-08-19: there are THREE routing branches, not two.** The earlier "VIP → hot-alerts, everything else → nas-alerts" description predates the 2026-08-03 refinement (operator: *"make nas-alerts mostly iap and asde-x type alerts and flight restrictions in fdps-{*} or hot-alerts respectively"*). Live shape (`aim_parser.py:249-345`):~~

    1. ~~**VIP** (`_is_vip_notam` — POTUS/AF1/Marine One keyword match) → `hot-alerts` direct, priority 5. Never folded into a family topic, same design as Marine One in fdps_parser.~~
    2. ~~**Non-VIP flight restriction** (`_is_flight_restriction_notam`) → `fire_family_alert("fdps", "fdps_notam", facility, …, base_priority=4, escalating_only=False, isolate=True)` → **`fdps-alerts` / `fdps-<zone>`**, priority 4, firing on *first* occurrence rather than waiting for a burst (a lone TFR is itself the alert). `isolate=True` keeps this feed_name's escalation counting entirely separate from fdps_parser's own proximity events even though both publish to the same topics — a burst of TFR NOTAMs must not make real FDPS proximity tracking read as escalating, or vice versa. This branch does **not** touch `nas-alerts`.~~
    3. ~~**Everything else** (IAP / ASDE-X / other NOTAM-D — the residual bucket) → `nas-alerts` direct at priority 3, **and additionally** `fire_family_alert("aim_fns", "aim_fns", facility, …, base_priority=3)` → `aim_fns-alerts` / `aim_fns-<zone>`, escalating-only. Both fire for the same NOTAM; a subscriber to both topics sees it twice.~~

~~`dispatch-alerts` is explicitly not used for NOTAMs.~~

**~~STDDS / ASDE-X (`ingest/parsers/smes_parser.py`) — added to this doc 2026-08-19~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Ingest-side parsers (push-primary, `shared/watchlist.py` path) › STDDS / ASDE-X (`ingest/parsers/smes_parser.py`) — added to this doc 2026-08-19

~~Wired 2026-08-03; this catalog previously (and wrongly) recorded stdds as "deliberately not wired." Four distinct `fire_family_alert("stdds", …)` call sites, each with its own feed_name so their escalation counts stay independent. **Corrected 2026-08-23: only *three* are fronted by a `PushDedup`, not all four.** `smes_parser.py:540-542` defines exactly `_STDDS_PCT_DEDUP` / `_STDDS_SURFACE_DEDUP` / `_STDDS_TAXI_DEDUP` (300 s each); there is no `_STDDS_SAFETY_DEDUP`. The incursion path is instead gated on a genuine state change: `check_incursion_alert()` returns early at `:869` (`if previous_bitmask is not None and previous_bitmask == new_bitmask`), so an unchanged SafetyLogicHoldBar bitmask never reaches `fire_family_alert()` at all. This is deliberate and the code says so — the comment at `:536`, immediately above the three dedup definitions, records that the safety path was left out "its previous_bitmask comparison already only fires on a genuine [change]". A time window would be the *weaker* gate here: a real incursion status flip must not be swallowed just because another one fired 200 seconds earlier.~~

| ~~Call site~~ | ~~feed_name~~ | ~~Topics~~ | ~~Escalation~~ | ~~Base priority~~ |
|---|---|---|---|---|
| ~~`:390` PCT overall track-count trend~~ | ~~`stdds`~~ | ~~`stdds-alerts` only (`zone_split=False` — PCT is one facility, a per-zone copy would be a duplicate)~~ | ~~escalating-only~~ | ~~2~~ |
| ~~`:584` ASDE-X surface congestion, per airport~~ | ~~`stdds_surface`~~ | ~~`stdds-alerts` + per-airport/zone topic~~ | ~~escalating-only~~ | ~~2~~ |
| ~~`:902` SafetyLogicHoldBar incursion signal~~ | ~~`stdds_safety`~~ | ~~`stdds-alerts` + per-airport/zone topic~~ | ~~**`escalating_only=False`** — an incursion signal fires on first occurrence/change. **No `PushDedup`** — gated on a real bitmask change instead (see above)~~ | ~~3~~ |
| ~~`:1047` SurfaceMovementEvent taxi-phase gauge~~ | ~~`stdds_taxi`~~ | ~~`stdds-alerts` + per-airport/zone topic~~ | ~~escalating-only~~ | ~~2~~ |

> ~~**2026-09-05 — `stdds_safety` is currently SILENCED, live.** The table above describes the code's fire behavior, which is unchanged. On top of it, an operator-applied standing decision (2026-09-04, raw/unconfirmed bitmask concern — see vault note `20260904T182619Z.md` §8) suppresses the actual push via `sector_coalesce.set_feed_silence("stdds_safety", True)`. `stdds_surface`/`stdds_taxi`/`stdds` (PCT) are NOT silenced. Check `/var/lib/corporatetraveldc/sector_coalesce_silence.json` (`silenced_feeds`) for current live state before assuming this table alone tells you whether stdds_safety is actually pushing right now — this is exactly the "deliberate silence looks identical to an outage" trap flagged elsewhere in this doc.~~

~~**The "base priority" column is the DC-regional value only.** All four call sites pass their base through `_stdds_priority(airport, N)` (`smes_parser.py:518-521`): `KDCA`/`KIAD`/`KBWI` (`_STDDS_REGIONAL_AIRPORTS`) keep the figure shown; every other tracked airport fires one level lower, floored at 1. So nationwide surface/taxi/PCT pushes land at priority **1** and nationwide incursion pushes at **2**. Topics and firing decisions are unaffected — only the `priority` field changes. No other family does this.~~

~~STDDS is the only family with a **per-airport** zone split rather than a purely per-ARTCC one: DCA, IAD and BWI get `stdds-dca`/`stdds-iad`/ `stdds-bwi` instead of pooling into a single `stdds-zdc` (`_STDDS_REGIONAL_AIRPORTS` in `smes_parser.py`); the other seven zones are pooled like every other family. Rationale and the "swap the home region" instructions are in `docs/ALERT_ARCHITECTURE.md` §6.~~

**~~Poller-side skills (`common/ntfy_push.py` path)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Poller-side skills (`common/ntfy_push.py` path)

> ~~**Read this before trusting any entry below.** Three of the five brief/audit skills in this section were documented from their own module docstrings rather than from their call sites, and two of those docstrings are simply wrong — the skills write a file and push nothing. Corrected inline below on 2026-08-19; the docstrings themselves are code and are out of scope for this doc pass, so expect them to keep contradicting this section until someone fixes them.~~

- ~~**ops_brief.py**: hourly operational brief, `_send_ntfy_dual` → `dispatch-debriefs` (full) + **`ops-brief`** (concise), priority 3. Webinar-defer path pushes a one-line defer notice instead of crashing (also to `dispatch-debriefs` + `ops-brief`, `ops_brief.py:450`). **Corrected 2026-08-19:** the concise leg is *not* `dispatch-ops`. It moved to `ops-brief` on 2026-08-02 by explicit operator direction — `dispatch-ops` had been shared, undocumented, with `weekly_summary.py`, while `ops-brief` (the topic every click-map entry and docstring claimed was real) had nothing publishing to it at all. The fix made `dispatch-ops` weekly-summary-only and moved ops_brief's concise push onto its own documented name. Rationale is preserved in the `_send_ntfy_dual` docstring at `ops_brief.py:751-764`. Confirmed live: `ops-brief` carried 12 messages in the last 12 h, all hourly OPS BRIEFs.~~
- ~~**daily_brief.py**: **sends no ntfy push at all.** Corrected 2026-08-19 — this entry previously read "topic `ops-brief`, priority 3", which came from the module docstring (`daily_brief.py:11`, "Pushes to ntfy topic 'ops-brief' at priority 3"). The module neither imports nor calls any ntfy code; the only `ntfy` token in the file is that docstring line. Its single output is `pathlib.Path(config.state_dir()) / "daily-brief.txt"` via `write_text()` (`:100-102`). Separately, `daily_brief.py:6` documents its schedule as "05:00 ET daily (`corporatetraveldc-daily-brief.timer`)" — **that timer does not exist**; `systemctl --user list-unit-files` has no `corporatetraveldc-daily-brief.*` unit of any kind. So the skill neither runs on the schedule it claims nor pushes where it claims.~~
- ~~**weekly_summary.py**: **`dispatch-debriefs` (full) + `dispatch-ops` (concise)**, priority 3 — resolved 2026-08-19. The previous entry recorded the docstring's "ops-brief" claim and declined to resolve the mismatch ("verify against live behavior if this ever looks mismatched"). Resolving it now: `weekly_summary.py:209` calls `_ntfy.send_dual(summary, summary[:280], title=title)` with **no** topic arguments, so it takes `send_dual`'s defaults, which are `topic_full="dispatch-debriefs"` / `topic_brief="dispatch-ops"` (`src/common/ntfy_push.py:208-209`). The live ntfy cache confirms it: the most recent "Weekly Ops Summary [FALLBACK]" appears exactly once on `dispatch-debriefs` and once on `dispatch-ops`, and nothing by that title ever appears on `ops-brief`. The docstring (`weekly_summary.py:9`) is wrong, not the code.~~
- ~~**freshness_audit.py**: **sends no ntfy push at all.** Corrected 2026-08-19 — this entry previously read "topic `ops-health`, priority 2", again taken from the module docstring (`freshness_audit.py:10`). As with `daily_brief.py`, no ntfy import, no ntfy call; the single `ntfy` grep hit is that docstring. Its only output is `pathlib.Path(config.state_dir()) / "freshness-audit.txt"` via `write_text()` (`:112-114`). **Operational consequence, verified today:** the `corporatetraveldc-freshness-audit.service` run at 2026-08-19 06:00:03 logged `freshness-audit: audit complete — 5 stale, 3 failures` and exited~~
  0. ~~Nobody was notified. The staleness audit — the mechanism whose entire purpose is to tell an operator that feeds have gone quiet — currently reaches no one; its findings sit in a text file in the state directory and in the journal until somebody goes looking. The unit and its timer are real and firing on schedule; only the alerting leg is missing. **NEEDS OPERATOR DECISION:** `freshness_audit.py` and `daily_brief.py` are both documented (in this file and in their own docstrings) as ntfy publishers and neither is one. Decide per skill whether to (a) add the push the docstring promises — for freshness_audit that means `ops-health` at priority 2, and it should probably be higher than 2 given the `5 stale, 3 failures` result went unseen — or (b) accept them as write-to-state-file-only skills and correct their docstrings. Do not leave them documented as alerting; that is the state that let a real staleness finding pass silently. Related but separate: `daily_brief.py` also needs either a `corporatetraveldc-daily-brief.timer` or a docstring that stops naming one.~~
- ~~**ep_advance_brief.py**: `ep-advance` (full narrative, priority 4, tags `shield,rotating_light`) + `ep` (concise, priority 3, tags `shield`).~~
- ~~**route_impact.py**: VIP-path only — fires `hot-alerts` (priority 5) when active TFRs include a VIP TFR, using a stable dedup key built from VIP TFR IDs only (so routine non-VIP TFR churn, which changes hundreds of IDs every cycle, doesn't defeat the dedup or spam the feed). No VIP TFRs → DB write only, no push — this is the correct/expected path most of the time, not a degraded state.~~
- ~~**tfr_enrichment.py**: same VIP-only gating pattern as route_impact — fires `tfr-alert` + `hot-alerts` (priority 5) on a stable VIP-TFR-ID dedup key, 1-hour window, VIP pushes always bypass suppression (`hot=True`).~~
- ~~**osint_monitor.py**: fires `osint-alerts` for any monitored keyword/RSS/ marketing item scoring above its scope's `push_threshold`. Priority comes from `PUSH_PRIORITY[score_label]` (LOW/MED/HIGH-style scoring, not a fixed value). Title is tagged `[EP]`/`[MKT]`/`[OSINT]` depending on scope type.~~
- ~~**cps_recompute.py**: doesn't push directly — writes to `cps_scores`, and the **pusher** container (separate service) is what actually fires the `cps` topic on a score change.~~

**~~Web-side webhooks (`web/routes/webhooks.py`, `shared/watchlist.py` path)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Web-side webhooks (`web/routes/webhooks.py`, `shared/watchlist.py` path)

- ~~**LimoAnywhere** (`/limoanywhere/reservations`): every reservation create/update/cancel event → `reservations` (full) + `dispatch` (concise), priority 3. No dedup — every distinct webhook delivery fires (LimoAnywhere doesn't re-send unchanged events, so this is safe as-is).~~
- ~~**RingCentral** (`/ringcentral/events`) and **3CX** (`/3cx/events`): every call event → `calls` (full) + `dispatch` (concise), priority 3. Same no-dedup reasoning.~~

**~~Standalone bash/script alerts (raw curl/urllib, not through either Python helper)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Standalone bash/script alerts (raw curl/urllib, not through either Python helper)

~~**Added 2026-07-27** — this whole surface predated that sweep but was never swept the same way the ingest/poller/web paths were on 2026-07-20. Every entry below defines its own tiny `ntfy_send()`, reads `NTFY_BASE_URL`/`NTFY_OPS_TOPIC`/`NTFY_HOT_TOPIC` (defaulting to `http://127.0.0.1:2586`, `ops-health`, `hot-alerts`) independently, and does **not** retry on failure — most swallow the curl error with `|| true` or a log line only. None of these use `common/ntfy_push.py`'s retry/fallback/ambiguous-403 logic, so a dropped push here is genuinely dropped, not silently retried.~~

> ~~**Priority claims in this section were wrong and are corrected below (2026-08-19).** Six entries were recorded as firing at "default priority (no explicit value)". All six set `-H "Priority: N"` explicitly. The worst case was `threat-initiate.sh`, documented as default (≈3) and actually firing at **5**, the maximum-urgency level that bypasses most quiet-hours handling on a phone. Verified line-by-line against each script.~~

**~~Full-stack watchdog (rewritten 2026-08-23 — it exists now)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Standalone bash/script alerts (raw curl/urllib, not through either Python helper) › Full-stack watchdog (rewritten 2026-08-23 — it exists now)

~~**Historical note, still true:** the `ctdi-watchdog` timer and `/opt/corporatetraveldc/bin/ctdi-watchdog.sh` this section once documented never existed — the 2026-08-19 pass established that and it stands. What changed is the conclusion drawn from it: as of 2026-08-21 there **is** an automated watchdog, just a different one. Root-scope `/etc/systemd/system/corporatetraveldc-watchdog.timer` (enabled 2026-08-21, `OnBootSec=90s` / `OnUnitActiveSec=90s`) runs `scripts/watchdog.sh` as root. The "unscheduled, never-invoked helper" description of that script is obsolete.~~

~~Behavior split (verified live 2026-08-23):~~

- ~~**System-level restarts** (`pihole-FTL`/`unbound`/`cloudflared`/ `tailscaled`) are **alert-only** unless a human passes `--allow-system-restart` — the installed unit passes no flag, so every automatic run pushes `hot-alerts` at priority 5 naming the exact manual command to run, and touches nothing.~~
- ~~**Container-only restarts** (`web`/`poller`/`pusher`) are automatic and unattended: `ops-health` priority 3 notice → restart → priority 2 completion, with a 300 s cooldown via `/run/corporatetraveldc-watchdog-cooldown`.~~
- ~~**CRIT feed staleness is deliberately alert-only** as of 2026-08-21 — never a restart. Feed recovery belongs to `thermal-ingest-guard` / `ingest-feed-ctl`, not this watchdog.~~

~~Second-order effect, still live: `src/web/main.py:2409-2418`'s `GET /admin/watchdog/status` still permanently returns `{"available": false, "reason": "no run recorded yet"}` — the live watchdog writes only the cooldown file, never `/var/lib/corporatetraveldc/watchdog-last-run.json`, so the endpoint's `if not status_path.exists()` branch remains the only one that ever runs. (The MCP tools that once read this endpoint were retired 2026-08-18; nothing consumes it.)~~

~~**NEEDS OPERATOR DECISION:** either wire `watchdog.sh` to write `watchdog-last-run.json` so `/admin/watchdog/status` reports real state, or drop the endpoint.~~

- ~~**`scripts/lockdown.sh`**: fires `hot-alerts` at **priority 4** (`lockdown.sh:100`) when host-reach opt-ins for Ollama/pusher/acarshub are reverted — either fail2ban-triggered or manual. *Corrected 2026-08-19: previously documented as "no explicit priority set, so ntfy's server default of 3 applies", along with a recommendation to add an explicit priority. The explicit priority is already there; the recommendation is resolved and dropped.*~~
- ~~**`scripts/restore-network.sh`**: fires `ops-health` at **priority 3** (`restore-network.sh:85`, explicit — not the server default) when lockdown is lifted and host-reach opt-ins are restored.~~
- ~~**`scripts/threat-initiate.sh`** / **`scripts/threat-resolve.sh`**: operator-invoked manual threat response (wraps lockdown.sh/ restore-network.sh with an explicit "MANUAL" framing and optional banned-IP reference). Initiate → `hot-alerts` at **priority 5** (`threat-initiate.sh:54`); resolve → `ops-health` at **priority 3** (`threat-resolve.sh:53`). *Corrected 2026-08-19: both were documented as "default priority (no explicit value set)". `threat-initiate.sh` is in fact the platform's max-urgency path — priority 5 on `hot-alerts`, the same level as a POTUS movement — which is defensible for a manual threat response but is exactly the kind of thing that must not be mis-documented as routine.*~~
- ~~**`scripts/renew-tailscale-cert.sh`**: fires `ops-health` at **priority 3** (`renew-tailscale-cert.sh:61`, explicit) on cert renewal success, renewal failure, or an nginx-config-test failure after a successful renewal (nginx deliberately NOT reloaded in that last case, still serving the old cert). *Corrected 2026-08-19 from "all default priority". Note the same priority 3 is used for the success and the failure cases alike, which is a real (if minor) signal-flattening issue an operator may want to revisit — a failed renewal and a clean one arrive looking identical.*~~
- ~~**`scripts/restart-stack.sh`**: fires `ops-health` at **priority 3** (`restart-stack.sh:86`, explicit — inside `ntfy_send()`, which starts at `:82`; an earlier revision cited `:83`, the `local topic=…` line) after a manual full restart, message differs by whether `/healthz` is responding yet (`Stack Restart Complete` vs. `Stack Restart -- API Pending`). *Corrected 2026-08-19 from "default priority".*~~
- ~~**`scripts/container-mem-watch.sh`**: fires `ops-health` priority 3 when any container has been over its memory-pressure threshold (80% of cap) continuously for 10+ minutes, or a kernel-confirmed OOM event is found. Had a token bug (fixed 2026-07-19, predating this doc's original sweep) where the Authorization header was simply never sent — see "Push reliability" below.~~
- ~~**`scripts/scheduled-ingest-restart.sh`**: fires `ops-health` on preventive ingest-container restart success/failure. Same 2026-07-19 token-source bug as container-mem-watch.sh, already fixed.~~
- ~~**`scripts/nextcloud-health-check.sh`**: fires `ops-health` priority 4 when any of its checks fail (occ status, local/outbound HTTP, cron freshness).~~
- ~~**`scripts/check-pat-expiry.sh`**: fires the non-standard `dispatch-alerts` topic (see topic index above) at priority 4, escalating to 5 inside the final warning day, when a GitHub PAT is within `WARN_DAYS` (5) of expiring.~~
- ~~**`scripts/sudo-approval-gate.sh`**: fires `approval-gate` priority 4 — see the topic index entry above for the Allow/Deny action-button detail. This is the only standalone-script push that uses ntfy's JSON API (`actions` field) rather than the plain-text `-d "$msg"` convention every other script here uses, because it needs the inline buttons.~~
- ~~**`scripts/thermal-ingest-guard.py`** (Python, but hand-rolled — not `common/ntfy_push.py`): its own `ntfy_alert(cfg, message, title, priority=4)` (`:432`) posts straight to `/ops-health` via `urllib.request`, no `requests` dependency, no retry, no fallback, tags `thermometer,warning`. **Re-verified 2026-08-23 — every line number and every threshold in the previous revision of this entry was stale.** It fires **priority 5 on a LOCKDOWN shed** (`:586`), **priority 4 on a temp tier-1 shed** (`:603`), **priority 5 on `RESTORE FAILED`** (`:651`, added 2026-08-21) when a restarted unit fails the post-restart `is-active` check, and **priority 3 on a *verified* restore** (`:668`). Nothing is pushed for the informational bands — see below.~~

~~**Why this one matters more than its position in this list suggests.** Every other entry here reports on something; this one *takes an action that silences other alert sources*, and since the 2026-08-23 redesign that action is much broader. It runs every 2 minutes:~~

    - ~~**Temp tier 1** at `temp >= 74C` stops `tfms,stdds` (`THERMAL_GUARD_TIER1_FEEDS`). Load no longer participates in this stage at all.~~
    - ~~**LOCKDOWN** at `temp >= 79C` **or** `load1 >= 40.0` stops **the entire stack except `web`**: all six SWIM feeds (`fdps,stdds,tfms,tbfm,itws,notam`), `ingest-core`, `poller`, `pusher`, `runner`. (**2026-08-27 corrections, verified against the script 2026-09-03:** the third trigger — `>= 2` load-attributed brief fallbacks in 300 s — was demoted to informational-only, and the guard no longer stops any LLM service: `ollama.service` is gone with the llama.cpp cutover and the `corporatetraveldc-llama-*` units are deliberately out of scope.) There is no intermediate load stage — `load1` 15–40 is logged as informational and sheds nothing.~~
    - ~~**Restore** requires temp `< 65C` **and** `load1 < 15.0`, held continuously for 300 s (the fallback count no longer blocks resume).~~

~~A shed feed produces no alerts of any kind while it is stopped: no `tfms-alerts`, no `stdds-alerts`, no `wx-alerts` from ITWS, no FDPS proximity pushes. Under LOCKDOWN the blackout is total — `pusher` is stopped too, so even `cps` and the watchlist dual-fire paths go dark, and the guard's own `ops-health` push is one of the very few things still capable of firing. That notice is the *only* signal that a whole class of alerting has gone quiet on purpose; silence on `tfms-zdc` looks identical whether the NAS is calm or the feed is stopped. Treat these messages as coverage-gap markers, not routine housekeeping.~~

~~Live example from this pass — the first real LOCKDOWN on record (a **second** followed the same day, 14:34:42 → 14:45:51 EDT, same trigger and also a clean restore), and notably triggered by the *Ollama-contention* signal rather than raw load or heat — **which is exactly why that trigger was demoted to informational-only on 2026-08-27** (~15 fallback-attributed trips in one night with real load1 of 4–9); do not read these two events as a recurring pattern under the current code: at 2026-08-23 12:18:22 EDT the guard logged `tripped LOCKDOWN (2 load-attributed brief fallbacks/300s) fan=2313rpm` and pushed `Ollama-contention Guard -- LOCKDOWN shed` at priority 5; it restored cleanly 11 minutes later at 12:29:35 (`restored (the whole stack …) at 56.75C load=3.73`, priority 3, after verifying each unit came back). Earlier the same day, before the new thresholds took effect, three old-style tier-2 sheds fired at load 16.30 / 14.10 / 14.17 — under the new `>= 40` bar those now log as `INFO: load1 … in watch band [15-40) -- normal-to-busy range, no action` and push nothing.~~

~~**A genuine current gap, not something to leave undocumented:** `.config/containers/systemd/ntfy.container` sets `OnFailure=ntfy-container-alert.service` — but that unit does not exist anywhere on this host (checked `systemctl list-unit-files`, the repo, and both systemd unit search paths; nothing). If the ntfy container itself crashes, nothing currently fires — there is no alerting path for "the alerting service died." Every mechanism above depends on ntfy being up; none of them cover ntfy being down. Worth either writing that unit (probably a tiny script that hits Pushover/SMS/some out-of-band channel, since ntfy itself obviously can't alert on its own death) or removing the dangling `OnFailure=` reference so it stops looking like a real safety net that isn't there.~~

**~~Publishers this catalog previously missed (added 2026-08-19)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Publishers this catalog previously missed (added 2026-08-19)

~~Every revision of this file up to today claimed to be a full sweep while omitting the publishers below. Nine of them are not merely code-reachable but **proven live** — they appear by title in the last 12 hours of `/var/lib/ntfy/cache.db` (marked ✅). The rest are wired and reachable but were quiet in that window; absence of recent traffic is not absence of the publisher.~~

**~~Poller skills (`common/ntfy_push.py`, missing from the section above)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Publishers this catalog previously missed (added 2026-08-19) › Poller skills (`common/ntfy_push.py`, missing from the section above)

| ~~Skill~~ | ~~Topic~~ | ~~Priority~~ | ~~Notes~~ |
|---|---|---|---|
| ~~`feed_db_integrity_check.py:198`~~ | ~~`ops-health`~~ | ~~3~~ | ~~✅ "Feed/DB integrity mismatch" — 10 pushes in 12 h, the joint-busiest publisher on the topic~~ |
| ~~`ingest_feed_watch.py:178,184`~~ | ~~`ops-health`~~ | ~~3~~ | ~~✅ "Ingest feed/ntfy health -- degraded" (8 in 12 h) and a paired "recovered -- all clear now"~~ |
| ~~`pull_path_verify.py:175,182`~~ | ~~`ops-health`~~ | ~~4 on failure, **1** on success~~ | ~~✅ Confirms REST pull-path fallback still works when push is primary. The priority-1 success push is the lowest-priority push on the platform~~ |
| ~~`nms_v240_post_deploy_check.py:154`~~ | ~~`ops-health`~~ | ~~—~~ | ~~✅ "NMS v2.4.0 post-deploy check: NEEDS REVIEW"~~ |
| ~~`board_sweep.py:94`~~ | ~~`ops-health`~~ | ~~3~~ | ~~tags `incoming_envelope`~~ |
| ~~`dispatch_desk_memo.py:296`~~ | ~~`dispatch`~~ | ~~2~~ | ~~✅ "The Dispatch Desk — 2026-W34", tags `newspaper`~~ |
| ~~`aam_daily_watch.py:223`~~ | ~~`ops-health`~~ | ~~2~~ | ~~✅ "advanced_air_mobility cross-link auto-promote"~~ |
| ~~`aviation_daily_watch.py:175`~~ | ~~`ops-health`~~ | ~~2~~ | ~~✅ "aviation cross-link auto-promote"~~ |
| ~~`concierge_travel_daily_watch.py:153`~~ | ~~`ops-health`~~ | ~~2~~ | ~~one of the six daily category watches~~ |
| ~~`executive_protection_daily_watch.py:162`~~ | ~~`ops-health`~~ | ~~2~~ | ~~one of the six daily category watches~~ |
| ~~`gig_economy_daily_watch.py:164`~~ | ~~`ops-health`~~ | ~~2~~ | ~~one of the six daily category watches~~ |
| ~~`trains_yachts_daily_watch.py:154`~~ | ~~`ops-health`~~ | ~~2~~ | ~~one of the six daily category watches~~ |

**~~Non-poller Python services~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Publishers this catalog previously missed (added 2026-08-19) › Non-poller Python services

| ~~Source~~ | ~~Topic(s)~~ | ~~Notes~~ |
|---|---|---|
| ~~`src/ingest/local_airspace.py:110`~~ | ~~`flight-alerts` + `dispatch` (watched-aircraft proximity); `dispatch` alone (Marine One / squawk 7700-7500-7600 local detections, `:258`, `:291`)~~ | ~~Its own `_fire_ntfy()` using `requests.post` — a fourth hand-rolled path, distinct from the two shared helpers *and* from the bash scripts. Docstring calls the routing "canonical — do not change"~~ |
| ~~`src/acars_watcher/acars_watcher.py:239`~~ | ~~`NTFY_TOPIC`, **defaulting to `flight-alerts`**~~ | ~~JSON-payload POST~~ |
| ~~`src/ais_watcher/ais_watcher.py:98`~~ | ~~`NTFY_TOPIC`, **defaulting to `flight-alerts`**~~ | ~~Vessel MMSI hits from the local AIS decoder. Note the default topic is `flight-alerts`, not `vessel-alerts` — likely unintended, but recorded here as observed rather than silently corrected~~ |
| ~~`src/poller/tools/watchlist_import.py:161`~~ | ~~`dispatch` via `_fire_ntfy_dual`~~ | ~~Bulk watchlist import notifications~~ |
| ~~`src/poller/main.py:274-281`~~ | ~~operator-chosen, **defaults `ops-health`**~~ | ~~The `push_test_alert` trigger handler: an admin trigger file can publish an arbitrary message to an arbitrary topic at an arbitrary priority via `pusher_main.send_test_alert()`. The only path on the platform where the topic is fully caller-supplied~~ |

**~~Standalone scripts (missing from the section above)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Publishers this catalog previously missed (added 2026-08-19) › Standalone scripts (missing from the section above)

~~All post to `ops-health` unless noted; each rolls its own `ntfy_send`/ `ntfy_alert` with no retry, per the "How to read this" preamble.~~

| ~~Script~~ | ~~Priority~~ | ~~Notes~~ |
|---|---|---|
| ~~`scheduled-integrity-sweep.sh`~~ | ~~default 2~~ | ~~✅ "INTEGRITY SWEEP FAILED" — 10 pushes in 12 h. Fires whenever tracked files are edited but not yet re-signed; see CLAUDE.md's manifest note before treating it as an incident~~ |
| `scheduled-integrity-sweep.sh` (2026-10-23) | p5 first, p4 reminder, p3 cleared | "INTEGRITY SWEEP FAILED" / "BUILD PROVENANCE FAILED" and siblings. The body names the failing check (provenance: each failing image and its reason; manifest: reason, file count, up to 5 paths). Repeats of the same failure collapse: one p5 page, then a "(still failing)" p4 reminder at most every 2 h, then one p3 "CLEARED" on recovery (`scripts/lib/sweep_alerts.sh`, state under the sweep's `alerts/` dir). |
| ~~`brief-fallback-monitor.sh`~~ | ~~**`max`** (5)~~ | ~~✅ "⛔ BRIEF LLM DOWN: corporatetraveldc-ops-brief" (8) and "…-ep-advance" (2). Topic overridable via `BRIEF_FALLBACK_TOPIC`. One of only a handful of max-priority publishers~~ |
| <del>~~`ollama-swap-alert.sh`~~</del> | ~~—~~ | ~~**Retired with the 2026-08-27 Ollama → llama.cpp cutover** — the script no longer exists in `scripts/` (verified 2026-09-03)~~ |
| ~~`sdr-crashloop-guard.sh`~~ | ~~default 4~~ | ~~✅ "SDR stack auto-stopped: ultrafeeder". Like thermal-ingest-guard, this one *stops* things — a stopped SDR stack means no local ADS-B/ACARS alerting~~ |
| ~~`claude-md-drift-daily.sh`~~ | ~~default 3~~ | ~~✅ "CLAUDE.md drift found", tags `memo`~~ |
| <del>~~`ollama-wedged-detector.sh`~~</del> | ~~—~~ | ~~**Retired with the 2026-08-27 Ollama → llama.cpp cutover** — the script no longer exists in `scripts/` (verified 2026-09-03)~~ |
| ~~`governor-watch.py:134`~~ | ~~3 on corrected drift, **5** on "FIX FAILED"~~ | ~~Hand-rolled `ntfy_alert`, posts to `/ops-health`~~ |
| ~~`dns-anomaly-watch.py`~~ | ~~4 default, **5** on "ANOMALY" or a denylist gap~~ | ~~Hand-rolled `ntfy_alert`, posts to `/ops-health`. Consolidated 2026-08-29: adds blocked-hit-frequency tracking (how often a denylisted `TRACKED_ANOMALY_ENDPOINTS` domain still gets queried, Pi-hole `STATUS_DENYLIST` code) and discovery-pattern gap stats (mean/median days between new anomalies found), plus a read-only denylist-gap check (priority 5) since this script has no privilege to run `pihole deny` itself. Generalized, platform-agnostic twin of the same four capabilities lives in the public `agentic-management-tooling-mcp` repo as `gig_mobility/endpoint_anomaly.py` — a separate implementation, not imported by this script (see this script's own docstring for why)~~ |
| ~~`failover-kickover-guardrail.py:131`~~ | ~~4 default, **5** on double failure~~ | ~~Hand-rolled `_ntfy_alert()`, posts to `ops-health`. Priority 5 when it detects a push AND REST double failure for `nws` (`push:nws`) / `notam` (`push:fns`) and force-fires a `refresh_feed` trigger — the only feed guard on the platform that takes an action rather than only reporting. User timer `corporatetraveldc-failover-kickover-guardrail.timer`, every 5 min, enabled 2026-08-21~~ |
| ~~`ntfy-topic-count-watchdog.sh`~~ | ~~default 3~~ | ~~Warns past 140 topics — the guard rail behind the "scope is bounded to eight zones" decision in ALERT_ARCHITECTURE.md §6~~ |
| ~~`acars-feed-silence-watchdog.sh`~~ | ~~default 3~~ | ~~Timer currently `disabled`~~ |
| ~~`adsb-feed-silence-watchdog.sh`~~ | ~~default 3~~ | ~~Timer currently `disabled`~~ |
| ~~`adsb-link-watchdog.sh`~~ | ~~default 3~~ | ~~Timer currently `disabled`~~ |
| ~~`runner-health-watchdog.sh`~~ | ~~4 on auto-restart, 5 + 30-min cooldown on failed restart~~ | ~~**Posts to `hot-alerts`, NOT `ops-health`** — the one exception to this table's "all post to ops-health unless noted" preamble. Added 2026-09-05. Both priorities relay via `X-Email` to the operator inbox. Guard-tier-aware since the same day (see GUARDRAILS_JUSTIFICATION.md/ALERT_ARCHITECTURE.md) — skips restart+page entirely at thermal-ingest-guard tier=2 (LOCKDOWN), since a not-active runner is then a deliberate shed, not an outage. Every 5 min.~~ |

~~Not publishers despite matching a naive `grep ntfy`: `scripts/brief-model-matrix.sh` (the word appears only inside a model persona prompt), `scripts/session-restore.sh`, `scripts/smoke-test-platform.sh`, `scripts/stack-boot-ctl.sh`, `scripts/deploy-acars-stack.sh`, `scripts/populate-secrets.sh`, `scripts/scrub-public-tree.py`, and `src/runner/main.py` (which *proxies* ntfy SSE to the ops dashboard and, in `DEMO_MODE`, synthesises fake events — it never publishes to the real broker).~~

**~~Sector/corridor coalescing (new, 2026-07-20)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Sector/corridor coalescing (new, 2026-07-20)

~~`shared/sector_coalesce.py` sits between TFMS's RSTR/GDP/GS/APTC/GADV alert paths and the actual ntfy fire. Every event first resolves to a named sector (`DC_LOCAL`, `NEW_YORK`, `BOSTON`, `ST_LOUIS`, `ATLANTA`; `OCEANIC_ATLANTIC` and `GULF` are defined but empty — no real captured sample this session confirmed a facility code for either, left honest rather than guessed), then:~~

- ~~**Escalation**: if the sector's rolling 15-minute event count is >=3x the count in the 15 minutes before that (with a floor so a single event never trivially "escalates" against an empty baseline), the alert title gets an `[ESCALATING/{sector}]` prefix and priority bumps by 1 (capped at 5).~~
- ~~**Silence**: an operator can silence a sector or a feed independently via `POST /api/v1/sectors/{sector}/silence` or `POST /api/v1/sectors/feed/{feed_name}/silence` — off by default, persisted to `/var/lib/corporatetraveldc/sector_coalesce_silence.json` so it survives the frequent preventive ingest restarts. Silencing suppresses the ntfy push but does NOT stop counting, so escalation detection stays accurate underneath and un-silencing later shows the true trend rather than a blank slate.~~
- ~~**Query**: `GET /api/v1/sectors` (per-sector rollup, including which feeds are contributing) and `GET /api/v1/sectors/by-feed` (reverse — which sectors a given feed is touching) expose both directions the operator asked for.~~

<del>~~Not yet wired: FDPS/ITWS/AIM alert paths still fire directly rather than through sector coalescing (TFMS was the highest-overlap starting point given today's parser work). Extending coalescing to the other feeds is a natural next increment if the sector/trend view proves useful in practice.~~</del>

~~**Superseded 2026-08-19 — all three are wired, and so is STDDS.** That "next increment" landed on 2026-08-02/03. Every SWIM parser now calls `shared/sector_coalesce.py::fire_family_alert()`; the complete live set of call sites is:~~

| ~~Parser~~ | ~~Line(s)~~ | ~~family, feed_name~~ | ~~Notes~~ |
|---|---|---|---|
| ~~`tfms_parser.py`~~ | ~~`:583`, `:1262`, `:1348`~~ | ~~`tfms` / `tfms`, `tfms_aptc`, `tfms_gadv`~~ | ~~RSTR-GDP-GS, APTC, GADV — three *distinct* feed_names, not one. DC-only `_DC_FACILITIES` gate replaced by `is_tracked_facility()` on the RSTR/GDP/GS and GADV paths; APTC alone is still DC-only~~ |
| ~~`tbfm_parser.py`~~ | ~~`:323`~~ | ~~`tbfm` / `tbfm`~~ | ~~base_priority 2~~ |
| ~~`fdps_parser.py`~~ | ~~`:923`~~ | ~~`fdps` / `fdps`~~ | ~~base_priority 3~~ |
| ~~`itws_parser.py`~~ | ~~`:696`~~ | ~~`itws` / `itws`~~ | ~~base_priority 4, **in addition to** the retained direct `wx-alerts` push~~ |
| ~~`aim_parser.py`~~ | ~~`:317`~~ | ~~`fdps` / `fdps_notam`~~ | ~~flight-restriction NOTAMs, `escalating_only=False`, `isolate=True`, base_priority 4~~ |
| ~~`aim_parser.py`~~ | ~~`:335`~~ | ~~`aim_fns` / `aim_fns`~~ | ~~base_priority 3, **in addition to** the retained direct `nas-alerts` push~~ |
| ~~`smes_parser.py`~~ | ~~`:390`, `:584`, `:902`, `:1047`~~ | ~~`stdds` / `stdds`, `stdds_surface`, `stdds_safety`, `stdds_taxi`~~ | ~~see the STDDS section above~~ |

~~Two direct (non-coalesced) legacy pushes were deliberately kept rather than migrated: ITWS→`wx-alerts` and AIM-residual→`nas-alerts`. Both are shared topics whose subscribers would have lost visibility on a clean cutover, so those feeds now publish twice. VIP paths (Marine One→`tfr-alert`, VIP NOTAM→`hot-alerts`) are intentionally never coalesced — every single event is independently critical regardless of trend.~~

~~The per-sector *silence* controls described immediately above, and the per-topic enable/throttle/sanitize controls described in the 2026-08-11 addendum, apply **only** to pushes that go through `fire_family_alert()`. Direct pushes — including the two retained legacy ones in this very section — ignore them entirely. See `docs/ALERT_ARCHITECTURE.md` §1.~~

**~~Push reliability (found + fixed 2026-07-20)~~** *(former heading)*


### Alert Reference — ntfy topics, triggers, and dedup logic › Push reliability (found + fixed 2026-07-20)

~~Both `_fire_ntfy_dual` (shared/watchlist.py) and `send` (common/ntfy_push.py) were firing exactly once with no retry. Over a 90+ minute window this session, pushes to `nas-alerts` and `dispatch` intermittently returned `403 Forbidden` — with nothing in ntfy's own server logs to explain it (its `messages_published` counter climbed steadily and healthily through the same windows, and a manual replay of an identical failed request succeeded immediately). This points to a transient client/network-path hiccup — six SWIM feed threads plus the poller/pusher/web containers all potentially hitting ntfy at once under rootless podman networking is the leading suspect — rather than a deterministic auth or config bug. Root cause not fully confirmed.~~

~~Both push paths now retry up to 3 times with exponential backoff (0.5s, 1s) before giving up, and log the response body on final failure (previously only the status line was logged). Confirmed live: one push hit 403 on attempt 1 and succeeded on retry 2, 0.5s later — an alert that would previously have silently vanished.~~

~~**Known earlier fixes in this area, for context:**~~

- ~~ntfy's default rate limits (`visitor-request-limit-burst`/`-replenish`) are tuned for a public multi-tenant instance and were 429-ing internal container traffic (`behind-proxy: true` with no reverse proxy in the internal container→host path collapses visitor identity to ~4 buckets). Raised generously in `config/ntfy/server.yml` — this is a *different* status code (429 vs. the 403 above) and a different root cause.~~
- ~~`container-mem-watch.sh` and `scheduled-ingest-restart.sh` had a bug (fixed 2026-07-19, predating this session) where `NTFY_TOKEN` was read from the wrong env file entirely, causing every alert from those two scripts to silently 403 from day one. Already fixed; mentioned here only because it's the same failure mode (silent 403) with a different, fully root-caused cause — worth keeping distinct from the still-open one above in any future investigation.~~

~~**`NTFY_FALLBACK_URL` — built, wired, never configured (checked 2026-07-27):** `common/ntfy_push.py`'s `send()` is the only one of the three alert paths (see "How to read this") with a fallback mechanism: if the primary ntfy URL (`NTFY_URL`, currently `http://host.containers.internal:2586` — resolves to the self-hosted ntfy container, reachable from containers on this host or from the operator's phone over Tailscale) is unreachable (connection error or timeout, not an HTTP error status), `send()` retries the identical request against `config.ntfy_fallback_url()` (`NTFY_FALLBACK_URL` in `dispatch.env`). The docstring calls this "native fallback on :2587" — i.e., a second ntfy listener that wouldn't require being on the tailnet to reach, for a topology where an operator doesn't want every alert path fully gated behind VPN lockdown. As of this check: `NTFY_FALLBACK_URL` is unset in both `dispatch.env` and `dispatch-secrets.env`, and nothing in the ntfy Quadlet (either copy) actually publishes a `:2587` port — only `2586:2586`. So this is real, tested-shaped code with nowhere to land: if the primary ntfy endpoint ever becomes unreachable, `common/ntfy_push.py` callers correctly attempt the fallback and get nothing, same as if the mechanism didn't exist. Also worth noting: even if `NTFY_FALLBACK_URL` were configured, it would only help the `common/ntfy_push.py` path — the `shared/watchlist.py` dual-fire helper and every standalone bash script/thermal-ingest-guard.py above have no fallback of their own and would still go dark if the primary ntfy endpoint became unreachable. Whether this is worth building out (a real `:2587` listener, or a different non-Tailscale reachability path entirely) versus leaving as documented-but-dormant is an operator call, not something this doc is resolving.~~
