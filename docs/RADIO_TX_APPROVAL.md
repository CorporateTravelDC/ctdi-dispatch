# The radio-tx approval: signed, licence-checked amateur transmit

> Added 2026-11-27 (UTC) by ctdc-agent-anthropic-claude-ea, on the operator's decisions of the same day:
> - keep the transmit gate;
> - every radio-tx sign needs the operator's call sign;
> - the call sign is cross-validated against the FCC's own download.
>
> Design context: the Safety section of `docs/deployment-profiles/compositions/EMCOMM-RADIO-CONTAINERS.md`.

## What it is

`radio-tx` is an approval kind (`common/governance.py` `APPROVAL_KINDS`), signed like every other kind: a human's
SSH signature over the exact request, made with the passphrase-protected approval key (`scripts/approve.sh`).

**What the request names:**
- the call sign;
- one unit (`direwolf`, `pat`, `ardopcf`, `rigctld` or `fldigi`);
- the band and mode;
- the session length, at most 240 minutes.

The request waits 10 minutes for a signature by default and 30 at most. The operator is at the radio when they ask.
The session runs from the moment it is signed.

**Who can do what.** An agent account may create a request. It can never sign one: the signer must be an active
human board signer with a registered approval key, and never the requester (`governance.resolve_signed`).

## The licence check, three times, each failing closed

The call sign must be a currently valid amateur licence in the FCC Universal Licensing System's own data:

1. **When the request is made:** `scripts/radio/radio_tx_gate.py request` refuses to create it.
2. **When the operator signs:** `governance.resolve_signed` refuses an allow, so the request stays pending. A deny
   always goes through.
3. **When the unit starts:** `radio_tx_gate.py check` exits non-zero.

**What counts as valid:**
- the call sign has a row in `radio_licenses` (`pg_schema/0093`);
- the row is at most 14 days old;
- the licence status is `A` and the service is `HA` or `HV` (amateur);
- the expiry date is after today and there is no cancellation date on or before today;
- an operator class is on record.

**Anything else refuses:** a missing row, a stale one, or any error reading the store.

### Where the data comes from

- **The file:** `https://data.fcc.gov/download/pub/uls/complete/l_amat.zip`, the FCC's complete amateur licence
  file over HTTPS.
  - The FCC regenerates it weekly, on Sunday. The 2026-11-27 check showed `Last-Modified: Sun, 22 Nov 2026`,
    192,801,055 bytes.
  - The download refuses a redirect off data.fcc.gov.
- **What is read:** only `HD.dat` (call sign, status, service, expiry, cancellation) and `AM.dat` (operator class),
  and only for the configured call sign.
  - `EN.dat`, and every name, address, FRN, certifier and demographic field, is never read, kept or logged.
  - The zip is deleted after parsing.
- **What is stored:** the database row keeps the call sign, the licence fields above, and the file's
  Last-Modified, sha256 and fetch time.

**Sources not used:**
- **QRZ:** its XML lookup needs a subscription credential on the box.
- **Mirrors (HamDB, callook):** they are copies of the same FCC data with no authority of their own.
- **The FCC License View API** (`data.fcc.gov/api/license-view/...`): on 2026-11-27 it answered 301 to
  www.fcc.gov and dropped its query string, so it is not a working second source.

## Operator steps

**First run, and weekly after the Sunday file:**

```
scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/radio/uls-refresh.py --callsign CALLSIGN
```

- **The call sign:** pass `--callsign`, or set `RADIO_CALLSIGN` in the radio units' secrets file. It is never put
  in a tracked file.
- **Metered uplink:** the download is about 190 MB, and it is refused while the default route is on the metered
  hotspot unless you pass `--allow-metered`.
- **Your own copy:** `--zip <file>` uses a file you downloaded yourself.
- **Output:** one line with the call sign, status, class and expiry.
- **A call sign missing from the file** has its stored row removed, so an old row can never keep validating.

**A session:**

```
scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/radio/radio_tx_gate.py request \
    --callsign CALLSIGN --unit direwolf --band 2m --mode packet --minutes 60
scripts/approve.sh allow <id>
```

Then start the unit. While a session runs, identify at least every 10 minutes and at the end of each communication
(47 CFR §97.119(a)), and send nothing encoded to obscure its meaning (§97.113(a)(4)).

## The hook the radio units add

Each radio-attached unit (patch B, the EMCOMM quadlets) carries one line, so it cannot start outside a signed,
licence-checked session:

```
ExecStartPre=%h/corporatetraveldc/scripts/with-dispatch-env.sh env PYTHONPATH=%h/corporatetraveldc/src python3 %h/corporatetraveldc/scripts/radio/radio_tx_gate.py check --unit <unit>
```

- **Repo path:** adjust it to wherever the units' other `ExecStartPre=` lines point at the repo.
- **Which units:** only the transmit-capable units need it. The receive-only APRS iGate has no PTT path and does
  not.
- **When it is checked:** the check runs at start only. A session that ends while the unit is running is closed by
  stopping the unit. A timer that stops each unit at `until` is a follow-up.

Tests: `tests/scripts/test_radio_tx_gate.py`. They use synthetic ULS files with Q-prefix call signs (never
allocated in the US) and make no network calls.
