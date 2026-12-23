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

## Not built yet

The 2026-12-09 spec also proposed a `ledger-promote` approval kind (one signed request per batch) and automatic
promotion of an entry when a signed publish cites it. Neither is built. Today the operator's `apply` run is the
promotion, and the sentinel makes sure a gap cannot grow unseen.
