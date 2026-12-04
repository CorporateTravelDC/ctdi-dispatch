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

## FCC Form 605 and the felony question (operator 2026-11-30)

FCC Form 605 is the application an amateur files to get, upgrade, renew or change the call sign of a licence.
- **The question.** Since 2017-09-07 every such filing must answer the Basic Qualification Question: has the
  applicant, or any party to the application, ever been convicted of a felony by any state or federal court. The
  Communications Act (§§308(b), 310(d)) obliges the FCC to ask it.
- **A "no"** on an otherwise correct application results in a grant.
- **A "yes"** needs an exhibit explaining the circumstances. The application is held pending until the FCC grants it
  or designates it for hearing. A conviction does not bar a licence by itself.
- **Who sees what.** Volunteer examiners collect only the yes/no; the exhibit goes straight to the FCC.
- Sources: ARRL, "Revised FCC Form 605 Will Ask Applicants 'the Felony Question'"
  (https://www.arrl.org/news/view/revised-fcc-form-605-will-ask-applicants-the-felony-question); the NCVEC Form 605
  (https://www.arrl.org/ncvec-form-605). The FCC's own page (https://www.fcc.gov/wireless/support/knowledge-base/fcc-form-605)
  refused automated fetches on 2026-11-30.

**What the gate does with it.** It honours the outcome and never touches the answer:
- **Only a granted, active licence passes:** status `A`, service `HA`/`HV`, not expired or cancelled, with the
  *granted* operator class.
- **Never counts:** an application held pending (for the felony question or anything else), a pending upgrade (only
  the granted class applies), or a licence past its expiry, including the two-year renewal grace period, when
  transmitting is not allowed.
- **The answer and exhibit are never read, stored, logged or inferred.** The gate trusts the FCC's grant, not a
  person's statement.
- **Abroad:** the same principle applies. Only what the home administration has granted and kept active under its own
  eligibility rules counts. An application, a pending review or a lapsed licence is never permission.

## Safety of life and distress (design, 2026-11-30; not built)

Operator 2026-11-30: the transmit-for-safety logic, explicitly. Today the gate has **no** distress path: an emergency
transmission is made on the radio by hand, outside the platform, as the rules below allow.

| Rule | What it allows | Scope |
|---|---|---|
| ITU Radio Regulations No. 4.9 | a station in distress, or one assisting it, may use any means of radiocommunication at its disposal | worldwide (treaty obligation on administrations) |
| 47 CFR §97.405(a)/(b) | a station in distress may use any means to attract attention, make known its condition and location and obtain assistance; another station may use any means to assist it | stations under FCC rules |
| 47 CFR §97.403 | any means at the station's disposal for the immediate safety of human life and protection of property, **when normal communication systems are not available** | stations under FCC rules |
| ITU RR 25.3 | international third-party traffic only in emergencies or disaster relief, unless an administration decides otherwise | worldwide, per administration |

Not a source of transmit authority: **47 U.S.C. §605** (unauthorized publication or use of communications)
covers intercepting and divulging messages.

**Design: a separate approval kind, `radio-distress`.**
- A person requests it, never an agent, an alert or a timer.
- The request names the rule relied on, the unit, the band and mode, and why normal communications are unavailable.
- It is signed like every kind, time-boxed (default 60 min, renewable by a new signature) and logged.
- It skips the licence lookup only because the rules themselves do.
- Every use is reviewed afterwards: an audit row plus a priority-5 push.
- It never relaxes identification or the no-obscuring rule.

## International operation (design, 2026-11-30; not built)

Operator 2026-11-30: validate a valid call sign **and** the permission to transmit, wherever the station is, keeping
global reach. A licence answers who the operator is. Abroad, the visited country decides who may transmit there
(ITU RR 25.9B). So the gate checks the location first. Sources were opened on 2026-11-29; the ones marked unverified
were not.

1. **Location.** The station's location country is signed by the operator or taken from GPS. It is held separately
   from the licence country, and every check below uses it.
2. **Call sign structure, always.** The ITU Table of International Call Sign Series (RR Appendix 42, the ITU GLAD
   .xlsx export) is shipped offline as a hash-pinned, signed file. The amateur format follows RR 19.68-19.69.
   Portable designators are parsed both ways:
   - `PREFIX/CALL`, used under CEPT and in most countries;
   - `CALL/PREFIX`, used for Canadian and US reciprocal operation (47 CFR §97.119(g)).

   The designator must match the location country. Any mismatch refuses, even when an adapter passed.
3. **Privilege path.** The first that applies wins; anything else refuses.
   - **Home licence:** the location is the licence country, and the country adapter below must pass.
   - **CEPT T/R 61-01:** both countries apply it. That is the CEPT members plus the US, Canada, Australia, New
     Zealand, South Africa, Israel, Peru, Curaçao and the Netherlands Antilles. Conditions:
     - the licence class is CEPT-equivalent (for the US, only Amateur Extra and Advanced, Annex 4);
     - it is for non-residents on temporary stays, within the national licence's validity;
     - local limits apply, for example 3 months per stay in Germany.
   - **CITEL IARP:** both countries are signatories, and the holder has a dated physical permit, valid 365 days or
     until the licence expires. Class 2 is above 30 MHz only. Unverified: the full signatory list.
   - **Bilateral reciprocal:** for example US and Canada. In the US, 47 CFR §97.107 applies: the holder is not a US
     citizen, and privileges are capped at Amateur Extra.
   - **Local guest licence** issued by the visited country.
4. **Confidence, never overstated.**
   - **Verified:** the regulator's own machine-readable data, with status and dates. Each adapter has its own
     freshness limit, like the FCC file's 14 days:
     - US FCC ULS (live);
     - Canada ISED amateur downloads (qualifications; certificates are lifetime);
     - Brazil Anatel open data (class and dates; some rows have no expiry, and those refuse);
     - New Zealand RSM and Japan MIC through their APIs (unverified: terms and fields).
   - **Allocated:** the data shows the call sign and its class but no expiry (UK Ofcom, Germany BNetzA, Australia's
     call sign register; all unverified). This reads "call sign allocated", never "licence current".
   - **Attested, unverified:** everything else (for example the Netherlands, which publishes no list), and every
     CEPT, IARP or local permit. The operator uploads the document; its sha256 and expiry are recorded, and a human
     signs. It expires at the document's date or the local limit, whichever is sooner. It is labelled unverified on
     every screen and log, and is never upgraded.
5. **Local rules.** Every grant abroad carries "check the local band plan, power and mode": allocations differ by
   ITU Region, and visiting privileges follow the host country.
6. **Fail closed.** A missing adapter, stale data, an unknown country or a parse error refuses. A deny always goes
   through.

**Build order** (each step its own reviewed change, synthetic Q-prefix fixtures, no network in tests):
1. the jurisdiction model, the Appendix 42 check and the privilege rules;
2. the attested-document path;
3. one adapter at a time: Canada, then Brazil, New Zealand and Japan;
4. `radio-distress`.
