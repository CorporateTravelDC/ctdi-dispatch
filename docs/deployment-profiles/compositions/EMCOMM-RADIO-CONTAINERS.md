# EMCOMM radio containers: Winlink, FLDigi, APRS and iGate (design spec, staged 2026-11-27)

> **Spec only. Nothing is built, pulled, installed or started.** This is a later slice of
> [`EMCOMM-HAZARD-COMPOSITION-SPEC.md`](EMCOMM-HAZARD-COMPOSITION-SPEC.md) §4, drafted 2026-11-27 (UTC) by
> ctdc-agent-anthropic-claude-ea at the operator's request.
>
> It follows the container rules of [`../office-skeletons/README.md`](../office-skeletons/README.md):
> - **Disabled templates.** No `[Install]` section, and the units are not in the boot, rollout, refresh, restart,
>   lockdown or watchdog scripts.
> - **Pinned images,** or images built from a pinned recipe.
> - **Secrets:** each service has its own secrets file.
> - **Limits:** `Slice=production.slice`, a memory cap, a CPU quota and `NoNewPrivileges=true`.
> - **No SQLite.**
> - **Tailnet-only UI ports.**
>
> The composition keeps `radio_tx: disabled` and `outward_delivery: disabled` until a separate, signed approval.
> Callsigns appear only as `CALLSIGN` placeholders.

## Summary

| Container | Role | Image | Transmits? | First slice |
|---|---|---|---|---|
| `corporatetraveldc-aprs-igate` | Receive-only APRS iGate: RTL-SDR on 144.390 MHz, then Dire Wolf, then APRS-IS | built locally, pinned: Dire Wolf **1.8.1** (GPLv2) + rtl-sdr | **No** | 1 |
| `corporatetraveldc-direwolf` | Dire Wolf on a real radio through a sound-card interface (KISS/AGW for Pat and APRS) | same built image, different config | RX first; TX only behind approval | 4 / 5 |
| `corporatetraveldc-pat` | Winlink client (Pat **1.0.1**, MIT): telnet to CMS over the internet first, then RF | `docker.io/la5nta/pat:1.0.1` (official, multi-arch incl. arm64; scratch-based, non-root) | Telnet: no RF. RF: behind approval | 3 |
| `corporatetraveldc-ardopcf` | ARDOP HF modem for Pat over RF | built locally, pinned ardopcf release binary | behind approval | 4 / 5 |
| `corporatetraveldc-rigctld` | Hamlib rig control (CAT/PTT) shared by the modems | built locally, Debian Hamlib | keys the radio only when a modem asks | 4 |
| `corporatetraveldc-fldigi` | FLDigi **4.2.13** with flmsg **4.0.24** and flamp **2.2.14** (ICS-213 forms, file broadcast), headless under Xvfb with noVNC | built locally, pinned | behind approval; agent XML-RPC cannot transmit | 6 |

**VARA HF/FM is not included.** It is proprietary shareware that runs only on Windows. On a Pi it needs Wine plus
Box86/Box64, and the Pi 5's 64-bit, 16k-page kernel makes the 32-bit route fragile. Its author announced a
multi-platform version in November 2026; revisit when it ships. Until then, ARDOP (ardopcf) is the open RF modem
for Pat.

## Hardware prerequisites

- **A dedicated RTL-SDR for APRS receive.**
  - The existing SDRs serve ADS-B (1090 MHz) and VDL2/ACARS (`dumpvdl2`, `ultrafeeder`), and none can also sit on
    144.390 MHz.
  - Give the new dongle a unique serial (`rtl_eeprom -s`) and a udev symlink (`/dev/sdr-aprs`).
  - The container gets **only that device path**, never `/dev/bus/usb`. Without the serial pin, a reboot can hand
    the wrong dongle to the wrong decoder.
- **USB power.** Use the powered 7-port hub (live since 2026-11-20). A third SDR on a shared hub can brown out the
  ADS-B dongle, so watch `adsb-feed-silence-watchdog` after the change.
- **A 2 m antenna for 144.390 MHz.** A separate vertical is better than splitting the 1090 MHz ADS-B antenna.
- **For any transmit slice:**
  - **A transceiver** with a data port.
  - **A sound-card interface.** A Digirig is recommended: a CM108-class USB codec plus a CP2102 serial port for
    CAT, with PTT on the CM108 GPIO (`/dev/hidrawN`) or serial RTS. A SignaLink is VOX-keyed, with no CAT, and is
    less controllable.
  - **An HF antenna** for ARDOP, with its placement planned alongside the Starlink mast.
- **Sound-card exclusivity.** ALSA gives one process the interface at a time. So Dire Wolf (radio), ardopcf and
  FLDigi carry `Conflicts=` with each other, and only one RF modem runs at a time.

## Containers

**Common to every unit:**
- **Quadlets:** rootless Podman, under the live `.config/containers/systemd/emcomm-radio/` subdirectory, so the
  drift check and `stack-refresh.sh` never touch them.
- **Device access:** `AddDevice=` for the one path needed, plus `GroupAdd=keep-groups` for `audio`/`dialout`; never
  `--privileged`.
- **Limits:** `Slice=production.slice`, `NoNewPrivileges=true`, `DropCapability=ALL`, a memory cap and
  `CPUQuota=`.

**Ports.** Tailnet UI ports start at **8110**:
- 8101-8103 are the office skeletons.
- 8104-8108 are reserved for the vertical skeletons (`../office-skeletons/VERTICAL-SKELETONS.md`).

### 1. `corporatetraveldc-aprs-igate` (receive-only)

**Image.** `localhost/ctdc-direwolf:1.8.1`, built from a tracked Containerfile:
- base `debian:trixie-slim`, pinned by digest at build;
- `rtl-sdr` from Debian;
- Dire Wolf built from the `1.8.1` tag at its commit hash (released 2025-11-13).

Community images exist (`ghcr.io/bklofas/rtl-aprs-igate`, `w2bro/direwolf`), but there is no official one. So the
platform builds its own, from a manifest-signed recipe with a provenance receipt.

**Pipeline.** `rtl_fm -d <serial> -f 144.39M -s 24000 - | direwolf -c /etc/direwolf/igate.conf -r 24000 -t 0 -`

**Config** (tracked, non-secret):
- `ADEVICE stdin null`: no audio output, so it **cannot** transmit;
- `IGSERVER noam.aprs2.net`;
- `IGTXVIA 0 0` and no `IGTXLIMIT`: no internet-to-RF gating;
- no `PBEACON` (see open question 2);
- `IGLOGIN CALLSIGN-10 <passcode>`, filled in at start from the secrets file.

**Secrets file.** `/etc/corporatetraveldc/aprs-igate-secrets.env`: `APRSIS_CALLSIGN`, `APRSIS_PASSCODE`.

**Network.** APRS-IS is outbound TCP 14580. Dire Wolf's KISS (8001) and AGW (8000) ports are **never published**:
host port 8000 is the dispatch API. A local consumer reaches them on an internal `emcomm-radio.network`
(`Internal=true`).

**Devices.** `AddDevice=/dev/sdr-aprs`.

**Resources.** Memory cap 96m (Dire Wolf plus rtl_fm run well under 50 MB), `CPUQuota=25%`, `Nice=5`.

**Output.** The decoded-packet log on a volume, which is what slice 2 reads.

### 2. `corporatetraveldc-direwolf` (radio, sound card)

**Image.** The same `localhost/ctdc-direwolf:1.8.1`.

**Devices.** The interface's ALSA card only, through a udev-named card. PTT goes through the CM108 GPIO
(`/dev/hidraw-digirig`) or serial RTS (`/dev/ttyUSB-digirig`).

**Config:**
- `ADEVICE plughw:CARD=digirig`;
- `PTT CM108 /dev/hidraw-digirig`, **commented out until slice 5**: without a PTT line, Dire Wolf cannot key the
  radio;
- KISS on the internal network for Pat.

**Resources.** Memory cap 96m, `CPUQuota=50%`.

**Unit ordering.** `Conflicts=corporatetraveldc-ardopcf.service corporatetraveldc-fldigi.service`.

### 3. `corporatetraveldc-pat` (Winlink client)

**Image.** `docker.io/la5nta/pat:1.0.1`, pinned by digest at install.
- The official image. Its manifest lists amd64, arm64, 386, arm/v7 and arm/v6.
- Scratch-based and non-root, with a web UI on 8080.
- 1.0.1 hardened the web UI against untrusted message and form content.

**Mailbox.** Files on a volume, with no database.

**Transports, in slice order:**
1. telnet to CMS (internet, no RF);
2. ARDOP through `corporatetraveldc-ardopcf`;
3. AX.25 packet through Dire Wolf.

**Secrets file.** `/etc/corporatetraveldc/winlink-secrets.env`: `WINLINK_PASSWORD`. The Pat config (`mycall`,
`secure_login_password`) is rendered at start into a tmpfs path, never into the tracked tree. Check Pat 1.0.1's
config and environment handling before building.

**Port.** The web UI is published on the tailnet address only, at `:8110`. The operator's own login uses it;
agents get no route to it.

**Resources.** Memory cap 96m, `CPUQuota=25%`.

### 4. `corporatetraveldc-ardopcf` (ARDOP modem)

**Image.** `localhost/ctdc-ardopcf:<release>`: the pinned Linux arm64 release binary from `pflarue/ardop`
(sha256-pinned in the Containerfile), on `debian:trixie-slim` with the ALSA libraries.

**Licence.** MIT since v2.0.3.2.1 (2024-04-01). The ardop users list flagged a GPL Reed-Solomon component, so
treat the binary as GPL-encumbered and say so in the third-party notices.

**Ports.**
- 8515 (command) and 8516 (data), on the internal network for Pat.
- The optional web GUI, tailnet-only on `:8112`.

**Devices.** The interface's ALSA card. PTT goes through `rigctld` (`--hamlib`) or CM108.

**Resources.** Memory cap 96m, `CPUQuota=50%`.

**Unit ordering.** `Conflicts=` with Dire Wolf (radio) and FLDigi.

### 5. `corporatetraveldc-rigctld` (Hamlib)

**Image.** `localhost/ctdc-hamlib:<debian-version>` (Debian trixie `libhamlib-utils`, version pinned).

**Command.** `rigctld -m <rig model> -r /dev/ttyUSB-digirig -s <baud> -T 0.0.0.0 -t 4532`, on the internal network
only.

**Devices.** The CAT serial port.

**Resources.** Memory cap 32m.

**Safety.** `rigctld` keys PTT for any client that asks. So it starts only in slices that hold the TX approval, or
with the PTT method set to `NONE`.

### 6. `corporatetraveldc-fldigi` (FLDigi, flmsg, flamp)

**Why Xvfb plus noVNC.** FLDigi is an FLTK GUI with no true headless mode, and its man page documents running it
under `xvfb-run` and driving it over XML-RPC. Two alternatives were rejected:
- **flrig alone:** flrig is rig control, not a modem.
- **A laptop:** keeps the decoder off the platform's audit trail.

**What the container runs:**
- Xvfb on `:99`;
- `x11vnc` on localhost, with noVNC/websockify for the operator's browser;
- `fldigi --xmlrpc-server-address 0.0.0.0 --xmlrpc-server-port 7362 --xmlrpc-deny 'main\.(tx|tune|run_macro)'`.

The deny list removes the XML-RPC methods that transmit, so a platform or agent client can read decoded text and
status but never key the radio. flmsg (ICS-213 and the other NBEMS forms) and flamp (file broadcast) run in the
same X session.

**Image.** `localhost/ctdc-fldigi:4.2.13`, built from the pinned W1HKJ source tarballs (sha256-pinned), because
Debian's packages lag behind:
- fldigi 4.2.13;
- flmsg 4.0.24;
- flamp 2.2.14;
- flrig 2.0.12, only if CAT goes through flrig rather than `rigctld`.

**Ports.**
- noVNC on tailnet-only `:8111`, with a VNC password.
- XML-RPC 7362 on the internal network only.

**Secrets file.** `/etc/corporatetraveldc/fldigi-secrets.env`: `FLDIGI_VNC_PASSWORD`.

**Devices.** The interface's ALSA card. PTT goes through `rigctld`/flrig or CM108.

**Resources.** Memory cap 512m (FLDigi, Xvfb and noVNC together are about 250-400 MB), `CPUQuota=100%`, `Nice=10`.

**Unit ordering.** `Conflicts=` with Dire Wolf (radio) and ardopcf.

**RAM** (the box has 15 GB, about 3 GB free):
- Slices 1-3 add about 200 MB together.
- FLDigi adds up to 512 MB, and only while it runs.
- The sound-card modems are never on at the same time.

## How outputs feed the platform

**APRS into the movement graph (slice 2, shadow first).**
- **A new source,** `local_aprs`, with its own allowed fields:
  - station/SSID;
  - position, with APRS ambiguity preserved;
  - course, speed and altitude;
  - symbol, comment and path;
  - timestamp.
- **It follows the glossary's logic rules:**
  - position only, never OOOI and never an aircraft identity (as with ADS-B);
  - repeat checks keyed on stable fields;
  - UTC.
- **Privacy.** APRS is public on APRS-IS, but a time series of one person's beacons is pattern of life:
  - store the minimum, with retention set by the operator;
  - never re-publish raw tracks;
  - anything re-published (runner panel, demo, posts) passes the LADD/withheld rules. A station that maps to a
    withheld aircraft or vessel is withheld, and is shown as counts only.

**Winlink into an audit-logged inbox (slice 3).**
- The platform reads Pat's mailbox through Pat's local HTTP API, or the mailbox volume mounted read-only. Every
  read and send is logged with the account and the time.
- Message bodies never go to the vault, the board or ntfy automatically. Only counts and subjects reach the
  operator's own view.
- Sending is the operator's own action in Pat's UI; agents get no send path. That keeps `outward_delivery:
  disabled`.

**FLDigi into a net log (slice 6).** Decoded text and flmsg forms are read over XML-RPC (receive methods only) into
an operator-only net log, with the same rule: nothing is forwarded automatically.

## Safety and regulatory

- **No automatic transmit.**
  - No unit configures a beacon, a digipeater or an internet-to-RF path. The receive-only iGate has
    `ADEVICE stdin null` and `IGTXVIA 0 0`.
  - The radio-attached units ship with PTT unconfigured.
  - The composition's `radio_tx: disabled` stays the gate in code.
- **Transmitting needs a human approval.** A new approval kind, `radio-tx`, joins the fixed set in
  `src/common/governance.py`; adding it is a reviewed change of its own.
  - It is signed by the operator's SSH key over the exact request: unit, band/mode and duration.
  - It is short-lived, and enables PTT in one unit for one attended session.
  - Agents can request it, never grant it, as with every approval.
- **FCC Part 97** (checked against 47 CFR on 2026-11-27):
  - **Identification, §97.119(a).** A station "must transmit its assigned call sign on its transmitting channel at
    the end of each communication, and at least every 10 minutes during a communication". Dire Wolf, Pat/ARDOP and
    the FLDigi macros all carry `CALLSIGN`.
  - **No obscuring, §97.113(a)(4).** "messages encoded for the purpose of obscuring their meaning" are prohibited.
    Winlink's published compression is not that, and nothing in this stack adds encryption on RF.
  - **Control operator.** Every transmit session has the licensed control operator present; this design uses no
    automatic control.
  - **Credentialed frequencies.** HEARS, HEART and SHARES frequencies or credentials never enter these configs
    (the composition spec's CUI rule). APRS's 144.390 MHz is a public national frequency and may sit in tracked
    config.

- **Safety of life and international operation** (design, 2026-11-30): the `radio-distress` approval kind (ITU RR No. 4.9, 47 CFR §§97.403 and 97.405) and the location-first international licence gate are specified in `docs/RADIO_TX_APPROVAL.md`. Neither is built; the gate is FCC-only until they are.

## Slice order (each needs its own approval)

| Slice | Builds | Proves |
|---|---|---|
| 0 | This spec | nothing runs |
| 1 | APRS receive-only iGate: decode-only first, then RF to APRS-IS upload, no beacon | a third SDR coexists with ADS-B and VDL2 (USB power, CPU, quiet feed-silence watchdogs); device-scoped passthrough; quadlet rules held by tests |
| 2 | the `local_aprs` source in shadow, into the movement graph | source field rules, retention, withheld checks on re-publication |
| 3 | Pat over telnet to CMS, no RF | Winlink account, mailbox volume, audit log, tailnet-only UI, agents with no send path |
| 4 | sound card + `rigctld` + receive-only Dire Wolf / ardopcf / FLDigi, with PTT physically disconnected | audio path, `Conflicts=` exclusivity, CAT read-only |
| 5 | the `radio-tx` approval kind, then the first attended transmit (Dire Wolf packet, Pat over ARDOP) | a signed, time-boxed transmit gate; identification per §97.119 |
| 6 | FLDigi + flmsg/flamp NBEMS forms for nets | the ICS-213 workflow; a receive-only XML-RPC net log |

## Open questions for the operator

1. **Callsign and SSIDs.** Which SSID for the iGate (`-10` is customary), for Winlink and for packet? Should the
   callsign live in the secrets file (as drafted) or in tracked config?
2. **The position beacon vs receiver-coordinate secrecy.** An iGate normally beacons its position publicly, but
   this box treats its receiver coordinates as protected (the leak scan's `--require-coords`). The options are:
   - no beacon (the draft);
   - a deliberately coarse position, using APRS position ambiguity;
   - an offset location.
3. **Hardware.** Which radio and interface (a Digirig is recommended), and which rig model for `rigctld`? Where
   does the HF antenna go relative to the planned Starlink mast?
4. **APRS retention.** How long are `local_aprs` positions kept, and at what precision?
5. **The Winlink inbox.** May any agent see message counts or subjects, or is it operator-only? May a message ever
   reach the vault, and only as an explicit operator action?
6. **EMCOMM roles.** The vertical serves ARES, CERT, SHARES and FEMA (operator 2026-11-30; composition spec §5).
   Still open: whether RACES is in scope too, and whether participants are accounts or an audience list, which
   decides the net-log audience.
7. **VARA.** Confirm it stays out until a native Linux build exists.

## Sources (checked 2026-11-27)

- **Dire Wolf:** [releases](https://github.com/wb2osz/direwolf/releases) · [1.8.1](https://github.com/wb2osz/direwolf/releases/tag/1.8.1)
- **Receive-only iGate images and the least-privilege RTL-SDR guide:** [bklofas/rtl-aprs-igate](https://github.com/bklofas/rtl-aprs-igate) · [w2bro/docker-direwolf](https://github.com/w2bro/docker-direwolf) · [Dire Wolf from RTL-SDR in Docker](https://www.burnclouds.net/blog/running-direwolf-from-rtl-sdr-in-docker/index.html)
- **Pat:** [releases](https://github.com/la5nta/pat/releases) · [Docker Hub](https://hub.docker.com/r/la5nta/pat) · [getpat.io](https://getpat.io/)
- **ardopcf:** [2.0.3.2.1](https://github.com/pflarue/ardop/releases/tag/2.0.3.2.1) · [users list](https://ardop.groups.io/g/users/topics)
- **VARA:** [Pi 5 guide](https://dl1gkk.com/winlink-raspberry-pi-5-vara-pat-ipad-guide/) · [OH8STN, 2026-11-10](https://oh8stn.org/blog/2026/11/10/vara-or-open-source-xara-what-do-you-think/)
- **FLDigi family:** [w1hkj.org](https://www.w1hkj.org/) · [man page (xvfb-run)](https://manpages.debian.org/testing/fldigi/fldigi.1.en.html) · [XML-RPC control](https://www.w1hkj.org/FldigiHelp/xmlrpc_control_page.html)
- **47 CFR:** [§97.119](https://www.law.cornell.edu/cfr/text/47/97.119) · [§97.113](https://www.law.cornell.edu/cfr/text/47/97.113)
