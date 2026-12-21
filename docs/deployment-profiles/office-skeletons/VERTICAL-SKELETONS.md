# Vertical skeletons: CMO, CPA, Gig worker, Content creator, Independent journalist

> **Design only, disabled templates, nothing installed.** Drafted 2026-11-27 (UTC) by
> ctdc-agent-anthropic-claude-ea at the operator's request. It extends [`README.md`](README.md) (the CFO, EA and
> CoS office skeletons) to the five pack profiles that had no services yet: `cmo`, `cpa`, `gig-worker`,
> `content-creator` and `independent-journalist`.
>
> - The profile JSONs are unchanged; the `integrations.optional` snippets below are what each would get.
> - Turning any of it on is a separate operator decision.
> - Tags and digests were checked 2026-11-27. Re-check them at enable.

## Rules (the same as the office skeletons)

- **Reuse before adding.** Use what already exists first:
  - the platform's own pieces;
  - the shared office services: `pgsql-office`, `valkey-office`, Paperless-ngx, Firefly III, Vikunja;
  - Nextcloud apps on the existing instance: Calendar, Contacts, Tasks, Deck, Collectives, Tables, and core Files
    with share links.

  Add a container only where nothing fits a module.
- **PostgreSQL only**, through `corporatetraveldc-pgsql-office`: one database and one role per service, scram,
  platform roles refused. Any SQLite default is overridden; a MySQL-only app is rejected.
- **Pinned arm64 tags**, with no `:latest` and no `AutoUpdate=`. A project that publishes only moving tags is pinned
  by its arm64 **digest**.
- **Units:**
  - **Secrets:** each service has its own secrets file, `/etc/corporatetraveldc/<svc>-secrets.env`. Non-secret
    settings are `Environment=` lines.
  - **No `[Install]` section.** The units live only in the live `office-skeletons/` subdirectory.
  - **Limits:** `Slice=production.slice`, `NoNewPrivileges=true`, a memory cap and a CPU quota.
- **Networks:**
  - `office-db` is internal.
  - Apps also join `office-web`, published on tailnet-only ports. These continue from 8104; 8101-8103 belong to
    the office skeletons, and 8110 onward is reserved for the EMCOMM radio containers.

**RAM budget.** The box is a Raspberry Pi 5 with 4 cores and 15 GB, about 3 GB free with the dispatch stack up
(2026-11-27). So:
- **One vertical at a time.** The office skeletons and these verticals are mutually exclusive; never two at once.
- **The shared core**, when enabled: `pgsql-office` 384m + `valkey-office` 64m = 448m.
- **A ceiling of 1.5 GB of caps per vertical** on top of the core, so under 2 GB in total. That leaves at least
  1 GB of headroom for dispatch.
- **Enabling waits on load.** Turning a vertical on waits on `relay-wait-load.sh`, like any heavy step.

## CMO (`cmo`)

- **Protected data:** `customer_profiles`, `consent_records`, `ad_attribution`.
- **Human approvals:** `launch_campaign`, `export_audience`, `approve_ad_spend`.

| Module / source | Maps to | Kind |
|---|---|---|
| dashboard, tasks, notifications, audit, local_knowledge | platform core (base profile) | platform |
| campaign_planning | Nextcloud Deck: a board per campaign, with columns following the state machine | shared |
| content_approvals | Deck card approvals + Collectives for briefs; `launch_campaign` stays a human signature | shared |
| brand_governance | Collectives (brand book) + Paperless-ngx (signed brand assets of record) | shared |
| consent_register | Nextcloud Tables: one row per consent record, with source and timestamp | shared |
| budget (object) | Firefly III budget per campaign; `approve_ad_spend` is human-signed | shared |
| analytics (source + module), attribution | **Umami** (UTM campaign attribution, first-party, cookieless) | new |
| crm | Lite: Contacts + Tables. Full: **Twenty** (optional) | shared / new, optional |
| ad_platform | No service: platform exports imported as files; no ad-platform credentials on the box by default | workflow |

| New service | Image (checked 2026-11-27) | RAM | Licence | PostgreSQL |
|---|---|---|---|---|
| Umami | `ghcr.io/umami-software/umami:3.5.0` (multi-arch; pin the arm64 digest) | ~200 MB, cap 256m | MIT | default since v3 (needs 12.14+) |
| Twenty (optional) | `twentycrm/twenty:<exact at enable>`: arm64 builds exist, but the current line was unclear (v1.19 on Docker Hub, v2.x in reviews) | server + worker ~1.0-2.1 GB; cap 1280m total | AGPL-3.0 | PostgreSQL 15+ (the office instance runs 16); Redis is `valkey-office` |

**Budget:**
- Lite (Umami + Firefly + Paperless): 1,664m.
- With Twenty in place of Paperless: 1,920m. That is over the ceiling, so the full CRM means dropping Paperless.

```json
"integrations": {
  "optional": [
    {"id": "umami", "kind": "container", "unit": "corporatetraveldc-umami", "state": "disabled", "shared_with": ["content-creator"], "note": "first-party analytics and UTM attribution; no cookies"},
    {"id": "nextcloud-deck", "kind": "nextcloud_app", "state": "installed_disabled", "note": "campaign boards"},
    {"id": "nextcloud-collectives", "kind": "nextcloud_app", "state": "installed_disabled", "note": "brand book, briefs"},
    {"id": "nextcloud-tables", "kind": "nextcloud_app", "state": "installed_disabled", "note": "consent register; lite CRM"},
    {"id": "firefly-iii", "kind": "container", "unit": "corporatetraveldc-firefly", "state": "disabled", "shared_with": ["cfo"], "note": "campaign budgets"},
    {"id": "twenty", "kind": "container", "unit": "corporatetraveldc-twenty", "state": "disabled", "note": "optional full CRM; heaviest service in the pack"},
    {"id": "pgsql-office", "kind": "database_instance", "unit": "corporatetraveldc-pgsql-office", "state": "disabled"}
  ],
  "forbidden": ["sqlite_backend", "platform_env_files", "production_database", "ad_platform_credentials_on_box"]
}
```

**Open questions:**
1. Is the lite CRM enough, or is Twenty wanted at about 1.3 GB?
2. Should ad-platform data ever arrive by API (that means credentials on the box), or only as exports?
3. Where would Umami's tracking script be served: the members site, or nothing public at all?

## CPA (`cpa`)

- **Protected data:** `tax_identifiers`, `financial_records`, `client_identity`.
- **Human approvals:** `file_return`, `release_workpapers`, `submit_client_data`.

| Module / source | Maps to | Kind |
|---|---|---|
| core modules | platform core | platform |
| client_intake | a Deck card per engagement + Contacts for the client | shared |
| document_requests, secure_client_portal | Nextcloud Files with password-protected, expiring, upload-only share links ("file drop") | shared |
| workpapers, evidence | Paperless-ngx (OCR, tags per engagement, document of record) + Collectives for workpaper notes | shared |
| tax_calendar | Nextcloud Calendar: a deadline calendar per jurisdiction | shared |
| reconciliation, accounting_ledger | Firefly III (bank vs ledger) + the **Firefly III data importer** for statements | shared + new |
| engagement_reviews, review_note | a Deck review column + Collectives; `release_workpapers` is human-signed | shared |
| tax_software | No service: commercial tax software stays external; returns arrive as PDFs into Paperless | workflow |

| New service | Image | RAM | Licence | PostgreSQL |
|---|---|---|---|---|
| Firefly III data importer | `fireflyiii/data-importer:version-2.x`, exact tag pinned at enable (newest stable unconfirmed 2026-11-27); arm64 builds listed | ~150 MB, cap 192m | AGPL-3.0 | stateless (uses Firefly's API) |

**Budget:** Paperless 1024 + Firefly 384 + importer 192 = 1,600m.

```json
"integrations": {
  "optional": [
    {"id": "paperless-ngx", "kind": "container", "unit": "corporatetraveldc-paperless", "state": "disabled", "shared_with": ["cfo", "executive-assistant"], "note": "workpapers and evidence of record"},
    {"id": "firefly-iii", "kind": "container", "unit": "corporatetraveldc-firefly", "state": "disabled", "shared_with": ["cfo"], "note": "reconciliation"},
    {"id": "firefly-importer", "kind": "container", "unit": "corporatetraveldc-firefly-importer", "state": "disabled", "shared_with": ["cfo", "gig-worker"], "note": "bank statement import (CSV/CAMT)"},
    {"id": "nextcloud-calendar", "kind": "nextcloud_app", "state": "installed_disabled", "note": "tax calendar"},
    {"id": "nextcloud-deck", "kind": "nextcloud_app", "state": "installed_disabled", "note": "engagements and review notes"},
    {"id": "nextcloud-collectives", "kind": "nextcloud_app", "state": "installed_disabled", "note": "workpaper notes"},
    {"id": "pgsql-office", "kind": "database_instance", "unit": "corporatetraveldc-pgsql-office", "state": "disabled"}
  ],
  "forbidden": ["sqlite_backend", "platform_env_files", "production_database", "tax_identifiers_in_logs"]
}
```

**Open questions:**
1. Nextcloud `calendar` is already enabled live (README, corrected 2026-10-25). Does the tax calendar share it?
2. Are client portal links allowed off the tailnet at all? Today exposure is `private_overlay` only.
3. Workpaper retention periods need setting before Paperless holds real files.

## Gig worker (`gig-worker`)

- **Protected data:** `location_history`, `earnings`, `customer_trip_metadata`.
- **Human approvals:** `submit_tax_data`, `share_trip_history`, `export_personal_data`.

| Module / source | Maps to | Kind |
|---|---|---|
| core modules | platform core | platform |
| platform_export_import, trip_ledger, earnings_analysis, platform_data_export | agentic-management-tooling-mcp `gig_mobility` (`uber_report.uber_run_all`: census, format fingerprint, analyses) and the operator-only longitudinal store (`personal-exports/<platform>/history/`) | platform |
| expense_capture | Paperless-ngx (receipt of record) | shared |
| bank_statement_import, payout | Firefly III + the Firefly III data importer | shared |
| mileage_log, odometer_import | Firefly III tags per shift + a Nextcloud Tables mileage log; the odometer import is a CSV workflow | shared / workflow |
| tax_estimates | No service: computed from the ledger by the toolkit; `submit_tax_data` stays human-signed | workflow |
| safety_notes | Nextcloud Collectives | shared |

- **New services:** none beyond the shared data importer.
- **Budget:** 1,600m, or 576m with receipts kept in Files instead of Paperless.

```json
"integrations": {
  "optional": [
    {"id": "gig-mobility-toolkit", "kind": "platform_module", "state": "disabled", "note": "agentic-management-tooling-mcp gig_mobility; exports stay in the operator-only store, never the vault"},
    {"id": "firefly-iii", "kind": "container", "unit": "corporatetraveldc-firefly", "state": "disabled", "shared_with": ["cfo", "cpa"], "note": "payouts, expenses, one tag per shift"},
    {"id": "firefly-importer", "kind": "container", "unit": "corporatetraveldc-firefly-importer", "state": "disabled", "shared_with": ["cfo", "cpa"], "note": "bank statements"},
    {"id": "paperless-ngx", "kind": "container", "unit": "corporatetraveldc-paperless", "state": "disabled", "shared_with": ["cfo", "cpa", "executive-assistant"], "note": "receipts"},
    {"id": "nextcloud-tables", "kind": "nextcloud_app", "state": "installed_disabled", "note": "mileage log"},
    {"id": "pgsql-office", "kind": "database_instance", "unit": "corporatetraveldc-pgsql-office", "state": "disabled"}
  ],
  "forbidden": ["sqlite_backend", "platform_env_files", "production_database", "reverse_geocoding_without_consent"]
}
```

**Open questions:**
1. Does the vertical keep trip coordinates at all, or only zones? The toolkit refuses `gig_normalize_export` on
   coordinate files without `geocode=True`.
2. Where does the toolkit run inside a deployment: a container, or the operator's CLI as today?

## Content creator (`content-creator`)

- **Protected data:** `audience_analytics`, `creator_financials`.
- **Human approvals:** `publish`, `sponsor_commitment`, `license_asset`.

| Module / source | Maps to | Kind |
|---|---|---|
| core modules | platform core | platform |
| editorial_calendar | Nextcloud Calendar + Deck (the idea-to-published state machine as columns) | shared |
| publishing_queue, blog_cms | **The existing publish pipeline:** the static members site, its publish script and the Substack feed relay. Ghost and WordPress are rejected (MySQL only). | platform |
| asset_library | Nextcloud Files (originals) + Paperless-ngx for licences and releases | shared |
| rights_tracking, license_asset | Nextcloud Tables: asset, licence, term, territory, expiry | shared |
| transcription | **whisper.cpp server** | new |
| rss | **FreshRSS** | new, shared |
| analytics (source + module) | Umami (shared with the CMO) | new, shared |
| video_platform | No service: platform analytics arrive as exports; uploads stay a human act (`publish`) | workflow |
| creator_financials, sponsor_deliverable | Firefly III: sponsor income, one tag per deliverable | shared |

| New service | Image (checked 2026-11-27) | RAM | Licence | PostgreSQL |
|---|---|---|---|---|
| whisper.cpp server | ~~`ghcr.io/ggml-org/whisper.cpp` (amd64 + arm64). Only moving tags are published, so **pin the arm64 digest**. The old `ggerganov/` name has no arm64 manifest.~~ (corrected 2026-12-21: the upstream image runs Ubuntu 22.04, so the unit now runs `localhost/corporatetraveldc-whisper:latest`, built from `Containerfile.whisper`: whisper.cpp v1.9.6, commit `96ec4d98`, on Debian 13 trixie) | `base.en` model ~300-500 MB while transcribing; cap 768m, `Nice=10`, `CPUQuota=200%` | MIT | none (stateless) |
| FreshRSS | `freshrss/freshrss:1.31.0` (a security release, 2026-11-23); official arm64 builds | ~100-150 MB, cap 192m | AGPL-3.0 | supported |

**Budget:** whisper 768 + FreshRSS 192 + Umami 256 + Firefly 384 = 1,600m.

```json
"integrations": {
  "optional": [
    {"id": "whisper-cpp", "kind": "container", "unit": "corporatetraveldc-whisper", "state": "disabled", "note": "local transcription; audio never leaves the box"},
    {"id": "freshrss", "kind": "container", "unit": "corporatetraveldc-freshrss", "state": "disabled", "shared_with": ["independent-journalist"], "note": "feed reader"},
    {"id": "umami", "kind": "container", "unit": "corporatetraveldc-umami", "state": "disabled", "shared_with": ["cmo"], "note": "audience analytics, first-party"},
    {"id": "firefly-iii", "kind": "container", "unit": "corporatetraveldc-firefly", "state": "disabled", "shared_with": ["cfo"], "note": "sponsor income"},
    {"id": "nextcloud-deck", "kind": "nextcloud_app", "state": "installed_disabled", "note": "editorial pipeline"},
    {"id": "nextcloud-tables", "kind": "nextcloud_app", "state": "installed_disabled", "note": "rights tracking"},
    {"id": "executivestandard-publish", "kind": "platform_module", "state": "disabled", "note": "existing static-site + Substack feed pipeline; publish stays human-signed"},
    {"id": "pgsql-office", "kind": "database_instance", "unit": "corporatetraveldc-pgsql-office", "state": "disabled"}
  ],
  "forbidden": ["sqlite_backend", "platform_env_files", "production_database", "mysql_only_cms"]
}
```

**Open questions:**
1. Should whisper.cpp share the llama server's long lane (one heavy model job at a time), or stay its own unit
   that waits on load?
2. Which model? `base.en` fits the cap; `small` needs about 1 GB.
3. Does the platform's own RSS ingest already cover the feeds, making FreshRSS a reader only?

## Independent journalist (`independent-journalist`)

- **Protected data:** `source_identity`, `sensitive_interviews`, `unpublished_investigations`.
- **Human approvals:** `reveal_source_identity`, `publish`, `release_unredacted_material`.

| Module / source | Maps to | Kind |
|---|---|---|
| core modules (audit with hash chain) | platform core: the signed manifest, the hash-chained audit, the leak guard | platform |
| source_protection | **No service:** policy plus platform controls. No source names in any shared store; the leak scanner's privacy lists; a separate encrypted folder. SecureDrop is out of scope (it needs dedicated hardware, not a container). | workflow |
| evidence_ledger, document_repository, public_records | Paperless-ngx (OCR, checksum and date of receipt) + the platform audit hash chain | shared |
| fact_checking, claim | Nextcloud Tables (claim, source class, status, checker) + Collectives | shared |
| corrections | Collectives (public corrections log) + the publish pipeline | shared |
| editorial_calendar | Calendar + Deck (lead to corrected) | shared |
| publishing_queue | the existing publish pipeline; `publish` is human-signed | platform |
| rss | FreshRSS (shared with the content creator) | new, shared |
| interview (object), transcription | whisper.cpp (shared) | new, shared |

- **New services:** none of its own; FreshRSS and whisper.cpp are shared with the content creator.
- **Budget:**
  - Paperless 1024 + FreshRSS 192 + whisper 768 = 1,984m, which is over the ceiling.
  - So whisper runs **on demand only**: started for a transcription batch, then stopped.
  - That leaves 1,216m of always-on caps.

```json
"integrations": {
  "optional": [
    {"id": "paperless-ngx", "kind": "container", "unit": "corporatetraveldc-paperless", "state": "disabled", "shared_with": ["cfo", "cpa", "executive-assistant", "gig-worker"], "note": "evidence and public records of record"},
    {"id": "freshrss", "kind": "container", "unit": "corporatetraveldc-freshrss", "state": "disabled", "shared_with": ["content-creator"], "note": "feed monitoring"},
    {"id": "whisper-cpp", "kind": "container", "unit": "corporatetraveldc-whisper", "state": "disabled", "shared_with": ["content-creator"], "note": "on-demand only; interview audio never leaves the box"},
    {"id": "nextcloud-tables", "kind": "nextcloud_app", "state": "installed_disabled", "note": "claims and fact checks"},
    {"id": "nextcloud-collectives", "kind": "nextcloud_app", "state": "installed_disabled", "note": "corrections log"},
    {"id": "executivestandard-publish", "kind": "platform_module", "state": "disabled", "note": "publish stays human-signed"},
    {"id": "pgsql-office", "kind": "database_instance", "unit": "corporatetraveldc-pgsql-office", "state": "disabled"}
  ],
  "forbidden": ["sqlite_backend", "platform_env_files", "production_database", "source_identity_in_vault", "cloud_transcription"]
}
```

**Open questions:**
1. Is the source-identity store a separate encrypted volume on the box, or kept off the box entirely?
2. Does `release_unredacted_material` need the redaction tool (block + mosaic, `redact_image.py`) wired in as a
   step?
3. Is legal review (in the state machine) an external reviewer with a share link, or a platform account?

## New containers (all disabled, one vertical at a time)

| Unit | Image | Used by | Port (tailnet) | Memory cap | Networks |
|---|---|---|---|---|---|
| `corporatetraveldc-umami` | `ghcr.io/umami-software/umami:3.5.0` | cmo, content-creator | 8104 | 256m | office-db + office-web |
| `corporatetraveldc-firefly-importer` | `fireflyiii/data-importer:<exact v2.x>` | cpa, gig-worker (and cfo) | 8105 | 192m | office-web (Firefly's API only) |
| `corporatetraveldc-freshrss` | `freshrss/freshrss:1.31.0` | content-creator, independent-journalist | 8106 | 192m | office-db + office-web (egress for feeds) |
| `corporatetraveldc-whisper` | ~~`ghcr.io/ggml-org/whisper.cpp@sha256:<arm64 digest at enable>`~~ (corrected 2026-12-21: `localhost/corporatetraveldc-whisper:latest` from `Containerfile.whisper`, trixie) | content-creator, independent-journalist | 8107 | 768m, `Nice=10`, `CPUQuota=200%` | office-web only; no egress after the model download |
| `corporatetraveldc-twenty` (optional) | `twentycrm/twenty:<exact at enable>` (server + worker) | cmo | 8108 | 1280m combined | office-db + office-web; Redis is `valkey-office` |

That is four new containers plus one optional; everything else is the shared office core or a Nextcloud app.

**Before any of this is built:**
1. Re-check every tag and digest.
2. Add a database and role per service to `pg_hba-office.conf`.
3. Add a `config/<svc>-secrets.env.example` for each.
4. Extend `tests/scripts/test_office_skeletons.py` to cover the new units.
5. Write the profile JSON snippets into each profile and run `validate_profiles.py`.

## Sources (checked 2026-11-27)

- Umami: [GHCR](https://github.com/umami-software/umami/pkgs/container/umami) · [Docker Hub tags](https://hub.docker.com/r/umamisoftware/umami/tags)
- Twenty: [Docker Hub tags](https://hub.docker.com/r/twentycrm/twenty/tags) · [selfhosting.sh](https://selfhosting.sh/apps/twenty/)
- Firefly III data importer: [Docker Hub tags](https://hub.docker.com/r/fireflyiii/data-importer/tags) · [docs](https://docs.firefly-iii.org/how-to/data-importer/installation/docker/)
- whisper.cpp: [README](https://github.com/ggml-org/whisper.cpp) · [GHCR](https://github.com/ggml-org/whisper.cpp/pkgs/container/whisper.cpp) · [issue #2859 (arm64 image name)](https://github.com/ggml-org/whisper.cpp/issues/2859)
- FreshRSS: [Docker Hub](https://hub.docker.com/r/freshrss/freshrss) · [GHCR](https://github.com/FreshRSS/FreshRSS/pkgs/container/freshrss)
