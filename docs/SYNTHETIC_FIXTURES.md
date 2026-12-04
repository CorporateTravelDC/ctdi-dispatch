# Synthetic fixtures: the known-good list and the don't-use list (2026-11-30)

**Rule (operator 2026-10-23, adopted here 2026-11-30):** every value in a test, fixture, docstring, doc example,
demo or relay that stands in for a real identifier comes from the **known-good list below**. Never invent one, and
never copy a real one in. A made-up value that only *looks* real passes local tests and fails at `push-public`, after
the private commit is already signed. If a new synthetic form is truly needed, register it in the guard's allowlist
**in the same change**, with a one-line reason, and check it against the real protected lists first (LADD, the
privacy lists, the scrub's forbidden literals). Fix the fixture, never the gate: a fail-closed control is never
weakened to clear a release.

`tests/scripts/test_synthetic_fixtures.py` holds the machine-readable block below against the guards' own allowlists,
so this page can't drift from the code.

## Known good

```known-good
uuid        00000000-0000-0000-0000-000000000001   # ALLOWED_UUID_RE: 00000000-0000-0000-0000-00000000000[0-9a-f]
uuid        00000000-0000-0000-0000-00000000000a
ipv4        192.0.2.10                             # RFC 5737 documentation ranges: 192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24
ipv4        198.51.100.7
ipv4        203.0.113.5
ipv4        100.64.0.1                             # tailnet test peers: ONLY these exact CGNAT values
ipv4        100.64.0.5
ipv4        100.64.0.11
ipv4        100.64.0.12
ipv4        100.64.0.13
email       swimuser@example.com                   # ALLOWED_EMAIL_DOMAIN_SUFFIXES: example.com/.org/.net, example.ts.net, .invalid, .example, .test
email       someone@corporatetraveldc-dispatch.invalid
domain      dispatch.example.com
tail        Q7K2M                                  # synthetic Q registry (README "Synthetic aircraft identifiers")
tail        N000TS                                 # N0 + anything: no US registration starts N0
hex         000001                                 # also 000002
callsign    QQQ123
callsign    UAL9999
```

Also known good, by form rather than single value:

- **Aircraft.**
  - Demo Q marks: Q plus 5 characters from `0123456789ABCDEFGHJKLMNPRSTUVWXYZ`, made by the demo scrub's HMAC, never typed.
  - N-format illustrations start with `N0`.
  - A test that needs a "real-shaped" US registration builds it at run time from pieces, using letters the FAA never
    issues (I, O). It is never written as one literal.
  - Strings the registration check deliberately ignores: `38.9N`, `N1 rpm`, `NOTAM N2`.
- **IPv6:** `2001:db8::/32` (RFC 3849). The scrub has no IPv6 check, so this is convention.
- **Maritime and rail:** MMSI with MID `999` (unassigned). Vessel names and rail ids are long, obviously synthetic
  strings, allowed by hash in `scripts/leak-guard/privacy-review-allow.sha256`. Letters-only short names are out.
- **Secrets:** `CHANGE_ME`, `YOUR_*`, `ctdc_svc_example`, all-`x` or all-`0` runs, `REDACTED…`, `<...>`; files named
  `*.example` / `*.template`. A test that needs a token-shaped string builds it at run time.
- **Devices:** `dev-<10 hex>` tags only, with made-up names in fixtures. A real device name never appears, not even
  in a test.
- **Radio:** `CALLSIGN` as a placeholder; Q-prefix call signs in tests (never allocated in the US).
- **The FDPS fixture family:** `AAA01234-5678-9abc-def0-0000000000NN`, exactly 01-27 (`ALLOWED_UUIDS`). A new
  number needs an allowlist edit in the same change.

## Don't use

| Don't | Why (what bit us) |
|---|---|
| A random-looking UUID you typed | The UUID gate can't tell it from a real one. 08-18 and 08-31: captured GUFIs; 11-30: the ask session id. |
| Any other `100.64.x.x` peer, or a real tailnet address or device name | 11-02 and 11-28: unlisted test peers (`.21`/`.22`), and a real device name in tests. |
| `N` + a non-zero digit + anything, even "obviously fake" | 10-08: 46 "illustrative" tails were real, 9 of them LADD-listed. 11-19: a real tail, hex and callsign were copied from a live case into the census test. |
| Real captured FDPS/FIXM messages, hexes or foreign registrations as fixtures | Template them into the families above. |
| Real or real-shaped mail domains, or an allowlisted address with `-` glued on (shell `${VAR:-addr}`) | 08-16; 09-05: the email gate refused, and the push "passed" vacuously from the wrong directory. |
| Secret-shaped fakes (Twilio-like `AC…`, 20+ random characters, a bare token prefix in prose) | 08-24, 08-26, 09-06: credential-scanner false positives. |
| Short letters-only vessel or rail names in keyed fields | 10-23: a vessel name equalled a LADD entry. |
| Example call signs, tails or registrations in docstrings | 10-15 and 11-02: the LADD tripwire refused the push. |
| Literal sample registrations in hook or policy tests | 10-27: a sample in an "allowed" test was LADD-listed. |
| Phone EXIF data in PNGs; `x@unit.service` strings read as emails | 11-02, 10-15. |
| Building patches under `/tmp/claude-1007` | 11-27: the root leak scanner rewrote a TRACON identifier in three tracked files mid-build. Use `~/work`. |
| Test rows, files or alerts that can reach production (watchlist rows, dedup files, ntfy, the production database) | 09-05: test rows paged the operator's phone. 10-03: a test run reached the production database. 10-14: a guard test sent a real alert. Sandboxes are closed on purpose. |
| Fixture values that can't occur live (for example the one meter fix that never appears) | 09-05: green tests hid a broken enrichment. Use production-shaped values. |

## Before handing off a patch (agents)

1. Grep the patch's added lines for UUIDs, IPv4s, emails and N-registration shapes. Each must be on the known-good
   list or the guard's allowlist.
2. Run the public scrub's own `scrub_tree()` verify on the staged tree: HEAD plus your patch plus everything queued
   ahead of it. An agent account can run it: on 2026-11-30 it passed on the whole queued tree. Report what it said.
3. Grep the patch for the leak scanner's redaction marker (`[REDACTED:` or the LADD marker). A rewrite means the build tree was under a scanned path.

## Incident index (value classes only)

About 40 incidents from 2026-08-16 to 2026-11-30, from the git history, the vault (CASEBOOK G1, G2, P10, P11, D13,
D14, P33, P34, G21; checkpoints 20260905/06, 20261003, 20261022/23, 20261025) and the relay ledger (`/srv/ctdc-ea/*.log`,
the failure record). The pattern is constant: a real-shaped value passes local tests and fails at `push-public`.
The same lesson came back after it had been recorded (11-02 → 11-19; 11-27 → 11-28).
