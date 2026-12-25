# Licence keys for CTDI Dispatch (phase 1: report only)

Status: phase 1, 2026-12-24 (operator). The key format, the verify library, the usage log, `scripts/licence.sh`,
`scripts/licence-issue.py` and the `licence-issue` approval kind exist. **Nothing is blocked.** No capability is
disabled and no account goes inert. The hooks only log a verdict and count a use.

Design notes: vault `01-Sources/personal-notes/Series/contributions/licence-key-design/` (v0.1 and v0.2), and the
operator decision of 2026-12-24 that the gate covers every capability at the capability level.

## The fit with the licence

The repository licence is the Business Source License with an Additional Use Grant (`LICENSE`). Personal,
non-commercial use and internal relay use are free. A fee-based service to a third party needs a separate commercial
licence. A licence key makes these terms visible in the software. It does not change them.

## The key

```
ctdi1.<base64url payload>.<base64url signature>
```

- The signature is Ed25519 over the bytes `ctdi1.<base64url payload>`.
- The payload is canonical JSON. A payload with an unknown key or a missing key is rejected.
- Payload of a licence: `licence_id`, `holder`, `class`, `term`, `capabilities`, `fingerprint` (the machine),
  `seats`, `issued`, `not_after`, `renew_by`, and `v` and `typ`.
- Other token types: `refresh` (the reply to an accepted check-in) and `revocation` (a signed list of revoked licence
  ids, fingerprints and key hashes).
- The install verifies every token offline with the developer's public key. The keys are `TRUSTED_KEYS` in
  `src/common/licence.py`. Phase 1 ships none, so every key shows as "unverifiable". The operator adds the public
  half of an offline signing key in a signed change.
- The machine fingerprint is a hash of the install's own Ed25519 public key. `licence.sh request` makes that key
  pair locally, in the state directory.
- Crypto: the `cryptography` package when it is present (the web image), else the `openssl` command. No new
  dependency.

## Classes and clocks

| class | capabilities | term |
|---|---|---|
| personal | every capability (`*`) | never expires. A yearly good-faith update by email is not enforced. |
| research | every capability (`*`) | one calendar year (v0.1; the operator has not restated it) |
| commercial | named capabilities only | provisional for 30 days, then one calendar year |
| api | named capabilities, and `api` must be one of them | as commercial |

For commercial and api keys:

- **Inactivity pause.** More than 7 days with no use of a capability on a machine pauses that capability there. A
  use does not clear the pause. A fresh refresh token by email clears it.
- **Staleness.** More than 30 days with no accepted check-in makes the licence stale (inactive).
- **Revocation.** The licence, the machine fingerprint and the key can each be revoked. The grounds are provable
  evidence of deliberate misuse, or signs that the usage log was changed, found at renewal time.

The verdict states are `unlicensed`, `unverifiable`, `invalid`, `revoked`, `wrong_machine`, `not_yet_valid`,
`expired`, `stale`, `capability_off`, `paused`, `provisional` and `active`. Only `provisional` and `active` would
allow a use in a later, enforcing phase. With no key, the verdict is "unlicensed (report only)".

## Capabilities

The gate works at the capability level. Each capability is on or off in the key as a whole. Watchlists are one
capability, whatever their scope (flight, train, vessel, batch, permanent). There is no per-scope gate.

| capability | what it covers |
|---|---|
| `watchlists` | Flight, train and vessel watches and their milestone pushes (`web/routes/watchlist.py`, every scope). |
| `positions` | Live positions and tracks: ADS-B, ACARS, AIS, SWIM positions and the airspace map. |
| `flow_alerts` | NAS ground stops, ground delay programs, EDCTs and TMI pushes, and the NAS map. |
| `assignments` | Airport board data: gate, terminal and baggage belt for each leg (FIDS, assignments). |
| `runner` | The runner, the live dispatch panel on production data. |
| `briefs` | Model-written briefs, digests and daily watches. |
| `ask` | The ask bar and its lookups. |
| `api` | The dispatch API for admin actions and action-scoped tokens. |
| `ingest` | The feed ingest: SWIM, NWS, Amtrak and the local receivers. |
| `second_brain` | The vault, the research routes and the shared workspace. |

Phase 1 hooks (report only):

- `auth.require_admin` counts one `admin_action` use of `api` for every admin API action.
- The six watchlist add routes count one `watch_add_*` use of `watchlists` each.

## Privacy guards are never behind the key

LADD, withheld aircraft, trains and vessels, the demo scrub and the public scrub stay on in every licence state. A key
can remove a capability in a later phase. It never removes a protection.

## The usage log

Every install keeps a local, hash-chained usage log in its state directory (`usage.jsonl`). It holds counts only,
by type and capability, per day. It never holds a position, an identifier, a flight, a person or customer data. Each
entry has the fields `seq`, `day`, `type`, `capability`, `count`, `prev` and `hash`, and nothing else. The open day is
counted in `usage-open.json` and goes into the chain when the day closes.

At renewal the developer side compares the chain with the last accepted check-in. Each of these is a sign of tampering:

- a **break**: the chain does not verify, or the accepted head is not on it;
- a **rewind**: the head has fewer entries than before;
- a **count drop**: a running total by type and capability is lower than before.

## The email-only flow

All requests, check-ins and renewals go by email to the contact address, `LICENCE_CONTACT`
(`config/dispatch.env.example`; the public default is developer@csexecutiveservices.com). No public endpoint exists
for them. The scripts write files. They send nothing.

1. **Request.** The holder runs:
   ```
   scripts/licence.sh request --holder "NAME" --class commercial --use "STATEMENT" --capabilities watchlists,api
   ```
   It makes the install key pair (first time only) and writes a request file with the holder, the class, the use
   statement, the machine fingerprint, the install public key and the attestation below. The file is signed with
   the install key. It prints the contact address.
2. **Issue (developer, offline).**
   ```
   scripts/licence-issue.py ask --request REQ.json --kind licence
   scripts/approve.sh allow <approval id>        # a human who is not the requester
   scripts/licence-issue.py issue --request REQ.json --kind licence --approval <id> \
       --signing-key /path/to/offline-key.pem --out KEY.token
   ```
   `issue` refuses unless the `licence-issue` approval is allowed, binds this exact issue (request, check-in, kind
   and term, by sha256), was signed by someone other than its requester (the two-party lock, also held by
   `governance.resolve_signed`), and was not used before. The developer sends the key by email.
3. **Import.** `scripts/licence.sh import KEY.token`.
4. **Check-in (commercial and api).** `scripts/licence.sh checkin` writes one file, signed with the install key: the
   licence id, the fingerprint, the usage log head and its entry count, the entries since the last accepted check-in,
   the open day's counts and the date of last use for each capability. The holder sends it by email.
5. **Refresh.** The developer runs `ask` and `issue` with `--kind refresh --checkin CHK.json`. A break, a rewind or a
   count drop refuses the refresh and is grounds for a revocation review. The holder imports the refresh token. It
   resets the 30-day staleness clock and clears a pause.
6. **Full term.** After the provisional term, `--kind licence --term annual --checkin CHK.json` issues the one-year key.
7. **Personal annual update.** Once a year the developer may ask by email for a confirmation of the use and for
   `scripts/licence.sh export-log`. If nobody answers, nothing expires.

`scripts/licence.sh status` shows the verdict for each capability and the usage log head.

## Attestation (in every request)

> I request a CTDI Dispatch licence of the class above. I state that my use matches that class and the use statement I give. I will not use the software to locate, follow or monitor a person without their consent, or to get round privacy protections such as LADD or withheld aircraft. I understand that the software keeps a local usage log of counts by type and capability, with no location data, and that the developer may ask for it. I understand that the licence, this machine's fingerprint and the key may be revoked on provable evidence of deliberate misuse, or on signs that the usage log was changed.

## State directory

`LICENCE_STATE_DIR`, else `<DISPATCH_STATE_DIR>/licence` (`/var/lib/corporatetraveldc/licence`). The web container
mounts the same directory. It holds `install.json`, `install-key.pem` (mode 0600, never printed), `licence.token`,
`refresh.token`, `revocations/`, `usage.jsonl`, `usage-open.json`, `last-use.json`, and the `requests/`,
`checkins/` and `exports/` files.

## What a key cannot do

- The code is source-available. Anyone can patch the check out of their own copy. The key is not copy protection.
- Its value: every commercial use maps to a named holder, a missing key is evidence under the licence terms, our own
  deployment and images can fail closed in a later phase, and a service that we run can ask for the key on the
  server side, which is the only real enforcement point.
- On the Change Date, 2030-08-24, that version of the software becomes available under the GNU General Public
  License, version 3 or later. No key can be required for it after that date.

## Later phases (not built)

2. The licence factor for every account in our deployment: alert only for one week, then enforced.
3. The enforcing gate on the capabilities and the optional signed revocation list in the public repository.
4. Public documentation, the request page and the annual-update email template.
