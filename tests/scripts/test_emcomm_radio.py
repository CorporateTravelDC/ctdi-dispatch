"""
tests/scripts/test_emcomm_radio.py

(operator 2026-11-27) The EMCOMM radio containers: APRS receive-only iGate, Dire Wolf, Pat (Winlink),
ardopcf, rigctld and FLDigi, built and installed, VARA excluded
(docs/deployment-profiles/compositions/EMCOMM-RADIO-CONTAINERS.md). What these tests hold:

  * pinned images (a digest on every remote image, a version tag on every local one, never :latest, no
    AutoUpdate), and every local image has its Containerfile, under the build policy's scan;
  * device access scoped to one path each (AddDevice), never --privileged, /dev/bus/usb or all of /dev/snd;
  * every unit that needs hardware or a secrets file is conditioned on it (inert without it, no restart loop);
  * RECEIVE-ONLY everywhere until the radio-tx approval kind exists: no playback node is passed to any unit, no
    PTT is configured anywhere, Dire Wolf/ardopcf have no audio output, rigctld runs PTT NONE, the FLDigi
    XML-RPC deny list covers the transmit methods, the iGate config has no TX, beacon or digipeat line;
  * KISS/AGW never published, publishes are tailnet-only on 8110-8112, no clash with host port 8000;
  * the sound-card modems conflict with each other;
  * secrets examples carry names and placeholders only, and emcomm-ctl.py never prints a value;
  * absent from every boot / stack / rollout script (the bring-up learns the enabled ones from
    scripts/stack-ready.py at boot), no [Install] section, and no dispatch quadlet joins the emcomm networks.
Offline; never touches /etc, podman, devices or the network.
"""
from __future__ import annotations

import importlib.util
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
EM = REPO / ".config/containers/systemd/emcomm-radio"
QUADLETS = REPO / ".config/containers/systemd"
UNITS = ["corporatetraveldc-aprs-igate", "corporatetraveldc-direwolf", "corporatetraveldc-pat",
         "corporatetraveldc-ardopcf", "corporatetraveldc-rigctld", "corporatetraveldc-fldigi"]
SOUNDCARD = ["corporatetraveldc-direwolf", "corporatetraveldc-ardopcf", "corporatetraveldc-fldigi"]
ON_DEMAND = {"corporatetraveldc-ardopcf", "corporatetraveldc-fldigi"}
LOCAL = {"localhost/ctdc-direwolf:1.8.1": "Containerfile.emcomm-direwolf",
         "localhost/ctdc-ardopcf:1.0.4.1.3": "Containerfile.emcomm-ardopcf",
         "localhost/ctdc-hamlib:trixie": "Containerfile.emcomm-hamlib",
         "localhost/ctdc-fldigi:4.2.13": "Containerfile.emcomm-fldigi"}
TAILNET = "100.x.x.x"


def active(path: Path) -> list[str]:
    return [l.strip() for l in path.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]


def keys(path: Path, key: str) -> list[str]:
    return [l.split("=", 1)[1] for l in active(path) if l.startswith(key + "=")]


def q(unit: str) -> Path:
    return EM / f"{unit}.container"


def test_the_emcomm_set_is_exactly_these_files_and_no_vara():
    names = sorted(p.name for p in EM.iterdir())
    assert names == sorted([f"{u}.container" for u in UNITS] + ["emcomm-radio.network", "emcomm-egress.network"])
    for p in list(EM.iterdir()) + [REPO / f for f in LOCAL.values()]:
        assert "vara" not in "\n".join(active(p)).lower(), p.name


@pytest.mark.parametrize("unit", UNITS)
def test_images_are_pinned(unit):
    (image,) = keys(q(unit), "Image")
    assert not keys(q(unit), "AutoUpdate")
    assert ":latest" not in image and not image.endswith(":")
    if image.startswith("localhost/"):
        assert image in LOCAL, image
        assert (REPO / LOCAL[image]).is_file()
    else:
        assert re.fullmatch(r"docker\.io/[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", image), image


def test_every_local_image_is_built_under_the_build_policy():
    policy = (REPO / "build/policy.toml").read_text()
    assert '"Containerfile*"' in policy, "Containerfile.emcomm-* are scanned by the downloads/base-image checks"
    for cf in LOCAL.values():
        text = (REPO / cf).read_text()
        for ln in text.splitlines():
            if ln.startswith("FROM "):
                assert "@sha256:" in ln and ln.split()[1].startswith("docker.io/"), ln
            if ln.startswith("ADD ") and "http" in ln:
                assert "--checksum=sha256:" in ln, ln
        assert "curl" not in text and "wget" not in text, cf


@pytest.mark.parametrize("unit", UNITS)
def test_device_access_is_one_path_each(unit):
    lines = active(q(unit))
    text = "\n".join(lines)
    assert "--privileged" not in text and "Privileged" not in text
    assert "/dev/bus/usb" not in text
    for dev in keys(q(unit), "AddDevice"):
        host, _, ctr = dev.partition(":")
        assert host == ctr and host.startswith("/dev/") and host not in ("/dev/snd", "/dev/snd/"), dev
    assert keys(q(unit), "NoNewPrivileges") == ["true"]
    assert keys(q(unit), "DropCapability") == ["ALL"]
    assert keys(q(unit), "Slice") == ["production.slice"]
    assert re.fullmatch(r"\d+m", keys(q(unit), "Memory")[0]) and keys(q(unit), "CPUQuota")
    assert keys(q(unit), "ContainerName") == [unit]


@pytest.mark.parametrize("unit", UNITS)
def test_hardware_and_secrets_are_conditions(unit):
    conds = keys(q(unit), "ConditionPathExists")
    for dev in keys(q(unit), "AddDevice"):
        assert dev.split(":")[0] in conds, f"{unit}: {dev} passed without a condition on it"
    if keys(q(unit), "ExecStartPre"):
        assert any(c.startswith("/etc/corporatetraveldc/") and c.endswith("-secrets.env") for c in conds), unit
    assert conds, f"{unit} must be inert without its hardware or secrets"


def test_install_sections_match_the_operator_decision():
    # 2027-01-02 (operator: databases first, safeties green; the radio units join the bring-up "if they are
    # enabled"): no radio unit starts itself. stack-boot-ctl.sh starts the boot set at its end when every
    # ConditionPathExists= path exists (scripts/stack-ready.py RADIO_AT_BOOT); ardopcf and fldigi stay on demand.
    for unit in UNITS:
        assert "[Install]" not in active(q(unit)), unit
    spec = importlib.util.spec_from_file_location("stack_ready", REPO / "scripts/stack-ready.py")
    sr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sr)
    assert set(sr.RADIO_AT_BOOT) == set(UNITS) - ON_DEMAND


def test_receive_only_no_playback_node_and_no_ptt_anywhere():
    for unit in UNITS:
        for dev in keys(q(unit), "AddDevice"):
            assert not re.search(r"/dev/snd/pcmC\d+D\d+p", dev), f"{unit}: a playback node is a TX path"
            assert "hidraw" not in dev, f"{unit}: the CM108 PTT GPIO is a TX path"
    for p in (REPO / "config/emcomm").iterdir():
        for l in active(p) if p.suffix in (".conf",) else []:
            assert not l.upper().startswith(("PTT", "TXDELAY", "PBEACON", "IBEACON", "CBEACON", "DIGIPEAT", "IGTXVIA", "IGTXLIMIT")), f"{p.name}: {l}"
    igate = active(REPO / "config/emcomm/direwolf-igate.conf")
    assert "ADEVICE stdin null" in igate and "KISSPORT 0" in igate and "AGWPORT 0" in igate
    radio = active(REPO / "config/emcomm/direwolf-radio.conf")
    assert any(l.startswith("ADEVICE ") and l.endswith(" null") for l in radio), "no audio output device"
    assert keys(q("corporatetraveldc-ardopcf"), "Exec")[0].split()[-1] == "null", "ardopcf playback is null"
    rig = keys(q("corporatetraveldc-rigctld"), "Exec")[0]
    assert "--ptt-type=NONE" in rig
    assert '"ptt_ctrl": true' not in (REPO / "config/emcomm/pat-config.json").read_text()


def test_fldigi_xmlrpc_deny_list_covers_transmit():
    run = (REPO / "config/emcomm/fldigi-run.sh").read_text()
    m = re.search(r"XMLRPC_DENY='([^']+)'", run)
    assert m and '--xmlrpc-deny "$XMLRPC_DENY"' in run
    deny = re.compile(m.group(1))
    # 2026-12-03: every method in fldigi 4.2.13's table (src/network/xmlrpc.cxx) that transmits, queues text for
    # the transmitter, or opens another path to it (ARQ / KISS)
    for method in ("main.tx", "main.tune", "main.run_macro", "main.toggle_tx", "main.rx_tx", "main.set_txid",
                   "main.toggle_txid", "main.flmsg_transfer", "text.add_tx", "text.add_tx_bytes", "text.add_tx_queu",
                   "text.clear_tx", "navtex.send_message", "wefax.send_file", "wefax.set_tx_abort_flag",
                   "flmsg.transfer", "io.enable_arq", "io.enable_kiss", "io.in_use", "rig.set_frequency"):
        assert deny.match(method), method
    for method in ("main.get_status", "rx.get_data", "text.get_rx", "rxtx.get_data", "main.abort", "main.get_rsid",
                   "navtex.get_message", "wefax.get_received_file", "flmsg.get_data", "main.get_trx_state"):
        assert not deny.match(method), method
    assert "-localhost" in run, "x11vnc only on loopback; noVNC is the published path"


def test_networks_and_publishes():
    assert "Internal=true" in active(EM / "emcomm-radio.network")
    assert "Internal=true" not in active(EM / "emcomm-egress.network")
    published = {}
    for unit in UNITS:
        nets = keys(q(unit), "Network")
        assert set(nets) <= {"emcomm-radio.network", "emcomm-egress.network"}, unit
        if unit in SOUNDCARD or unit == "corporatetraveldc-rigctld":
            assert "emcomm-egress.network" not in nets, f"{unit} drives the radio: no route off the box"
        for p in keys(q(unit), "PublishPort"):
            host, port, ctr = p.split(":")
            assert host == TAILNET, p
            published[unit] = port
    assert published == {"corporatetraveldc-pat": "8110", "corporatetraveldc-fldigi": "8111"}
    for unit in UNITS:
        for p in keys(q(unit), "PublishPort"):
            assert p.split(":")[1] not in ("8000", "8001"), "KISS/AGW are never published; 8000 is the API"


def test_sound_card_modems_conflict():
    for unit in SOUNDCARD:
        conflicts = " ".join(keys(q(unit), "Conflicts")).split()
        assert sorted(conflicts) == sorted(f"{u}.service" for u in SOUNDCARD if u != unit), unit


def test_no_dispatch_quadlet_joins_or_names_emcomm():
    for p in sorted(QUADLETS.glob("*.container")):
        text = p.read_text()
        assert "emcomm" not in text, p.name


def test_absent_from_boot_stack_rollout_and_lockdown_scripts():
    for rel in ("scripts/stack-boot-ctl.sh", "scripts/serialized-rollout.sh", "scripts/stack-refresh.sh",
                "scripts/restart-stack.sh", "scripts/watchdog.sh"):
        p = REPO / rel
        if p.exists():
            text = p.read_text()
            for unit in UNITS:
                assert unit not in text, f"{rel} names {unit}"


@pytest.mark.parametrize("svc", ["aprs-igate", "winlink", "fldigi"])
def test_secrets_examples_are_names_and_placeholders(svc):
    ex = REPO / f"config/{svc}-secrets.env.example"
    vals = [l.split("=", 1) for l in active(ex)]
    assert vals and all(v == "CHANGE_ME" for _, v in vals), svc


def _ctl():
    spec = importlib.util.spec_from_file_location("emcomm_ctl", REPO / "scripts/emcomm/emcomm-ctl.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_aprs_passcode_hash_and_callsign_rules():
    ctl = _ctl()
    # The published algorithm on a synthetic call (no real callsign in the tree): stable and SSID-insensitive.
    assert ctl.aprs_passcode("ZZ9ZZZ") == ctl.aprs_passcode("ZZ9ZZZ-10")
    assert 0 <= ctl.aprs_passcode("ZZ9ZZZ") <= 0x7FFF
    assert ctl.CALLSIGN_RE.match("ZZ9ZZZ") and not ctl.CALLSIGN_RE.match("ZZ9ZZZ-10")
    assert ctl.LOCATOR_RE.match("FM18") and not ctl.LOCATOR_RE.match("FM18lv"), "6-character locators are refused"


def _run(tmp_path, *args, env=None):
    e = dict(os.environ, EMCOMM_SECRETS_DIR=str(tmp_path / "etc"), EMCOMM_RUNTIME_DIR=str(tmp_path / "run"), **(env or {}))
    return subprocess.run([sys.executable, str(REPO / "scripts/emcomm/emcomm-ctl.py"), *args],
                          capture_output=True, text=True, env=e, timeout=30)


def _secrets(tmp_path, name, body, mode=0o600):
    d = tmp_path / "etc"
    d.mkdir(exist_ok=True)
    p = d / name
    p.write_text(body)
    os.chmod(p, mode)
    return p


def test_render_writes_0600_and_never_prints_values(tmp_path):
    ctl = _ctl()
    call, pw = "ZZ9ZZZ", "s3cr3t-winlink-pw"
    _secrets(tmp_path, "winlink-secrets.env", f"WINLINK_CALLSIGN={call}\nWINLINK_PASSWORD={pw}\nWINLINK_LOCATOR=FM18\n")
    _secrets(tmp_path, "aprs-igate-secrets.env", f"APRSIS_CALLSIGN={call}\nAPRSIS_PASSCODE={ctl.aprs_passcode(call)}\n")
    _secrets(tmp_path, "fldigi-secrets.env", "FLDIGI_VNC_PASSWORD=abcd1234\n")
    for unit in ("pat", "aprs-igate", "direwolf", "fldigi"):
        r = _run(tmp_path, "render", unit)
        assert r.returncode == 0, r.stdout + r.stderr
        assert pw not in r.stdout + r.stderr and call not in r.stdout + r.stderr
    pat = tmp_path / "run/pat/config.json"
    assert stat.S_IMODE(pat.stat().st_mode) == 0o600 and stat.S_IMODE((tmp_path / "run/pat").stat().st_mode) == 0o700
    assert f'"mycall": "{call}"' in pat.read_text() and pw in pat.read_text()
    ig = (tmp_path / "run/aprs-igate/direwolf.conf").read_text()
    assert f"IGLOGIN {call}-10 " in ig and "CALLSIGN" not in "\n".join(active(tmp_path / "run/aprs-igate/direwolf.conf"))
    r = _run(tmp_path, "check")
    assert r.returncode == 0 and pw not in r.stdout, r.stdout


def test_check_refuses_a_wrong_passcode_a_bad_mode_and_quotes(tmp_path):
    _secrets(tmp_path, "winlink-secrets.env", 'WINLINK_CALLSIGN=ZZ9ZZZ\nWINLINK_PASSWORD="quoted"\n')
    _secrets(tmp_path, "aprs-igate-secrets.env", "APRSIS_CALLSIGN=ZZ9ZZZ\nAPRSIS_PASSCODE=1\n")
    _secrets(tmp_path, "fldigi-secrets.env", "FLDIGI_VNC_PASSWORD=abcd1234\n", mode=0o644)
    r = _run(tmp_path, "check")
    assert r.returncode == 1
    assert "quoted" in r.stdout and "does not match the callsign" in r.stdout and "mode" in r.stdout
    assert "abcd1234" not in r.stdout
    assert _run(tmp_path, "render", "aprs-igate").returncode == 1


def test_render_refuses_without_the_secrets_file(tmp_path):
    r = _run(tmp_path, "render", "pat")
    assert r.returncode == 1 and "missing" in r.stderr
    assert not (tmp_path / "run/pat/config.json").exists()


def test_fldigi_build_includes_pthread_header():
    # 2026-12-05: flmsg 4.0.24 / flamp 2.2.14 use pthread_create in widgets/font_browser.cxx without #include
    # <pthread.h>; GCC 14's libstdc++ no longer pulls it in, so the image build failed at flmsg. Keep the force-include.
    cf = (REPO / "Containerfile.emcomm-fldigi").read_text()
    assert "-include pthread.h" in cf
    assert "CXXFLAGS=" in cf and "./configure" in cf
