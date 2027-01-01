# Backups

`scripts/backup/ctdi-backup.sh`: encrypted, deduplicated, ledgered backups of the platform, synced to one parameterized off-box target.

**Current state, 2026-11-02 (pre-pentest docs parity):** the nightly `corporatetraveldc-backup.service` run **failed** at 03:42Z (status snapshot; the cause is in the operator's journal and was not visible to the audit). A backlog relay moves the Borg repository to the USB backup volume (`/srv/ctdc-backup-usb/borg`, `BACKUP_REPO`); re-check after it and after the next nightly run. The 2026-10-15 description below is kept for the record.

## Direct backup (2026-11-19, operator): the USB is temporary only, not storage

**Why.** On 2026-11-19 the USB backup stick dropped off the bus. btrfs counted 9,430 read errors, the
kernel set the device `offline`, and the Borg repository on it became unreadable. That left no current
backup anywhere off the box. The last confirmed Proton sync was in October. The NVMe, with 49 GB free,
cannot hold a Borg repository for a 38 GB database.

**What runs now.** `scripts/backup/ctdi-backup-direct.sh` runs nightly at 03:40 UTC from
`corporatetraveldc-backup-direct.timer`. While `BACKUP_MODE=direct`, it replaces
`corporatetraveldc-backup.timer`. Each run produces four objects:

| Object | Contents |
|---|---|
| `dispatch.pgdump.zst.gpg` | The dispatch database, with **LADD table data excluded**. CUI never leaves the box; the ledger records a `#` stamp with row counts. |
| `nextcloud.pgdump.zst.gpg` | The Nextcloud database. |
| `state.tar.zst.gpg` | `/etc/corporatetraveldc`, `/var/lib/corporatetraveldc` without models, vnstat, ntfy, Open WebUI without its cache, the operational config paths, and the private ledger. |
| `volumes.tar.zst.gpg` | `nextcloud-html` (the vault and files) and `protonbridge-data` (the identity only; mail cache, logs and updates excluded). |

Not included, and why:
- the ultrafeeder graphs and history: receiver statistics the feeder rebuilds;
- the demo database: rebuilt with `scrub-demo-source.py --backfill`;
- models: pinned by digest;
- caches.

**How each object is handled.** Nothing is kept on the box after a successful run.
1. It is dumped, compressed (`zstd -6`, the only compression pass, since pg_dump runs at `-Z 0`) and
   encrypted to the operator's **public** key as it is written to a staging folder.
2. Its ciphertext sha256, sha1 and size are taken as it is written (`stream_tap.py`). Writing goes
   through `stage_guard.py limit`, so it can never fill a disk.
3. The staged file is re-read and must match those hashes.
4. It is uploaded with `rclone copy`: one transfer, the existing rate guard, a retry on a stall, and
   never on the metered uplink.
5. The remote copy is checked by size, and by sha1 where the backend reports one.
6. Only then is the staged file deleted.

A run that misses any object is PARTIAL. It is recorded `ok=false`, retention is skipped, and the unit
fails so OnFailure alerts.

**Why stage at all instead of streaming.** pg_dump holds one database snapshot open for its whole run.
Streaming a 10–20 GB dump at the 2.5 MB/s upload cap would hold that snapshot for one to two hours. That
blocks vacuum and bloats busy tables. Dumping to a local file takes minutes; the slow upload then reads
the finished file.

**Where it stages (operator, 2026-11-21: the stick is temporary only, never the stage or storage):**
1. The NVMe (`BACKUP_DIRECT_NVME_STAGE`), if `stage_guard` says the estimate fits above the 10 GB reserve.
2. Otherwise, only with `BACKUP_DIRECT_USB_OVERFLOW=1` (default 0), the USB (`BACKUP_DIRECT_STAGE`), as an
   overflow stage deleted at the end of the run like the NVMe one.
3. Otherwise objects stream straight to the remote, but only those under `BACKUP_DIRECT_STREAM_MAX_GB`
   (2). A dispatch dump that cannot be staged is **skipped with an alert**, never streamed for hours.

The stick counts as present only when its block device's sysfs state is `running`, it is mounted
read-write and a 1 MiB write-and-read probe passes. `findmnt` alone is not enough: on 2026-11-19 it still
showed the dead stick as mounted.

**The stick's two temporary roles:**
- **Offline outbox** (`BACKUP_DIRECT_OUTBOX`, default `/srv/ctdc-backup-usb/outbox-direct`). When an upload
  fails, or the uplink is the metered hotspot, the already-encrypted, re-read object is copied to the
  stick, verified against its write-time hash and removed from the NVMe; the rest of that run goes
  straight to the outbox without trying to upload. The run still fails (PARTIAL), so OnFailure alerts.
  Each later run first delivers what is waiting (upload, remote check, then delete from the stick) under
  the original run's folder, and records each object in the ledger with `staged: outbox`. At most
  `BACKUP_DIRECT_OUTBOX_KEEP` (2) runs wait; older ones are dropped, since newer runs supersede them. A
  streamed object cannot be held. To let the outbox fill while the box is on the hotspot, name the direct
  backup in `HEAVY_METERED_ALLOW`; nothing is ever uploaded over the metered link.
- **Second channel** (`BACKUP_DIRECT_CARRY`, default `/srv/ctdc-backup-usb/carry-direct`). Put a file named
  `CARRY-NEXT-RUN` on the stick, and that night's run also copies all four encrypted objects there,
  verified, for carrying off the box. The flag clears itself once all four are copied. Carry copies are
  deleted after `BACKUP_DIRECT_CARRY_KEEP_DAYS` (14) days. They are encrypted to the operator's key like
  the Proton copies; LADD data is excluded the same way.

The old Borg repository on the stick is left untouched, read-only, until the operator decides what to do
with it.

**Encryption and restore.**
- **Two layers:** gpg public-key encryption to `BACKUP_DIRECT_GPG_RECIPIENT`, then Proton Drive's own
  end-to-end encryption. The recipient key must have a usable encryption (sub)key, or the run refuses
  to start.
- **The box never holds the private key.** It imports only `BACKUP_DIRECT_GPG_PUBKEY` into a throwaway
  keyring with `--no-autostart`; no agent is started and nothing is cached.
- **Manual restore, on a machine holding the operator's private key:**

  ```
  rclone copy proton:ctdi-backup-direct/<run>/ ./restore/
  gpg --decrypt restore/dispatch.pgdump.zst.gpg | zstd -d > dispatch.pgdump
  pg_restore --list dispatch.pgdump | head
  pg_restore -d <db> --clean --if-exists dispatch.pgdump
  gpg --decrypt restore/state.tar.zst.gpg | zstd -d | tar -tvf - | head
  ```

  Compare each file's sha256 with `MANIFEST.json` and the ledger before decrypting.
- **Automated weekly check** (`backup-restore-test-direct.sh`, Sunday 05:30 UTC). The box cannot
  decrypt, so the check:
  - streams every object of the newest complete run back from the remote and checks its size and
    sha256 against the write-time ledger entry, writing nothing to disk;
  - checks with `gpg --list-packets` that the dispatch dump is encrypted to the recipient's key.

**Retention on the remote.** The newest run of each of the last 7 days, 4 ISO weeks and 3 months is
kept (`direct_retention.py`). Rules:
- It only ever considers folders named like `20261119T034000Z` under `BACKUP_TARGET_DIRECT`.
- It refuses to run if that path equals, or nests with, `BACKUP_TARGET`. The old Borg mirror at
  `proton:ctdi-backup` is never touched.
- It is skipped after a PARTIAL run.

**Freshness.** With `BACKUP_MODE=direct`, `backup_freshness.py` fails when:
- the last **complete** direct run is older than 36 h;
- the direct restore test is older than 8 days, or failed.

The Borg checks are not applied in that mode.

**Expected nightly upload.** Measured live sizes on 2026-11-19: dispatch 38 GB live, of which 27 GB is
`demo_snapshots` out-of-line (toasted) data, already pglz-compressed in place, and 4.9 GB is indexes, which a dump does not
contain. The compressed, encrypted dispatch dump is estimated at roughly 8–20 GB. **Not yet measured:**
the first run's ledger gives the real figure. At the 2.5 MB/s cap (about 9 GB/h), the upload takes
about 1–2.5 h. If that proves too long, the options are a weekly upload of `demo_snapshots`, or a NAS
target.

**Demo snapshots archive: retired 2026-12-10 (operator).** The 2026-12-08 off-box demo archive
(`scripts/backup/demo_archive.py`, timer `corporatetraveldc-demo-archive`, daily 05:20 UTC) is retired with the
whole standing demo stack: the demo is off by default and the recorder that filled `demo_snapshots` no longer
runs. The script, its units and its test are kept only as a record in `scripts/retired-20261210/` and
`.config/systemd/user/retired-20261210/`. Readiness (`/api/v1/demo/readiness`) no longer counts archived days.
Days already uploaded stay in the Proton Drive folder beside the backup's own (`/my-files/ctdi-demo-archive/<day>/`)
and the `demo_archive_days` table (pg_schema/0099, an applied migration, kept) still lists them; such a day is
restored by hand (download with the Proton CLI, then decrypt, decompress and load it) if a one-off demo ever needs
it. `demo_snapshots` itself stays out of the nightly dump (`BACKUP_EXCLUDE_TABLE_DATA`, below).

**Storage, 2026-11-03 (operator: all backup data on the USB):** the Borg repository is
`/srv/ctdc-backup-usb/borg` (`BACKUP_REPO`), and the bulky working files follow it through
`BACKUP_WORK_DIR=/srv/ctdc-backup-usb/work`: the dump stage (~7 GB a run), the local-only LADD dumps
(`work/cui-local/`), the Borg cache (`work/borg-cache/`) and the restore-test scratch.
`BACKUP_REQUIRE_MOUNT=/srv/ctdc-backup-usb` makes a run stop before writing anything when the stick
is not mounted (an unmounted mount point is an empty directory on the NVMe; the first USB run on
2026-11-03 filled the NVMe from the old stage path). Only the small hash-chained ledgers and the lock
stay in `~/.local/state/ctdc-backup`. Paths in the 2026-10-15 description below are the old defaults.

**USB layout, 2026-11-03 (operator):** the whole SanDisk stick is one btrfs filesystem
(label `ctdc-backup`, the original partition 1 plus the former swap and storage partitions added
with `btrfs device add`, no data moved). It is mounted twice: the top level at
`/srv/ctdc-backup-usb` (Borg repository, `work/`) and the `storage` subvolume at `/srv/ctdc-storage`.
There is no swap on the stick any more (flash wear, and a dropped stick left a dead swap entry);
swap is zram plus the NVMe overflow file. Both mounts are `nofail`: with the stick absent the
backup stops at the mount guard and nothing else depends on it.

**Progress lines, 2026-11-03 (operator):** every `BACKUP_HEARTBEAT_MIN` minutes (default 5, 0 = off)
the run logs `progress: <phase>; <N> min in; stage <size>; upload <KiB/s>` -- phases `1/4 dump`,
`2/4 borg create`, `3/4 prune + compact`, `4/4 sync`. Sizes and rates only. Watch a run with
`journalctl --user -fu corporatetraveldc-backup.service`.

**One upload at a time, 2026-11-03:** the Proton sync runs with `--transfers 1 --checkers 2`
(`BACKUP_RCLONE_TRANSFERS`, default 1). With rclone's default of 4, Proton dropped connections
mid-upload (2003 "Upload file empty", closed connections, 502/422) and each failure restarted a whole
Borg segment; the same upload one file at a time finished cleanly the same day.

**Uncompressed dumps, 2026-11-03 (operator):** the dispatch and Nextcloud dumps that go into Borg are
written with `pg_dump -Fc -Z 0` (`BACKUP_DUMP_COMPRESS`, default 0) so Borg deduplicates them in
place and compresses with its own zstd; the earlier `-Z 6` (from the first backup commit, 2026-10-09,
no recorded reason) made every night's dump almost entirely new. The local-only LADD dump never enters
Borg and stays at `-Z 6`. Expect a larger stage (on the USB) and a much smaller nightly delta; measure
it from the ledger's `deduplicated_size` after the first two nights.

**Current state (re-checked 2026-10-15 ~01:20Z against main 1491bf5a and the live box).** Nightly Borg archives are
written on the box (`~/.local/state/ctdc-backup/borg`, on the same NVMe btrfs volume as the data) and synced to
Proton Drive (`proton:ctdi-backup`; last good syncs 2026-10-13 05:30Z and 2026-10-14 06:41Z, the latter after the
stall described under "Sync caps"). `backup-freshness` reported OK on its 2026-10-14 13:15Z and 19:15Z runs. This is
an off-box **copy**, not a tested disaster-recovery path: the only restore test so far is a check of the dumps
(`pg_restore --list`, hashes), not a restore into a database or onto new hardware, and ~~the only restore-test run is a
manual one on 2026-10-11 23:23Z~~ (superseded 2026-10-25: the ledger has 3 `restore-test` entries -- the manual
2026-10-11 23:23Z run plus scheduled runs 2026-10-18 and 2026-10-25; the timer last fired Sun 2026-10-25 05:30 UTC,
next Sun 2026-11-01 05:30 UTC; `grep -c restore-test ledger.jsonl` and `systemctl --user list-timers`, 2026-10-26 21:58Z) (see the schedule table). The Pi 5 rebuild sequence is in `docs/PI5-BOOT-CONFIG.md`.

## What is backed up

| Item | How | Notes |
|---|---|---|
| Dispatch Postgres | `pg_dump -Fc` inside the container (its own env carries the credentials) | LADD table **data** excluded by default (see below) |
| Demo Postgres (`corporatetraveldc-pgsql-demo`, added 2026-10-16) | **not dumped** (`BACKUP_EXCLUDED_INSTANCES` in `ctdi-backup.sh`) | The demo/production split's second instance holds only scrubbed derivatives of the production dump above (plus `demo_profiles`, copied once, and demo chat history). `scripts/scrub-demo-source.py --backfill` rebuilds it from production in one run; a dump would only ship a second, weaker copy of production data. Its data volume `corporatetraveldc-pgsql-demo-data` is not in the archive either. |
| Office Postgres (`corporatetraveldc-pgsql-office`, added 2026-10-20; template, disabled until after the feature freeze) | **not dumped yet** (not in `ctdi-backup.sh`; deliberately unchanged in the skeleton batch) | While the office units stay disabled the instance holds empty databases only. **On activation it must be added to the Borg dump list** (a `pg_dump_in` per database: `firefly`, `paperless`, `vikunja`) **with a restore test**, because it then holds financial records and documents of record (the CFO profile sets `security.backup.restore_test_required`), and the Paperless media volume must be added beside it. It is not rebuildable, unlike the demo instance. `docs/deployment-profiles/office-skeletons/README.md` |
| Nextcloud database | `pg_dump -Fc` inside `nextcloud-db` | |
| Nextcloud files | the `nextcloud-html` volume, read through `podman unshare` | |
| Platform state | `/var/lib/corporatetraveldc` | `models/` excluded (pinned by digest, re-pullable) |
| Configuration | `/etc/corporatetraveldc` | already secret-bearing; the archive is encrypted |
| Traffic history | `/var/lib/vnstat` | vnStat database (unlimited daily retention since 2026-10-11) |
| Receiver graph history (added 2026-10-24) | the `corporatetraveldc-ultrafeeder-graphs` volume, read through `podman unshare` | graphs1090's collectd RRDs (message rate, range, aircraft counts); lived inside the ultrafeeder container until 2026-10-24 and was wiped by every rebuild |
| Receiver traces, heatmap, readsb state (added 2026-10-24) | the `corporatetraveldc-ultrafeeder-history` volume (`/var/globe_history`), read through `podman unshare` | `tar1090-update/` (tar1090's own git checkout, re-cloned by the image) excluded |
| Proton Bridge identity (added 2026-10-24) | the `protonbridge-data` volume, read through `podman unshare` | vault, keychain, gnupg, password store. Mail cache (`gluon`, ~1.3 GB, re-synced on login), logs and updates excluded |
| ntfy (added 2026-10-24) | `/var/lib/ntfy` | `auth.db` (users, ACLs, access tokens), `cache.db` (message cache) |
| Open WebUI (added 2026-10-24) | `/var/lib/openwebui` | `webui.db` (accounts, chats, connection settings); `cache/` excluded |
| Private ledger | a copy of `ledger.jsonl` inside every archive | |
| Site exports (added 2026-12-01, operator) | rebuilt every night into the stage, `sites/` | `repos/`: a `git bundle --all` of the platform (`ctdi-dispatch-internal`), the main website (`csexecutiveservices-website`) and the blog (`executivestandard-website`), each restorable with `git clone`. `served/`: the files nginx serves for the website and the members blog, zstd tarballs (the deployed copy can differ from the repo). `substack/`: the public Substack side of the blog as Substack serves it (feed, sitemap, and every published post's public JSON, one request a second). Each item is logged; one that is missing or unreachable is skipped, never fatal |

Repositories also live on GitHub, signed. Since 2026-12-01 a bundle of each rides in every archive too, so a restore
does not depend on GitHub, and the deployed sites and the Substack copy are recoverable even where they differ from git.

## Encryption: two layers

1. **Ours:** Borg `repokey` mode: AES-256-CTR for confidentiality, HMAC-SHA256 for authentication, and PBKDF2-SHA256 for the key passphrase. These are all NIST-approved algorithms. This host does not run a FIPS-validated (CMVP) crypto module. A deployment that must claim FIPS 140 validation has to run on a validated OS crypto stack; the algorithm choice already fits that. Restic was rejected because its primitives (Poly1305-AES, scrypt) are not on the NIST-approved list.
2. **The target's:** Proton Drive encrypts end to end on top of that. Other targets (SMB, Google Workspace, Microsoft 365, S3, SFTP) add their own at-rest encryption. The target only ever holds Borg-encrypted chunks.

Borg reads the passphrase at run time from `BACKUP_PASSPHRASE_FILE` (operator-only, mode 0600/0400) through `BORG_PASSCOMMAND`. No passphrase agent or cache is used, per the operator rule. Keep an offline copy of the passphrase and of `borg key export`. Without both, the backups can't be read.

## LADD (CUI): stays on the box, stamped `#` in the private ledger

The FAA LADD tables (`faa_ladd_aircraft`, `faa_ladd_removals`) are CUI. By default their **data never leaves the box**:

- The off-box dump carries the LADD schema but not its rows (`--exclude-table-data`).
- Each run writes a **local-only** LADD dump to `~/.local/state/ctdc-backup/cui-local/` (0600). The newest `BACKUP_CUI_LOCAL_KEEP` (default 7) dumps are kept and ~~older ones are shredded~~ (corrected 2026-10-15: older ones are deleted with `shred -fu` (~~`ctdi-backup.sh:107`~~ `ctdi-backup.sh:119`, 2026-10-25), but on btrfs, which is copy-on-write, the overwrite does not reach the original blocks, so this is a plain delete in effect. The real controls are the 0600 mode, the dumps never leaving the box, and physical custody of the box. The stage directory and the restore test already use plain `rm` for this reason (~~`ctdi-backup.sh:81-83`~~ `ctdi-backup.sh:95`, `backup-restore-test.sh:24`; 2026-10-25).)
- Each run appends a **`#` stamp** (`kind: cui-stamp`, `"stamp": "#"`) to the private ledger. It records:
  - the **SHA-256** of that local dump;
  - its size and local path;
  - the row count per table (counts only, never identifiers);
  - `off_box: false`.
  - the head (`seq`, `entry_hash`) of the in-database **reference-import ledger** (`reference_import_ledger`, migration 0074). Every LADD filter/remove import and every weekly FAA registry download appends to that chain: source basename, size, SHA-256 and the resulting row counts. So each backup also pins exactly which LADD and registry source files were loaded.

**SNI watch (2027-01-01, operator: "just like the LADD records").** The SNI watch database (`config/sni-watch`) gets the same treatment. The watch writes a plain hourly snapshot (`/var/lib/ctdc-sniwatch/snapshot/sni.sqlite`, `BACKUP_SNI_SNAPSHOT`). Each run copies it to `cui-local/sni-<ts>.sqlite` (0600, the newest `BACKUP_CUI_LOCAL_KEEP` kept). Its SHA-256 goes into the same `#` stamp as the LADD dump (`local_dump` holds both), with its row counts in `sni_rows`, so the restore test checks it too. It goes into the off-box set only with `BACKUP_INCLUDE_CUI=1`. A missing snapshot is logged and never stops the backup.

The stamp is hash-chained with every other ledger entry, and a copy of the ledger rides in each encrypted archive. So the off-box copy proves which LADD state existed at each backup without carrying it, and an on-box dump can be checked against its stamp at any time with `backup_ledger.py file <dump>`. `BACKUP_INCLUDE_CUI=1` puts the data in the off-box set as well, but only where the target is authorised for CUI. The stamp is still written, with `off_box: true`.

## The private ledger

`scripts/backup/backup_ledger.py` keeps `~/.local/state/ctdc-backup/ledger.jsonl` (0600). Each line holds one event: `backup`, `cui-stamp`, `sync`, `restore-test` or `note`. Each entry's hash is `sha256(prev_hash | canonical entry)`, so any edited, reordered or removed line breaks `verify`. Backup entries record the Borg archive id and sizes plus the SHA-256 of every database dump. The ledger is hashed first and then encrypted along with the rest of the archive.

## Targets (parameterized)

`BACKUP_TARGET` in `dispatch.env` takes either an rclone remote path or a mounted directory:

| Target | `BACKUP_TARGET` | Remote set up once, interactively, with `rclone config` |
|---|---|---|
| Proton Drive | `proton:ctdi-backup` | `protondrive` backend (account login + 2FA) |
| SMB share / an organization's Z: drive | `smb-org:share/ctdi` or a mount path | `smb` backend, or a CIFS mount |
| Google Workspace (shared drive) | `gdrive:ctdi-backup` | `drive` backend, `team_drive` set |
| Microsoft 365 (OneDrive / SharePoint) | `m365:ctdi-backup` | `onedrive` backend, drive type `business` or `documentLibrary` |
| S3-compatible | `s3:bucket/ctdi` | `s3` backend |
| SFTP | `sftp-host:/srv/backup/ctdi` | `sftp` backend |
| Local only | empty | |

rclone keeps its own config (`BACKUP_RCLONE_CONFIG`, operator-only). Its credentials never go in a tracked file.

## Retention

~~`BACKUP_KEEP_DAILY` / `WEEKLY` / `MONTHLY` default to 30 / 12 / 12. Each run prunes and compacts the local repository first and then syncs, so the target mirrors the pruned state.~~ (superseded 2026-11-26, operator)

- **On the stick: a 7-30 night local Borg copy.** `BACKUP_KEEP_DAILY` defaults to 30 and must be 7..30 (the run
  refuses otherwise); `BACKUP_KEEP_WEEKLY` / `MONTHLY` default to 0. The stick is the deduplicating, network-down
  and portable copy, and the off-grid staging store: with the network down it keeps archiving and deletes nothing.
- **In Proton: the long history.** The Proton copy is append-only (segments and `index.N` files are never deleted
  there), so states older than the stick's 30 nights stay recoverable from it.
- **Order each night:** dump, `borg create`, `borg prune` (marks only), sync to Proton, the sha1 hash run, then
  `borg compact` (the local release, audited in the ledger). See "Off-box sync with Proton's official Drive CLI".
- **Catch-up:** `corporatetraveldc-backup-catchup.timer` runs `ctdi-backup.sh --sync-only` hourly. When any file on
  the stick is newer than the last verified hash run (a failed nightly push, or days of network down), it syncs,
  verifies and releases; otherwise it is a quiet no-op. It waits for the backup lock and the heavy-work turn, and
  never runs on the metered hotspot. Its failures are recorded, not alerted hourly; the freshness check alerts on a
  stale sync.
- **Off-grid headroom:** each nightly run records an `offline-headroom` ledger entry: free space on the backup disk,
  minus the dump stage and the reserve, divided by the average deduplicated size of the last 7 archives = the
  nights the stick can keep archiving offline. `backup_freshness.py` reports it when under
  `BACKUP_OFFLINE_MIN_DAYS` (7); `BACKUP_OFFLINE_TARGET_DAYS` (30) is the goal. A larger disk (or the NVMe) is the
  fix when it stays under the minimum.

## Sizing (measured 2026-10-09)

> **Re-measured 2026-10-15:** each nightly archive now covers about 20.5 GB before deduplication and compression
> (ledger `original_size` of the 2026-10-14 archive; 19.6 GB on 10-12 and 10-13). The Borg repository ~~is 27 GB~~ (superseded 2026-10-25: 53 GB) on disk
> (`du -sh`), and the 2026-10-12 Proton seed was 19 GB. The root volume ~~is 83% used
> (188 G of 238 G, 39 G free; `df -h /`)~~ (superseded 2026-10-25: 80% used, 178 G of 238 G, 48 G free; `df -h /`), so the local repository is now a material share of the free space. The
> figures below are the 2026-10-09 estimate, kept for the record.

The first full archive is about 10–14 GB before deduplication and compression:

- dispatch DB: 13 GB live, about 3–5 GB as a compressed dump;
- Nextcloud: 5.3 GB of files and 135 MB of database;
- platform state: 5.2 GB once models are excluded.

~~Daily increments are expected to be small, mostly the dispatch dump.~~ (corrected 2026-10-15: they are not small. Borg's `deduplicated_size` was 4.5 GB, 5.0 GB and 4.2 GB for the 10-12, 10-13 and 10-14 archives (superseded 2026-10-25: 2.9, 2.5, 3.1, 2.2 and 2.1 GB for the 10-21 to 10-25 archives, `original_size` 18.0-20.0 GB; ledger `backup` entries). The compressed dispatch dump changes almost entirely every night, so it barely deduplicates, and each nightly sync uploads several GB, roughly 30 min or more at the 2.5 MB/s soft cap.) This still fits in the 2 TB Proton allotment.

## Stage space guard (2026-11-18)

On 2026-11-18 13:17-13:54Z the nightly run died with its stage filesystem full: the uncompressed dispatch
dump (`-Z 0`, kept uncompressed so Borg can deduplicate it) had reached 52 GB, where October's runs
staged about 7 GB. The dispatch database was 38 GB that day, and 27 GB of it was `demo_snapshots`, whose
TOAST pg_dump writes out decompressed. Nothing stopped the dump before the disk ran out.

Now:

- **Preflight.** Before any dump, the run reads both databases' sizes and needs an estimated stage of
  `(dispatch - compressed tables) x BACKUP_STAGE_FACTOR + compressed tables x 0.5 + Nextcloud x factor`
  plus `BACKUP_MIN_FREE_GB` free on the stage filesystem. Otherwise it stops before writing anything,
  says by how much it is short, and the unit fails (its OnFailure alert fires).
- **Hard limit.** Every dump streams through `scripts/backup/stage_guard.py limit`, which stops the dump
  and deletes the partial file once it would leave less than `BACKUP_MIN_FREE_GB` free. An estimate that
  is wrong can fail a backup; it can no longer fill a disk.

| setting (dispatch.env) | default | meaning |
|---|---|---|
| `BACKUP_MIN_FREE_GB` | ~~10~~ 0 (held off 2026-11-26) | preflight reserve on top of the estimate; held off while the stage monitor measures real use. The hard limit always keeps 2 GiB free (not a setting) |
| `BACKUP_EXCLUDE_TABLE_DATA` | `demo_snapshots` | tables whose DATA is left out of the dump entirely (schema kept; rows stay in the live database); a table here is also dropped from `BACKUP_COMPRESS_TABLES` |
| `BACKUP_STAGE_FACTOR` | 2.0 | uncompressed stage size per byte of live database (TOAST expands) |
| `BACKUP_COMPRESS_TABLES` | empty | tables whose data leaves the uncompressed dump for a second, compressed (`-Z 6`) dump archived alongside it |

**Decided 2026-11-26 (operator): option 1**, `BACKUP_COMPRESS_TABLES=demo_snapshots` in `dispatch.env`, after the
guard stopped the 11-25 and 11-26 runs (11-26: 47.7 GiB free, ~43.3 GiB + 10 GiB reserve needed). Borg on the
stick keeps full history; Proton mirrors it append-only.

**Superseded 2026-11-26 evening (operator):** compressing it was not enough (11-26 preflight: ~44.0 GiB + 10 GiB
needed, 47.7 GiB free). `demo_snapshots` was ~34 GB of recordings back to 2026-06-27, growing ~1.1 GB/day. Its data
is now **left out of the backup** (`BACKUP_EXCLUDE_TABLE_DATA`); the rows stay in the live database. The 10 GB
preflight reserve is held off (0) behind a fixed 2 GiB hard floor, and each run writes a `stage-usage` ledger entry
(estimate, what the dumps really used, the lowest free space seen during the run) to size the reserve from data.
Keeping 30 / 21 / 14 days of `demo_snapshots` in the database would free 7.4 / 12 / 18 GB there (census hand-off 11-26).

The options were:

1. `BACKUP_COMPRESS_TABLES=demo_snapshots`: all data is still backed up; `demo_snapshots` loses Borg
   deduplication, so each night's compressed copy is new data for the repository and for the off-box
   sync (size to be measured on the first run).
2. A retention rule for `demo_snapshots` (the demo recorder table grows every 5 minutes), so the table
   itself stays small. This changes what is kept, so it is a data-policy decision.
3. More stage space (a larger backup disk).

## Schedule, restore test and freshness (2026-10-11)

| Unit | When | What |
|---|---|---|
| `corporatetraveldc-backup.timer` | daily ~~03:40 UTC (±10 min)~~ 03:40-03:50 UTC (corrected 2026-10-15: `RandomizedDelaySec=10m` only delays, it never starts early) | `ctdi-backup.sh`: dumps, LADD `#` stamp, Borg archive, prune and compact, sync to `BACKUP_TARGET` |
| `corporatetraveldc-backup-restore-test.timer` | Sundays 05:30 UTC (as of 2026-10-15 the timer has not fired yet: it was enabled 2026-10-11 23:23Z, after that Sunday's 05:30Z slot, so no scheduled slot has come up. The only `restore-test` ledger entry is the manual run of 2026-10-11 23:23Z. The first scheduled run is Sun 2026-10-18 05:30Z, ahead of the 8-day freshness limit at 2026-10-19 23:23Z. Superseded 2026-10-25: the timer has fired on schedule 2026-10-18 and 2026-10-25, 3 ledger entries in all, 2026-10-26 21:58Z.) | `backup-restore-test.sh`: extracts the newest archive's dumps, matches their SHA-256 against the ledger, runs `pg_restore --list` on each (read-only, inside the Postgres container), checks the local LADD dump against its `#` stamp, writes a `restore-test` ledger entry. Nothing is restored into a live database. |
| `corporatetraveldc-backup-freshness.timer` | every 6 h (01:15, 07:15, 13:15, 19:15 UTC) | `backup_freshness.py` fails and pages when the last backup is older than 36 h, the last successful off-box sync is older than 36 h (when a target is set), no target is set while `BACKUP_REQUIRE_OFFBOX=1` (the default since the 2026-10-13 security batch (127a2f76): on-box only is a standing failure, not a quiet state), any agent snapshot is older than 36 h, the restore test is older than 8 days or failed, or the ledger chain breaks. |

All three page through `corporatetraveldc-unit-failure-notify@` on failure.

## Agents: daily root snapshot + time cards (2026-10-11)

Default behaviour for **every** `ctdc-agent-*` account (`CTDC_SNAPSHOT_EXCLUDE` removes names):

| Unit | When | What |
|---|---|---|
| `corporatetraveldc-agent-home-snapshot.timer` (system, root) | daily 03:20 UTC | `agent-home-snapshot.sh` (installed root copy): tars each agent home into `/var/lib/corporatetraveldc/agent-snapshots/<account>/` (operator-owned, 0600, SHA-256 beside it, last 7 kept). ~~**Credentials are excluded** (SSH private keys, auth and token files, keyrings): a restored agent re-enrolls.~~ **Superseded 2026-10-12:** the name excludes missed a Claude Code session key and a browser profile (see below). Now: wider excludes plus a tripwire that deletes any archive still holding a credential-shaped name and fails the unit. A restored agent re-enrolls. |
| `corporatetraveldc-agent-timecard.timer` (user) | daily 03:50 UTC | `agent_timecard.py`: the agent analogue of a daily run sheet or call-center performance sheet. For the previous UTC day it records shift (first and last activity), work (tool calls, board posts, contributions, signed requests), exceptions (refused or failed calls) and custody (that day's snapshot hash, the covering backup archive). JSON goes to `/var/lib/corporatetraveldc/agent-timecards/`, the readable card to vault `04-Syntheses/agent-timecards/`, and the card's SHA-256 to the private ledger. |

The freshness check also pages when any agent snapshot is more than 36 h old. It checks every `ctdc-agent-*` account (minus `CTDC_SNAPSHOT_EXCLUDE`, or exactly `CTDC_SNAPSHOT_AGENTS` when set): six accounts on 2026-10-15, all with a 2026-10-14 03:20Z snapshot. Before that batch (2026-10-13, 127a2f76) it checked only the Codex account.

**2026-10-12 incident (docs-parity audit, verified on the box).** The 2026-10-11 and 10-12 snapshots captured a
Claude Code session key (`.claude/sessions/*.key`) in the Claude agent's home and a Brave browser profile
(`Local State` holds the cookie encryption key) in the Codex agent's home. Both rode, Borg-encrypted, in the
three archives made before the fix; none had left the box (no off-box target was configured yet). Fix:
`.claude/sessions`, `*.key`, `*.pem`, `*.p12`/`*.pfx`, browser profile directories (Brave, Chrome, Chromium,
Firefox), `Cookies`, `Login Data`, `Web Data` and `Local State` are excluded, and `agent-home-snapshot.sh` lists
every archive it writes and refuses (deletes it, exits 1) on any credential-shaped name, so a new kind of
credential file fails loudly instead of being backed up. The existing snapshots were deleted and regenerated,
the three archives were rewritten without them (`borg recreate`, then `borg compact`), and the ledger records it.
`CTDC_SNAPSHOT_EXCLUDE` is now settable through `/etc/corporatetraveldc/agent-snapshot.env` (the unit's
`EnvironmentFile`). Tests: `tests/scripts/test_agent_home_snapshot.py`.

No rotation was needed (operator, 2026-10-12): the Claude session key belonged to a remote-control session the
operator had already restarted when agents moved to the gateway, and the Codex account has never used Brave, so
its profile held no sign-in.



## Off-box sync with Proton's official Drive CLI (2026-11-25, operator)

The nightly sync now uses Proton's official Drive CLI (0.9.0, linux-arm64, SHA-512 pinned in
`BACKUP_PROTON_CLI_SHA512`) through `scripts/backup/proton_sync.py`, not rclone. rclone's protondrive backend is
reverse-engineered: from 11-22 it crawled at 55-66 KiB/s and failed on Proton's drafts (`404 Code=2501`) every
night, while the CLI moved the same data at 1.4-2.7 MiB/s in the 11-25 test and recovered cleanly from an
interrupted upload.

- **One pass, safe to rerun:** the remote copy is listed, and every local Borg file missing there or differing in
  size is uploaded, one at a time: `data/` segments first, then `index.*`, `hints.*`, `integrity.*`, `config`,
  `nonce` and `README`, so a pass that stops early leaves the previous consistent state plus extra segments.
  Lock files are never copied.
- **Proton is append-only (2026-11-26, operator).** Nothing is ever trashed or deleted there, and the rclone
  fallback uses `rclone copy`, never `sync`. Segments Borg compacts away locally, and the old `index.N` files,
  stay in Proton, so any earlier repository state can be rebuilt from it. Proton grows by each night's new data
  plus what compaction rewrites.
- **The hash run, then the local release.** `borg prune` (phase 3) only marks archives. After the sync,
  `proton_sync.py --verify` compares the sha1 of every file on the stick (cached by size and mtime, since
  segments never change) with the sha1 Proton recorded; anything missing, different or without a sha1 (rclone-era
  uploads) is uploaded once more and checked again. Only when every file verifies does `borg compact` run, the
  step that deletes files on the stick, and the ledger gets a `local-release` entry: each removed file with its
  sha1 and size, where it is verified (`verified_in`), and the note "local space preservation". When the sync or
  the hash run fails, the network is down, the sync is held or the rclone path ran, compaction is skipped and a
  `local-release` entry with `released: false` says why: the stick keeps everything and stays the network-down,
  portable backup. A larger external disk can later be a second `verified_in` location.
- **Caps:** the CLI has no rate limit, so the average is held at `BACKUP_BWLIMIT_SOFT_MB` by waiting between
  files (bursts within one file run at link speed). On the metered hotspot the sync uses rclone and its live
  2 Mbps cap, as before; an uplink that turns metered mid-sync stops the CLI (exit 5) and rclone finishes.
- **Session:** signed in once in a browser (an incognito tab: a Proton app session gives `ClientID and app
  mismatch`). The session exists only as a `systemd-creds --user` blob (`BACKUP_PROTON_SESSION`, default
  `~/.local/state/ctdc-backup/proton-session.cred`), opened into a fresh 0700 folder under `/run/user` for each
  run and re-encrypted afterwards, because the CLI refreshes it as it works (`scripts/backup/proton_session.sh`).
- **Exit codes:** 0 complete and verified; 6 uploads complete but the hash run failed; 4 stall (no file finished for 20 min) or time budget (`BACKUP_PROTON_MAX_HOURS`,
  6); 5 uplink turned metered; 3 refused (binary mismatch, no session, listing failed, remote folder missing).
  The ledger's `sync` entry carries `tool` and the tool's summary.
- **Settings:** `BACKUP_SYNC_TOOL` (`proton-cli` default, `rclone`), `BACKUP_PROTON_CLI`,
  `BACKUP_PROTON_CLI_SHA512`, `BACKUP_PROTON_REMOTE` (`/my-files/ctdi-backup`, the folder rclone's
  `proton:ctdi-backup` wrote), `BACKUP_PROTON_SESSION`, `BACKUP_PROTON_MAX_HOURS`.

## Off-box target: Proton Drive (live 2026-10-12)

- `BACKUP_TARGET=proton:ctdi-backup`. Proton only ever receives Borg-encrypted chunks; LADD table data stays on
  the box (`BACKUP_INCLUDE_CUI=0`).
- **Login:** one 6-digit code at setup; rclone saved a Proton **session** in `~/.config/rclone/rclone.conf` (0600)
  and runs on the session alone: the account **password is not stored** and **no OTP seed is stored**. When Proton
  ends the session (password change, "sign out everywhere"), the nightly sync fails and the freshness check pages;
  one fresh code restores it.
- **rclone is pinned:** `/usr/local/bin/rclone` v1.75.2 (root-owned; the official arm64 build, its `SHA256SUMS`
  verified against the rclone release key `FBF7 37EC E9F8 AB18 604B D2AC 9393 5E02 FF3B 54FA` and the zip hash
  pinned). Fedora's package (~~1.74.3~~ (corrected 2026-10-25: `rclone-1.75.2-1.fc44`, now the same version as the pin; `rpm -q rclone`)) is left installed; `/usr/local/bin` comes first in every PATH here. Why:
  rclone < 1.75.0 cannot read some Proton accounts' keys (`gopenpgp: user ID signature with wrong type`,
  rclone issue #9434). Retire the pinned copy when Fedora ships 1.75 or later.
- **Interrupted uploads leave Proton "drafts"** that block the next sync of that file ("a draft exist", 5 files
  on the 2026-10-12 seed after the ramp's phase changes). Every sync passes `--protondrive-replace-existing-draft`
  (a global flag, harmless for other targets). The seed finished with it at 2.5 MB/s.
- **Known rclone bug:** listing the Drive **root** fails (`iso8601: Cannot parse ""`, an item with an empty
  timestamp). Nothing in the backup lists the root; checks use `proton:ctdi-backup`.
- **Hidden upload placeholders** (2026-10-13): after an interrupted upload Proton can keep an invisible
  placeholder that blocks a file's name even with the draft flag. Workaround used once: move the folder aside
  server-side (`moveto data/0 data/0.stale-<date>`), recreate it, move the good files back server-side. The
  aside folder `data/0.stale-20261013` was gone by 2026-10-13 ~17:30Z; remote and local `data/0` matched (53/53).
- **Seed:** the first 19 GB went up on 2026-10-12 through the measured ramp (`scripts/backup/uplink_ramp.py`,
  ledger `~/.local/state/ctdc-backup/uplink-ramp.jsonl`): 1 MB/s ok (feeds worst 34 s), 2 MB/s ok (2.31 delivered,
  35 s), 4 MB/s link-bound (2.22 delivered, 31 s); the finish ran at about 3.2 MB/s with the feeds under 30 s.

## Sync caps, turn-taking, dry run (2026-10-12)

| Setting (`dispatch.env`) | Default | Meaning |
|---|---|---|
| `BACKUP_BWLIMIT_SOFT_MB` | 2.5 | rclone's own `--bwlimit` (it overshoots by about 10%) |
| `BACKUP_BWLIMIT_HARD_MB` | 3 | `rate_guard.py`: total upload on the interface, 30 s average. Over it, rclone's limit is lowered live (80%, then 50% of soft) over a private rc socket; still over after that, the sync is stopped and fails loudly. Restored to soft when calm. |
| `BACKUP_IFACE` | wld0 | ~~interface the hard cap watches~~ (2026-10-23: the PRIMARY uplink's interface; the guard follows the default route) |
| `BACKUP_METERED_BWLIMIT_SOFT_MB` | 0.22 | soft cap on the metered failover hotspot (2026-10-23) |
| `BACKUP_METERED_BWLIMIT_HARD_MB` | 0.25 | hard cap on the hotspot: 2 Mbps (operator 2026-10-23) |
| `NET_METERED_IFACES` | enu1 | interfaces treated as metered (`scripts/lib/uplink.sh`) |

- **Metered failover uplink (2026-10-23, operator).** The hotspot (Google Fi over USB tether (unverified 2026-10-25: the carrier is not observable from code or live state; the NetworkManager profile on `enu1` is still named `Verizon Hotspot`, and `enu1` is up and probe-reachable per the net-failover watchdog), `enu1`; 100 GB high-speed, then 256 kbps, overrides $10/GB) carries SWIM and live operational data, plus the Proton upload at **2 Mbps**, so a grid-down failover never leaves the box more than ~24 h without a live off-site backup while SWIM still has room. Each sync attempt starts rclone at the caps of the uplink in use; `rate_guard.py` re-reads the default route every sample and switches caps, the counted interface and the reduction ladder live on a failover or fail-back mid-sync (an `uplink` action in the ledger). A 4-5 GB delta takes ~4.5-5.5 h on the hotspot. Every other heavy job defers there: `heavy_lock_acquire` lets only `nightly backup` and `restore test` (local Borg) take the turn while the default route is metered; rollout, stack refresh and image pulls wait for the primary within their max wait, then stop with `deferred: metered uplink`.

- Each sync's ledger entry carries the guard's summary (highest 30 s average, actions).
- **Stall stop and one retry (2026-10-14).** If rclone's own transferred-bytes counter has not grown for 20 minutes (`rate_guard.py --stall-min`), the guard asks rclone to quit and reports `stall: true` (exit 4); the backup retries the sync once from scratch, which also covers Proton's transient "Upload file empty" (2003). On 2026-10-14 a hung sync (four uploads at 6%, no bytes moving) held the heavy-job turn from 04:40Z until it was stopped by hand at ~06:40Z.
- **One heavy job at a time** (`scripts/lib/heavy_lock.sh`): the nightly backup, the weekly restore test, the
  full-load rollout and the stack refresh take one shared turn; the second waits (up to 2 h) and logs whom it waits
  on. Root cause: the 2026-10-12 03:40Z backup started six minutes into a relay's full load (load 20.5 on 4 cores).
- **The rollout's hold-before-restart gate** (`scripts/lib/load_gate.sh`, 2026-10-13): it holds while
  `load1 >= max(LOAD_GATE=15, LOAD_GATE_REL=1.25 x the load when the rollout started)`, for at most
  `LOAD_HOLD_MAX=900` s, then proceeds only below `LOAD_CEIL=30` (a real overload keeps holding; a stack-refresh
  deadline still wins). It was a fixed `load1 >= 15` with no limit: on 2026-10-13 the box's resting load (17-20)
  held an unchanged acarshub image 45 min. Tests: `tests/scripts/test_load_gate.py`.
- The nightly sync also waits for a running seed upload (`corporatetraveldc-proton-seed`), up to 90 min.
- **Flags and exit behaviour** (`ctdi-backup.sh [--no-sync] [--dry-run]`): `--no-sync` writes the archive and ledger entries but skips the off-box sync. Borg exit code 1 (a warning, such as an unreadable file) no longer aborts the run: the archive is kept, the warning is logged, and the ledger's `backup` entry carries `borg_warnings: true`. Exit 2 or higher fails the unit. Excluded from every archive: `/var/lib/corporatetraveldc/models` (pinned by digest, re-pullable), `__pycache__`, `*.tmp`, and the root-only `/etc/corporatetraveldc/cf-honeypot.token` (the operator account cannot read it; it is re-issuable). The heavy-job wait is up to 2 h, after which the backup is skipped and the unit fails.
- `--dry-run` now exits before any dump, ledger write or LADD rotation (it used to run both dumps and append a
  cui-stamp; the 2026-10-12 22:22Z cui-stamp in the ledger is that dry run, not a backup).
- The dumps read `</dev/null`: `podman exec -i` used to read the caller's stdin and swallowed the rest of a relay.

## Persistence audit (2026-10-24, operator-approved): what each container writes, and where it lands

Trigger: graphs1090's collectd RRD history lived inside the ultrafeeder container and was wiped by every image
rebuild. The operator asked for the same logic and mounting for every container, and for the backup to cover it.
Method: `podman diff` (files changed against the image) on every long-running container, read against each
quadlet's `Volume=` lines; identity material was traced to its source (env file vs in-container file).

| Container | Writes that must survive a rebuild | Where it lives | In Borg (off-site) |
|---|---|---|---|
| ultrafeeder | collectd RRDs (`/var/lib/collectd`) | volume `corporatetraveldc-ultrafeeder-graphs` (operator, 2026-10-24) | yes, from this change |
| ultrafeeder | traces, heatmap, `internal_state` (`/var/globe_history`) | **was the writable layer, lost on every restart**; volume `corporatetraveldc-ultrafeeder-history` from this change | yes, from this change |
| acarshub | `messages.db` (+wal/shm) | host bind `/var/lib/corporatetraveldc/acarshub` | yes (already) |
| piaware / fr24feed / planefinder / airnavradar / opensky | feeder identity (`feeder_id`, `openskyd/conf.d/05-serial.conf`, `rbfeeder.ini`, `fr24feed.ini`) | regenerated at start from `/etc/corporatetraveldc/*-secrets.env` (FEEDER_ID, OPENSKY_SERIAL, SHARECODE, SHARING_KEY, FR24KEY) | the env files are, yes; the in-container copies are ephemeral by design |
| dumpvdl2 / acarsrouter / acars-watcher | nothing (s6 script bind, `/etc/passwd` user creation) | ephemeral | n/a |
| Postgres (dispatch, Nextcloud) | data | volumes `corporatetraveldc-pgsql-data`, `nextcloud-db-data` | yes, as `pg_dump` (never the raw volume) |
| Postgres (demo) | data | volume `corporatetraveldc-pgsql-demo-data` | no, by design (rebuildable; see above) |
| Nextcloud app | files | volume `nextcloud-html`; `/tmp/sess_*` ephemeral | yes (already) |
| Proton Bridge | vault, keychain, gnupg, password store | volume `protonbridge-data` | **was not**; yes from this change (mail cache excluded) |
| ntfy | `auth.db`, `cache.db` | host bind `/var/lib/ntfy` | **was not**; yes from this change |
| Open WebUI | `webui.db`, `vector_db/`, `uploads/` | host bind `/var/lib/openwebui` | **was not**; yes from this change (`cache/` excluded) |
| our images (web, poller, pusher, runner, ingest-*, demo, amtrak-tracker) | state | host bind `/var/lib/corporatetraveldc` (runner-demo: `/var/lib/corporatetraveldc-demo`, demo-only, rebuildable) | yes (demo sibling: no, by design) |
| rss-bridge, csexec-contact, nginx demos | caches, manifests, pid files | ephemeral | n/a |

Still outside the archive, known and deliberate or pending: ~~`~/.config/nextcloud/*.env` (the Nextcloud DB
credentials a restore needs; operator-only, keep with the passphrase and `borg key export`), `/etc/ntfy/server.yml`
(root-owned config, in the repo's deployment notes), `~/.config/rclone/rclone.conf` (the off-box session itself),
`/home/corporatetraveldc/demos` (static demo sites, not a git checkout),~~ (corrected 2026-10-25: `~/.config/nextcloud`,
`/etc/ntfy`, `~/.config/rclone` and `~/demos` are all in `OP_PATHS` (`ctdi-backup.sh:151-158`, §9 below) and ride in
every archive when readable, so the Nextcloud env files, the ntfy config and the rclone session ARE in the Borg
repository; the operator-only copies are still the restore path for the passphrase and `borg key export`) the office
Postgres instance (pending, above).

**Seeding `corporatetraveldc-ultrafeeder-history`.** The quadlet line only takes effect on the next ultrafeeder
restart, which creates a new container and discards the writable layer. Copy the live data into the volume first:

```
podman volume create corporatetraveldc-ultrafeeder-history
podman cp corporatetraveldc-ultrafeeder:/var/globe_history/. /home/corporatetraveldc/.local/share/containers/storage/volumes/corporatetraveldc-ultrafeeder-history/_data/
podman unshare ls -la /home/corporatetraveldc/.local/share/containers/storage/volumes/corporatetraveldc-ultrafeeder-history/_data/
```

`protonbridge-data`, `/var/lib/ntfy` and `/var/lib/openwebui` already persist; they only needed adding to the
archive, no seeding. A volume missing at run time is logged and skipped by `ctdi-backup.sh`, never fatal.

**Offline / parallel off-site copy: none exists (checked 2026-10-24).** One NVMe (data and the Borg repository on
the same btrfs volume), no removable media, one rclone remote (`proton:`), one target. A second, independent copy
path (an offline USB Borg repository rotated by hand, or a second remote of a different provider) is not built and
is not claimed anywhere; the freshness check verifies only the single Proton sync.

## Lockdown readiness (2026-10-24; the "lockdown -- contain" tier itself is post-freeze, not built)

Design constraint recorded for that tier: it will Borg-snapshot every state volume, make the set read-only and
immutable as root (`chattr +i` or root-locked ownership), `podman rm -f` every container to drop the writable
layers, then recreate from signed quadlets and reattach the untouched volumes. Consequences applied in this batch:
MUST-PERSIST data goes in **named volumes** (`corporatetraveldc-<service>-<what>`, one per service and purpose),
not new host bind paths; state and ephemeral data stay in separate mounts where the image allows it. "Safe to
freeze read-only" below means: the recreated container still starts and serves with that mount read-only.

| Volume / state dir | Service | Safe to freeze read-only | Why |
|---|---|---|---|
| `corporatetraveldc-ultrafeeder-graphs` | ultrafeeder (graphs1090/collectd) | y | collectd's RRD updates fail and log; readsb, tar1090 and every outbound feed keep running. Graphs stop at the freeze point. |
| `corporatetraveldc-ultrafeeder-history` | ultrafeeder (readsb/tar1090) | partial, verify | readsb's trace/heatmap writes fail non-fatally (decoding and feeding continue). The image also writes its tar1090 git checkout into `tar1090-update/` **inside this volume** at start (mixed state + ephemeral; the image's layout, not ours). Post-freeze: give `tar1090-update` its own ephemeral mount, then this becomes y. |
| `protonbridge-data` | Proton Bridge | n (today) | identity (`.config`, `.gnupg`, `.password-store`) shares the volume with the mail cache (`gluon`), logs and updates that the bridge writes on every start (mixed mount). Post-freeze: split identity into `corporatetraveldc-protonbridge-identity` and leave cache/logs on an ephemeral mount; identity alone is freeze-safe. |
| `nextcloud-html` | Nextcloud | n | Nextcloud needs `data/`, `config/` and appdata writable to serve; its own equivalent is maintenance mode, not a read-only root. Snapshot = Borg of the volume + the dump. |
| `corporatetraveldc-pgsql-data` | dispatch Postgres | n | Postgres writes WAL to start; freeze = stop the instance, keep the `pg_dump`. Never read raw. |
| `nextcloud-db-data` | Nextcloud Postgres | n | same as above |
| `corporatetraveldc-pgsql-demo-data` | demo Postgres | n | same; rebuildable anyway (`scrub-demo-source.py --backfill`) |
| `corporatetraveldc-pgsql-office-data` | office Postgres (disabled) | n | same; empty until the office units are enabled |
| `corporatetraveldc-pgsql-sock`, `corporatetraveldc-pgsql-demo-sock`, `corporatetraveldc-triggers` | sockets, triggers | not state | runtime only; must stay writable or nothing connects |
| `/var/lib/ntfy` (host bind) | ntfy | n | SQLite `cache.db` is written on every message, `auth.db` on token use. Migration candidate: `corporatetraveldc-ntfy-data` named volume (post-freeze; a data move, not a config edit). |
| `/var/lib/openwebui` (host bind) | Open WebUI | n | SQLite `webui.db` written on use. Migration candidate: `corporatetraveldc-openwebui-data` (post-freeze). |
| `/var/lib/corporatetraveldc` (host bind) | every platform container | n | live platform state, written continuously; frozen only with the stack stopped (that is what the tier does between steps 3 and 4) |
| `/var/lib/corporatetraveldc/acarshub` (host bind, inside the above) | acarshub | n | SQLite `messages.db`, written per message |



## Operational config in ~ and /etc (2026-10-24)

Operator: "just the operational directories in ~/ and /etc". `ctdi-backup.sh` OP_PATHS adds, when readable:
`/etc/ntfy`, `/etc/pihole/pihole.toml`, `/etc/pihole/hosts` (v6 home of custom.list, readable via the pihole group -- no root mirror needed), `/etc/nftables.d` (exit-node firewall), `/etc/nginx/conf.d`,
`/etc/fail2ban/jail.d`, `/etc/unbound`, `/etc/systemd/system/corporatetraveldc-*`, `~/.config/nextcloud`,
`~/.config/containers/systemd`, `~/.config/systemd/user`, `~/.config/rclone`, `~/demos`,
`~/.local/state/corporatetraveldc` (relay progress markers). Missing/unreadable paths are logged and skipped.
Not included on purpose: `/etc/NetworkManager/system-connections` (root-only, Wi-Fi/hotspot passwords) and
root-only Pi-hole lists. Credential-bearing paths (`~/.config/nextcloud`, `~/.config/rclone`) sit inside the
encrypted Borg repository, like `/etc/corporatetraveldc`.

## Second copy (decision 2026-10-24)

Proton Drive (rclone) stays the single off-site copy for now. Planned by end of 2026 (unverified 2026-10-25: a plan, not observable from code or live state): the spare Raspberry Pi 5
(8 GB) as a NAS host holding a second, independent copy of the Borg repository (offline/parallel), so recovery
no longer depends on one NVMe plus one provider.

## The weekly sync signature and its push (operator 2026-12-23)

The off-box sync needs a signed `backup-sync` approval within 7 days and a manual ALLOW within 30
(`scripts/backup/sync_gate.py`). Sign both with `bash /srv/ctdc-ea/rss`.

- **The request never expires.** It waits until it is signed, denied or withdrawn, and each run reuses the one
  pending request.
- **The push repeats every 12 hours while the sync is held.** It goes to `ops-health` as the registered kind
  `backup_sync_held`, at priority 4, and at priority 5 when the sync has been held for more than 24 hours.
- **Quiet windows.** A push that falls due between 21:00 and 22:00, or between 05:00 and 06:00, America/New_York
  local time, is held. The first run after the window sends it, so no push is dropped.
- **Heads-up.** About 24 hours before a signature lapses, one push (`backup_sync_lapsing`) goes out at a daytime
  ET hour. Sign then, and the sync is never held.
- **Why.** On 12-21 and 12-22 the 4-hour request lapsed overnight twice. The run asked again once a day at most,
  and the push went out unregistered. The sync stayed held for two days with nothing left to sign.
