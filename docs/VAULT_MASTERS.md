# Vault masters and their promotion (2026-12-23)

Agents write the vault only as create-only contributions. Some vault files are **masters**: one append-only file that
a recurring task feeds, batch by batch, through contributions. A master moves only when the operator promotes the
filed batches into it.

| Master | Fed by | Contribution task |
|---|---|---|
| `04-Syntheses/backing-ledger.md` | Cowork's weekly research run | `backing-ledger` |
| `01-Sources/personal-notes/Series/platform-history/CASEBOOK.md` | the number-and-file-the-same-day rule | `platform-history-casebook` |

The list is `config/vault-masters.json`. A new master is added there in a signed change.

## Why this exists

On 2026-12-23 the backing ledger still ended at its 2026-10-21 entries, with nine filed batches waiting. The casebook
stopped at G29 / D19 / P42, while its contributions ran to G60 / D31 / P78. A promoter spec had waited on a decision
since 2026-12-09. Nothing reported the gap, so it grew for two months.

## Promote (operator)

```
scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/vault-master-promote.py plan
scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/vault-master-promote.py apply
```

- `plan` lists, for each master, every entry it would append, where each one comes from, and any casebook
  contribution that has no number. It writes nothing.
- `apply` appends one dated `PROMOTED` block to each master that is behind. The rules:
  - The existing master text is never edited, reordered or removed. The new file is the old bytes plus the block.
  - The old master is first saved, create-only, to `<folder>/history/<name>-<UTC stamp>.md`.
  - The write carries `If-Match` on the ETag that was read. A concurrent edit fails the write, and nothing is lost.
  - The block passes the scrub gate. The result is read back and compared byte for byte, then indexed.
  - Each entry carries a `promoted-id` marker, so a rerun never appends an entry twice.
- Backing-ledger ids are `BL-<entry date>-<first 8 hex of the entry's sha256>`. Casebook entries keep their own
  numbers. If a number appears in two contributions, the later contribution wins, and `plan` says so.
- A casebook contribution without a number, such as a guardrail-proof draft, is never appended. The operator numbers
  it first.

## Sentinel

`corporatetraveldc-vault-master-sentinel.timer` runs every 3 hours. It reports:

- every master with entries filed more than 7 days ago and not yet promoted;
- every box timer (user timers and the root timers in the shared status) that no file in the primary on-box
  operator's scheduled-task registry folder names.

While anything lags, it pushes once a day (kind `platform_ops/vault_master_lag`, priority 3), never inside the quiet
windows 21:00-22:00 and 05:00-06:00 America/New_York. The first run after a window sends it. The push names the
one-command catch-up, `bash /srv/ctdc-ea/rmasters`.

## Approval (ledger-promote) and publish auto-promotion (2026-12-23)

From this change, `apply` appends only **approved** entries. `apply --all` is the operator-run catch-up that appends
every waiting entry (the first `rmasters` run used it, before this change landed).

An entry is approved in one of two ways:

1. **A signed `ledger-promote` request for its batch.**
   - The sentinel raises one request per master and batch. The pattern is
     `ledger-promote-<master>-<first 8 hex of the sha256 of the batch's sorted ids>`. The request lists every entry
     id and its heading, so what you sign is exactly what is appended.
   - While a request is pending, it is reused. Entries filed meanwhile wait for the next batch.
   - The request never expires (`governance.NO_EXPIRY_KINDS`). It waits until it is signed, denied or withdrawn.
   - While it is pending, the sentinel pushes once a day (kind `platform_ops/ledger_promote_request`, push and
     email through `common.reconcile_alert`). A push due in 21:00-22:00 or 05:00-06:00 America/New_York is held and
     sent after the window. When the batch is resolved, a resolved notice follows.
   - Sign it: `scripts/approve.sh list`, then `scripts/approve.sh allow <id>` with your approver key.
   - On allow, the next sentinel run (within 3 hours) appends exactly that batch. Each entry's marker says
     `approval <request id>`.
   - On deny, the entries stay filed as contributions, out of the master, and are not asked again.
   - To leave one entry out before you sign: `vault-master-promote.py drop --id <id>`. It withdraws the open request;
     the next sentinel run files a new one without that entry. Nothing is deleted.
2. **A signed publish that cites the entry.**
   - A post in the Executive Standard repo's `_md/` (`publish_repo` in `config/vault-masters.json`) whose front
     matter has `backing: [BL-...]` and is not `draft: true` promotes the cited entries, once the newest commit of
     that file carries a good signature (`git log --format=%G?` is G or U).
   - Only entries that are actually waiting are promoted. Each marker says
     `approved-by-publish <slug> <commit>`. The blog repo is only read; nothing is written there.

Rules that hold either way:

- Nothing is auto-approved. The sentinel writes the master only for an allowed batch or a signed publish.
- The requester is the box (`box:vault-master-sentinel`). It is never a human approval signer, and
  `governance.resolve_signed` refuses any requester who tries to approve its own request.
- `vault-master-promote.py status` lists every batch, its state and its request id, the publish citations, and the
  dropped entries.
- `sentinel --no-push` only reports. It raises no request and writes no master.

## Lane spec changes promote on a cited approval (2026-12-25)

The Cowork scheduled lanes follow one spec note in the vault. Before this change, a person had to carry each approved
change into that note. Now the sentinel does it, in the same way as the pamphlets: an approved source, a scheduled
write, and a fresh read at the next run of each session.

**The cycle**

1. Cowork writes each change to one lane, to several lanes or to all lanes as a draft in its project.
2. Cowork takes the drafts to its weekly Jarvis reconcile. It files one handoff contribution there.
3. The next sentinel run (every 3 hours) reads the handoff. It writes each change that has an approval receipt.
4. Each Cowork session reads the spec note when it starts, so the next run follows the new text.

A change without a receipt stays queued. The report names it.

**The block that the box reads** (one for each change, in a contribution under `spec.contributions`):

```
<!-- spec-change: id=lane-x-hours target=spec section="## 2. Lanes" mode=add
     approval="transcript 2026-12-25 'yes, add that'" genre=industry_legal terms="coach carrier, motorcoach" -->
The text to add.
<!-- /spec-change -->
```

- Do not put a real block in a code fence. The box reads a fenced block as an example and skips it.
- `mode=add` puts the text at the end of the section. `mode=replace` takes the old text, a line `<!-- with -->` and
  the new text. The old text must occur exactly once in the section.
- `approval` is `transcript`, `prompt`, `tool` or `board`, then a date, then the operator's own words in single quotes.
  A `board` receipt also has the `brd-` id before the date. A prompt or tool approval names what was approved.
- `genre` and `terms` are optional. They carry the topic to the news lanes (`shared.news_lanes`). If the genre is a
  known RSS category, the next RSS run also matches the new terms there. If no category fits, the report suggests a
  new one. The box never creates a category. That stays a signed catalog change.
- `feeds` is optional (2026-12-26). It names new feeds: `feeds="Name|https://...; Name2|https://..."`, with a maximum
  of 10 for each change. When the change is promoted, the same run tries each feed. It adds a feed at once if its
  category is known, its host is open and the address gives a readable feed. The next RSS run then reads it.
  - If Pi-hole blocks the host, the feed waits. The push names the host, and the report gives the exact `pihole allow`
    command for that one host. The operator decides. The box never changes the allow list.
  - A feed that waits is tried at each run for 14 days. A line goes out only when its state changes.
  - The box refuses an address that is not https, a private feed address, and a site that refuses automated readers
    (Reddit, the App Store review feeds). A feed that the operator removes later is not added again.

**What the box refuses, with or without a receipt:** a protected section, a deletion, a new heading, a comment marker
in the text, an unknown section or target, more than 8,000 characters, text that the scrub gate blocks, and an id
that was promoted before with other text. An id is promoted once. If the operator removes the text later, it does not
come back.

**What is automatic:** only the target with `auto: true` in `config/vault-masters.json`, which is the lane spec. The
platform rules note is `auto: false`. A change to it waits until the operator runs
`vault-master-promote.py spec --file FILE`. The hard rules in both notes are protected in every mode.

**Limits of the receipt.** This mode differs from `ledger-promote` above: there is no signature. The box cannot read a
Cowork transcript, so it checks that the receipt is complete, not that the words are true. For that reason the report
and the one push for each run show the receipt, the marker in the note keeps it, and the note as it was before each
write goes to `history/`. To undo a change, restore that copy or remove the text.

- Switch: `SPEC_PROMOTE_ENABLED=1` in `dispatch.env`. The default is 0.
- See first, write nothing: `vault-master-promote.py spec --plan`.
- Reports: `spec.report_dir`, with `CURRENT.md` for the newest one. A run with nothing new files and sends nothing.
