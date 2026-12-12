#!/usr/bin/env python3
"""scripts/build/apt-snapshot-guard.py -- watch the Debian snapshot pin's expiry and prepare the next
pin before it lapses (2026-11-18, operator).

Why: every local image pins `ARG APT_SNAPSHOT=...` (docs/REPRODUCIBLE_BUILDS.md). The suites that
carry a Valid-Until (trixie-updates, trixie-security) expire about 7 days after the snapshot. On
2026-10-21 and again on 2026-11-18 an expired pin stopped a rollout mid-way (11-18: at
ingest-notam, every later unit not restarted). relay-preflight.sh check 4 catches an old pin, but
only when a relay calls it.

What it does (it PREPARES and ALERTS; it never signs, commits or pushes -- the operator does):
  run (timer, hourly since 2026-12-06; outside the 48 h window it reuses a verified check of the same
  pin for QUIET_RECHECK_HOURS (6), so the network load is what the 6-hourly timer had)
    1. read the pin from the Containerfiles; fetch each suite's InRelease at that snapshot from
       snapshot.debian.org; earliest Valid-Until = the pin's expiry. State JSON in STATE_DIR.
    2. expiry within PREFETCH_HOURS (48): pick a candidate snapshot (now, to the hour), check each
       suite is signed by the Debian archive keyring (gpgv) and valid for MIN_VALID_DAYS (5), then in
       a disposable clone of the checkout move the pin with pin-base-images.py and drop a
       hash-pinned patch + a ready relay in /srv/ctdc-handoff/aptsnap-<candidate>-from-<user>/.
       Every later run (hourly) looks again and REPLACES the prepared relay when a newer snapshot
       stays valid REFRESH_GAIN_HOURS (3) longer, or when the prepared patch no longer applies to
       HEAD. Why (2026-12-06): Debian signs each Release for exactly 7 days, but trixie-security is
       re-signed irregularly (gaps up to ~11 h) and snapshot.debian.org imports lag hours, so a
       single pick at one instant gave a pin with 6 days left (12-06 00:19Z: valid to 12-12 02:11Z,
       while the 12-05 20:36Z import, usable hours later, ran to 12-12 15:23Z).
    3. alerts, once each: priority 3 at WARN_HOURS (48, naming the relay if one is ready);
       priority 4 at APPLY_HOURS (24: the repin is due, every relay runner applies it first) and
       again at 12 h; priority 5 at URGENT_HOURS (6) and once expired. A candidate that fails a
       check drops nothing; the failure alerts only once the repin is due (24 h), before that it is
       logged and retried hourly.
    Network failure: the state says "unverified" and the last known expiry (same pin) still drives
    the thresholds; nothing is blocked.
  --check-rollout   exit 2 when the pin's expiry is past or within ROLLOUT_REFUSE_HOURS (2); prints
                    the prepared relay. Unverifiable (network down, no cache) -> warning, exit 0.
                    Also notes a due repin and a guard timer that has not run for STALE_TIMER_HOURS.
  --pending         for relay runners: when the pin has APPLY_HOURS (24) or less, refresh the prepared
                    relay and print its path (exit 0); not due -> exit 1; due but nothing could be
                    prepared -> exit 3 (reason on stderr). Prints nothing else on stdout.
  --freshest        print the freshest prepared relay for the current pin, refreshing first, whatever
                    the time left (exit 0), or exit 1 with the reason on stderr. A prepared relay
                    calls this before it applies anything and hands over to a fresher one.
  --status          print the state.

Test seams (all optional): APT_GUARD_NOW (epoch), APT_GUARD_FIXTURES (dir: <snapshot>/<suite>.InRelease
instead of the network), APT_GUARD_GPGV (path, or "skip"), APT_GUARD_KEYRING, APT_GUARD_NTFY_LOG
(append alerts to this file instead of sending), APT_GUARD_REPO, APT_GUARD_STATE_DIR,
APT_GUARD_DROP_DIR, APT_GUARD_PODMAN ("skip").
ASCII output only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("APT_GUARD_REPO") or HERE.parent.parent)
STATE_DIR = Path(os.environ.get("APT_GUARD_STATE_DIR", "/var/lib/corporatetraveldc/apt-snapshot-guard"))
DROP_DIR = Path(os.environ.get("APT_GUARD_DROP_DIR", "/srv/ctdc-handoff"))
ENV_FILE = Path("/etc/corporatetraveldc/dispatch.env")
SECRETS_FILE = Path("/etc/corporatetraveldc/dispatch-secrets.env")
SNAPSHOT_BASE = "https://snapshot.debian.org"
# (archive, suite): the suites the images' apt-get update reads (trixie base image)
SUITES = [("debian", "trixie"), ("debian", "trixie-updates"), ("debian-security", "trixie-security")]
PIN_RE = re.compile(r"^ARG APT_SNAPSHOT=(\d{8}T\d{6}Z)$", re.M)
FROM_RE = re.compile(r"^FROM (docker\.io/library/python:[^@\s]+@sha256:[0-9a-f]{64})", re.M)
DEFAULT_KEYRINGS = [Path("/usr/share/keyrings/debian-archive-keyring.gpg")]


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


WARN_HOURS = env_int("APT_GUARD_WARN_HOURS", 48)
PREFETCH_HOURS = env_int("APT_GUARD_PREFETCH_HOURS", 48)
APPLY_HOURS = env_int("APT_GUARD_APPLY_HOURS", 24)
SECOND_HOURS = env_int("APT_GUARD_SECOND_HOURS", 12)
URGENT_HOURS = env_int("APT_GUARD_URGENT_HOURS", 6)
REFUSE_HOURS = env_int("APT_GUARD_ROLLOUT_REFUSE_HOURS", 2)
MIN_VALID_DAYS = env_int("APT_GUARD_MIN_VALID_DAYS", 5)
REFRESH_GAIN_HOURS = env_int("APT_GUARD_REFRESH_GAIN_HOURS", 3)
QUIET_RECHECK_HOURS = env_int("APT_GUARD_QUIET_RECHECK_HOURS", 6)
STALE_TIMER_HOURS = env_int("APT_GUARD_STALE_TIMER_HOURS", 12)


def now_epoch() -> int:
    v = os.environ.get("APT_GUARD_NOW")
    return int(v) if v else int(dt.datetime.now(dt.timezone.utc).timestamp())


def iso(epoch: int | None) -> str | None:
    if epoch is None:
        return None
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


LOG_TO_STDERR = False   # --pending/--freshest keep stdout for the relay path alone


def log(msg: str) -> None:
    line = f"[{dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}] {msg}"
    print(line, file=sys.stderr if LOG_TO_STDERR else sys.stdout)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(STATE_DIR / "guard.log", "a") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


# --- pins ----------------------------------------------------------------------------------------
def containerfiles(repo: Path) -> list[Path]:
    return sorted(p for p in repo.glob("Containerfile*") if p.is_file())


def current_pins(repo: Path) -> dict[str, str]:
    out = {}
    for cf in containerfiles(repo):
        m = PIN_RE.search(cf.read_text())
        if m:
            out[cf.name] = m.group(1)
    return out


# --- fetch + parse -------------------------------------------------------------------------------
class FetchError(Exception):
    pass


def fetch_inrelease(snapshot: str, archive: str, suite: str) -> str:
    fx = os.environ.get("APT_GUARD_FIXTURES")
    if fx:
        p = Path(fx) / snapshot / f"{suite}.InRelease"
        if not p.is_file():
            raise FetchError(f"{suite}: no fixture")
        return p.read_text()
    url = f"{SNAPSHOT_BASE}/archive/{archive}/{snapshot}/dists/{suite}/InRelease"
    try:
        with urllib.request.urlopen(url, timeout=30) as r:  # noqa: S310 (fixed https host)
            return r.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise FetchError(f"{suite}: {type(exc).__name__}") from None


def header_epoch(text: str, field: str) -> int | None:
    m = re.search(rf"^{field}: (.+)$", text, re.M)
    if not m:
        return None
    try:
        return int(email.utils.parsedate_to_datetime(m.group(1).strip()).timestamp())
    except (TypeError, ValueError):
        return None


def keyring() -> Path | None:
    k = os.environ.get("APT_GUARD_KEYRING")
    if k:
        return Path(k) if Path(k).is_file() else None
    for p in DEFAULT_KEYRINGS + [STATE_DIR / "debian-archive-keyring.gpg"]:
        if p.is_file():
            return p
    return extract_keyring()


def extract_keyring() -> Path | None:
    """Copy debian-archive-keyring.gpg out of the pinned (digest-verified) base image, if it is
    already in local storage. Never pulls."""
    if os.environ.get("APT_GUARD_PODMAN") == "skip" or not shutil.which("podman"):
        return None
    ref = None
    for cf in containerfiles(REPO):
        m = FROM_RE.search(cf.read_text())
        if m:
            ref = m.group(1)
            break
    if not ref:
        return None
    try:
        if subprocess.run(["podman", "image", "exists", ref], capture_output=True, timeout=30).returncode != 0:
            return None
        r = subprocess.run(["podman", "run", "--rm", "--network=none", "--entrypoint", "cat", ref,
                            "/usr/share/keyrings/debian-archive-keyring.gpg"], capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not r.stdout:
        return None
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    dest = STATE_DIR / "debian-archive-keyring.gpg"
    dest.write_bytes(r.stdout)
    log(f"keyring: extracted debian-archive-keyring.gpg from the pinned base image ({ref.split('@')[0]})")
    return dest


def check_signature(text: str) -> str:
    gpgv = os.environ.get("APT_GUARD_GPGV") or shutil.which("gpgv")
    if not gpgv or gpgv == "skip":
        return "not-checked"
    kr = keyring()
    if kr is None:
        return "not-checked"
    with tempfile.NamedTemporaryFile("w", suffix=".InRelease", delete=False) as fh:
        fh.write(text)
        tmp = fh.name
    try:
        r = subprocess.run([gpgv, "--keyring", str(kr), tmp], capture_output=True, timeout=60)
        return "verified" if r.returncode == 0 else "failed"
    except (OSError, subprocess.SubprocessError):
        return "failed"
    finally:
        os.unlink(tmp)


def inspect_snapshot(snapshot: str, verify_sig: bool) -> dict:
    """Earliest Valid-Until across the suites, per-suite detail; raises FetchError."""
    suites = {}
    earliest = None
    for archive, suite in SUITES:
        text = fetch_inrelease(snapshot, archive, suite)
        vu = header_epoch(text, "Valid-Until")
        d = {"date": iso(header_epoch(text, "Date")), "valid_until": iso(vu)}
        if verify_sig:
            d["signature"] = check_signature(text)
        suites[suite] = d
        if vu is not None and (earliest is None or vu < earliest):
            earliest = vu
    return {"snapshot": snapshot, "expiry": earliest, "suites": suites}


# --- state + alerts ------------------------------------------------------------------------------
def load_state() -> dict:
    try:
        return json.loads((STATE_DIR / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(st: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_DIR / "state.json.new"
    tmp.write_text(json.dumps(st, indent=2, sort_keys=True) + "\n")
    tmp.replace(STATE_DIR / "state.json")


def read_env_var(name: str, path: Path) -> str:
    try:
        for line in path.read_text().splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1]
    except OSError:
        pass
    return ""


HOT_TOPIC = "hot-alerts"
PUSHOVER_API = "https://api.pushover.net/1/messages.json"


def _post_ntfy(base: str, topic: str, token: str, title: str, msg: str, priority: int) -> bool:
    req = urllib.request.Request(f"{base}/{topic}", data=msg.encode(), method="POST",
                                 headers={"Title": title, "Priority": str(priority), "Tags": "package,rotating_light"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        urllib.request.urlopen(req, timeout=5).close()  # noqa: S310 (operator's own ntfy)
        return True
    except (urllib.error.URLError, OSError):
        return False


def _post_pushover(title: str, msg: str) -> bool:
    """Pushover Emergency (priority 2: repeats until acknowledged); within Pushover's 250/1024 limits."""
    tok = read_env_var("PUSHOVER_TOKEN", SECRETS_FILE)
    user = read_env_var("PUSHOVER_USER_KEY", SECRETS_FILE)
    if not (tok and user):
        return False
    data = urllib.parse.urlencode({"token": tok, "user": user, "title": title[:250], "message": msg[:1024],
                                   "priority": 2, "retry": 60, "expire": 3600, "sound": "siren"}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(PUSHOVER_API, data=data, method="POST"), timeout=10).close()  # noqa: S310
        return True
    except (urllib.error.URLError, OSError):
        return False


def alert(st: dict, key: str, title: str, msg: str, priority: int, loud: bool = False) -> None:
    """2026-12-12 (operator, after the 12-12 15:23Z expiry stopped a rollout): `loud` alerts (6 h or less left,
    or expired) repeat every run instead of once, go to hot-alerts as well as the ops topic, and fire a Pushover
    Emergency. The once-per-stage alerts on ops-health alone went unnoticed for 48 h."""
    sent = st.setdefault("alerts_sent", [])
    if key in sent:
        return
    sent.append(key)
    del sent[:-40]
    base = read_env_var("NTFY_BASE_URL", ENV_FILE) or "http://127.0.0.1:2586"
    topic = read_env_var("NTFY_OPS_TOPIC", ENV_FILE) or "ops-health"
    topics = [topic] + ([HOT_TOPIC] if loud and HOT_TOPIC != topic else [])
    sink = os.environ.get("APT_GUARD_NTFY_LOG")
    if sink:
        with open(sink, "a") as fh:
            fh.write(json.dumps({"key": key, "title": title, "priority": priority, "msg": msg,
                                 "topics": topics, "pushover": loud}) + "\n")
        log(f"alert ({priority}) {title}")
        return
    token = read_env_var("NTFY_TOKEN", SECRETS_FILE).split(":", 1)[0]
    ok = [t for t in topics if _post_ntfy(base, t, token, title, msg, priority)]
    po = _post_pushover(title, msg) if loud else None
    if ok:
        log(f"alert ({priority}) {title} -> {','.join(ok)}" + ("" if po is None else f"; pushover {'sent' if po else 'FAILED'}"))
    else:
        log(f"warn: ntfy send failed (token_set={'yes' if token else 'no'})"
            + ("" if po is None else f"; pushover {'sent' if po else 'FAILED'}"))


# --- prefetch ------------------------------------------------------------------------------------
def candidate_snapshot(now: int) -> str:
    t = dt.datetime.fromtimestamp(now, dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    return t.strftime("%Y%m%dT%H%M%SZ")


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", "-c", "safe.directory=*", *args], cwd=cwd, check=True,
                          capture_output=True, text=True, timeout=300).stdout


def parse_iso(text: str | None) -> int | None:
    try:
        return int(dt.datetime.strptime(text, "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc).timestamp())
    except (TypeError, ValueError):
        return None


def patch_applies(patch: Path) -> bool:
    """The prepared patch still applies to the checkout's HEAD. Judged on a scratch index, so the
    working tree and the real index are never touched."""
    fd, idx = tempfile.mkstemp(prefix="aptsnap-index-")
    os.close(fd)
    os.unlink(idx)
    env = dict(os.environ, GIT_INDEX_FILE=idx)
    try:
        for args in (["read-tree", "HEAD"], ["apply", "--cached", "--check", str(patch)]):
            r = subprocess.run(["git", "-c", "safe.directory=*", *args], cwd=REPO, env=env,
                               capture_output=True, timeout=120)
            if r.returncode != 0:
                return False
        return True
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        try:
            os.unlink(idx)
        except OSError:
            pass


def usable_prepared(done: dict | None) -> bool:
    """A prepared relay is reused only while its files are intact and its patch applies to HEAD."""
    if not done:
        return False
    relay, patch = Path(done.get("relay", "")), Path(done.get("relay", "")).parent / f"aptsnap-{done.get('candidate')}.patch"
    if not (relay.is_file() and patch.is_file()):
        return False
    if hashlib.sha256(patch.read_bytes()).hexdigest() != done.get("patch_sha256"):
        return False
    return patch_applies(patch)


def prepare(st: dict, pin: str, pin_expiry: int, now: int) -> tuple[str | None, str]:
    """Returns (relay path or None, reason). Keeps the prepared relay unless a newer snapshot stays
    valid REFRESH_GAIN_HOURS longer, or the prepared one no longer applies."""
    done = st.get("prepared", {}).get(pin)
    usable = usable_prepared(done)
    cand = candidate_snapshot(now)
    if usable:
        done_expiry = done.get("candidate_expiry_epoch") or parse_iso(done.get("candidate_expiry")) or 0
        kept = f"already prepared ({done['candidate']}, valid to {done.get('candidate_expiry')})"
        if cand <= done["candidate"]:
            return done["relay"], kept
    elif done:
        log(f"prefetch: the prepared {done.get('candidate')} no longer applies to HEAD (or its files changed); re-preparing")
    if cand <= pin:
        return None, f"candidate {cand} is not newer than the pin"

    def refuse(reason: str) -> tuple[str | None, str]:
        return (done["relay"], f"{kept}; {reason}") if usable else (None, reason)

    try:
        info = inspect_snapshot(cand, verify_sig=True)
    except FetchError as exc:
        return refuse(f"candidate {cand} not fetchable ({exc})")
    bad = [s for s, d in info["suites"].items() if d.get("signature") == "failed"]
    if bad:
        return refuse(f"candidate {cand}: signature FAILED for {', '.join(bad)}")
    if info["expiry"] is None or info["expiry"] < now + MIN_VALID_DAYS * 86400:
        return refuse(f"candidate {cand}: valid only to {iso(info['expiry'])} (< {MIN_VALID_DAYS} days)")
    if info["expiry"] <= pin_expiry:
        return refuse(f"candidate {cand}: valid to {iso(info['expiry'])}, no later than the pin "
                      "(Debian has not published newer Release files yet)")
    gain = None
    if usable:
        gain = (info["expiry"] - done_expiry) / 3600
        if gain < REFRESH_GAIN_HOURS:
            return refuse(f"candidate {cand} would gain {gain:.1f} h (< {REFRESH_GAIN_HOURS} h); kept")
    sig = sorted({d.get("signature", "not-checked") for d in info["suites"].values()})
    work = STATE_DIR / "work"
    shutil.rmtree(work, ignore_errors=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        git("clone", "-q", "--no-hardlinks", str(REPO), str(work), cwd=STATE_DIR)
        base = git("rev-parse", "HEAD", cwd=work).strip()
        subprocess.run([sys.executable, str(work / "scripts/build/pin-base-images.py"), "--apt-snapshot", cand],
                       cwd=work, check=True, capture_output=True, text=True, timeout=120)
        diff = git("diff", cwd=work)
    except (subprocess.SubprocessError, OSError) as exc:
        shutil.rmtree(work, ignore_errors=True)
        return None, f"candidate {cand}: preparing the patch failed ({type(exc).__name__})"
    changed = [ln for ln in diff.splitlines() if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]
    stray = [ln for ln in changed if not re.match(r"^[-+]ARG APT_SNAPSHOT=\d{8}T\d{6}Z$", ln)]
    count = sum(1 for ln in changed if ln == f"+ARG APT_SNAPSHOT={cand}")
    if stray or count == 0:
        shutil.rmtree(work, ignore_errors=True)
        return None, f"candidate {cand}: the pin tool changed more than APT_SNAPSHOT lines ({len(stray)})"
    user = os.environ.get("USER") or "corporatetraveldc"
    out = DROP_DIR / f"aptsnap-{cand}-from-{user}"
    out.mkdir(parents=True, exist_ok=True)
    patch = out / f"aptsnap-{cand}.patch"
    patch.write_text(diff)
    sha = hashlib.sha256(patch.read_bytes()).hexdigest()
    tpl = (HERE / "aptsnap-relay.template").read_text()
    relay_text = (tpl.replace("@@GENERATED@@", iso(now)).replace("@@OLD@@", pin).replace("@@NEW@@", cand)
                  .replace("@@OLD_EXPIRY@@", iso(pin_expiry) or "unknown")
                  .replace("@@NEW_EXPIRY@@", iso(info["expiry"])).replace("@@BASE@@", base)
                  .replace("@@PATCH@@", str(patch)).replace("@@SHA@@", sha).replace("@@COUNT@@", str(count))
                  .replace("@@SIGNATURE@@", "/".join(sig)))
    relay = out / "aptsnap.relay"
    relay_text = relay_text.replace("@@RELAY@@", str(relay))
    relay.write_text(relay_text)
    for p in (patch, relay):
        p.chmod(0o644)
    shutil.rmtree(work, ignore_errors=True)
    st.setdefault("prepared", {})[pin] = {"candidate": cand, "relay": str(relay), "patch_sha256": sha,
                                          "base": base, "candidate_expiry": iso(info["expiry"]),
                                          "candidate_expiry_epoch": info["expiry"],
                                          "signature": "/".join(sig), "prepared_at": iso(now),
                                          "replaces": done.get("candidate") if done else None}
    st["prepared"] = {k: v for k, v in st["prepared"].items() if k >= pin}   # drop entries for older pins
    note = (f", replacing {done['candidate']} (+{gain:.1f} h)" if gain is not None
            else (f", replacing {done.get('candidate')} (no longer applied)" if done else ""))
    return str(relay), f"prepared {cand} (valid to {iso(info['expiry'])}, signature {'/'.join(sig)}){note}"


# --- modes ---------------------------------------------------------------------------------------
def evaluate(st: dict, now: int) -> tuple[str | None, int | None, str]:
    pins = current_pins(REPO)
    values = sorted(set(pins.values()))
    if not values:
        return None, None, "no-pin"
    pin = values[0]                      # the oldest pin governs
    try:
        info = inspect_snapshot(pin, verify_sig=False)
        st.update({"pin": pin, "expiry": iso(info["expiry"]), "expiry_epoch": info["expiry"],
                   "suites": info["suites"], "verified": True, "checked_at": iso(now), "checked_epoch": now})
        st.pop("fetch_error", None)
        return pin, info["expiry"], "verified"
    except FetchError as exc:
        cached = st.get("expiry_epoch") if st.get("pin") == pin else None
        st.update({"pin": pin, "verified": False, "checked_at": iso(now), "fetch_error": str(exc)})
        if cached is None:
            st.pop("expiry_epoch", None)
            st["expiry"] = None
        return pin, cached, "unverified"


def level_for(left_h: float) -> tuple[str | None, int]:
    if left_h <= 0:
        return "expired", 5
    if left_h <= URGENT_HOURS:
        return "urgent", 5
    if left_h <= SECOND_HOURS:
        return "due12", 4
    if left_h <= APPLY_HOURS:
        return "due", 4
    if left_h <= WARN_HOURS:
        return "warn", 3
    return None, 0


def run() -> int:
    now = now_epoch()
    st = load_state()
    prev_check = st.get("checked_epoch")
    st["last_run"], st["last_run_epoch"] = iso(now), now
    values = sorted(set(current_pins(REPO).values()))
    if (values and st.get("pin") == values[0] and st.get("verified") and st.get("expiry_epoch")
            and prev_check and now - prev_check < QUIET_RECHECK_HOURS * 3600
            and st["expiry_epoch"] - now > PREFETCH_HOURS * 3600):
        save_state(st)                   # quiet hour: the last verified check of this pin still stands
        return 0
    pin, expiry, how = evaluate(st, now)
    if pin is None:
        log("no ARG APT_SNAPSHOT found in the Containerfiles")
        save_state(st)
        return 1
    if expiry is None:
        log(f"pin {pin}: expiry unknown ({how}); nothing decided")
        save_state(st)
        return 0
    left_h = (expiry - now) / 3600
    log(f"pin {pin}: earliest Valid-Until {iso(expiry)} ({left_h:.1f} h left, {how})")
    relay = None
    if left_h <= PREFETCH_HOURS:
        relay, reason = prepare(st, pin, expiry, now)
        log(f"prefetch: {reason}")
        st["prefetch_result"] = reason
        if relay is None and left_h <= APPLY_HOURS:
            alert(st, f"{pin}:prefetch-failed:{reason}", "Debian snapshot: next pin NOT prepared",
                  f"Pin {pin} expires {iso(expiry)}. Preparing the next pin failed: {reason}. "
                  "Run pin-base-images.py --apt-snapshot now by hand before the next rollout.", 4)
    level, prio = level_for(left_h)
    if level == "warn":
        alert(st, f"{pin}:warn", "Debian snapshot pin expires within 48 h",
              f"Pin {pin} expires {iso(expiry)}. "
              + (f"Next pin prepared (refreshed hourly while Debian publishes fresher ones): bash {relay}. "
                 if relay else "The next pin is being prepared hourly. ")
              + f"Relay runners apply it first once {APPLY_HOURS} h or less remain.", prio)
    elif level:
        when = "has EXPIRED" if level == "expired" else f"expires {iso(expiry)}"
        loud = level in ("urgent", "expired")
        hour = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y%m%dT%H")
        alert(st, f"{pin}:{level}" + (f":{hour}" if loud else ""),
              ("REPIN NOW: " if loud else "") + f"Debian snapshot pin {when}",
              f"Pin {pin} {when}; repin due ({left_h:.0f} h left). "
              + (f"Ready to run (or start any relay runner, which runs it first): bash {relay}" if relay
                 else "No relay prepared; see the log.")
              + (" Every relay refuses to land until the repin runs." if loud else ""), prio, loud=loud)
    save_state(st)
    return 0


def timer_note(st: dict, now: int) -> str | None:
    last = st.get("last_run_epoch")
    if last is not None and now - last <= STALE_TIMER_HOURS * 3600:
        return None
    since = iso(last) if last is not None else "never recorded"
    return (f"apt-snapshot-guard: WARNING: the hourly guard has not run since {since}; check "
            "`systemctl --user list-timers corporatetraveldc-apt-snapshot-guard.timer`")


def check_rollout() -> int:
    now = now_epoch()
    st = load_state()
    note = timer_note(st, now)
    pin, expiry, how = evaluate(st, now)
    try:
        save_state(st)
    except OSError:
        pass
    if note:
        print(note)
    if pin is None or expiry is None:
        print(f"apt-snapshot-guard: WARNING: could not verify the Debian snapshot pin ({how}); not blocking")
        return 0
    left_h = (expiry - now) / 3600
    prep = st.get("prepared", {}).get(pin)
    if left_h <= REFUSE_HOURS:
        state = "has EXPIRED" if left_h <= 0 else f"expires in {left_h:.1f} h"
        print(f"apt-snapshot-guard: REFUSING to build: Debian snapshot pin {pin} {state} ({iso(expiry)}).")
        if prep:
            print(f"  prepared next pin {prep['candidate']}: bash {prep['relay']}")
        else:
            print("  move it first: python3 scripts/build/pin-base-images.py --apt-snapshot now  (review, sign, then roll out)")
        print("  override (not recommended): ALLOW_EXPIRED_SNAPSHOT=1")
        return 2
    print(f"apt-snapshot-guard: pin {pin} valid to {iso(expiry)} ({left_h:.1f} h, {how})")
    if left_h <= APPLY_HOURS:
        print(f"apt-snapshot-guard: NOTE: repin due (<= {APPLY_HOURS} h); "
              + (f"prepared: bash {prep['relay']}" if prep else "nothing prepared yet"))
    return 0


def pending(window: bool) -> int:
    """stdout carries only the relay path, so a runner can use it directly."""
    now = now_epoch()
    st = load_state()
    note = timer_note(st, now)
    if note:
        print(note, file=sys.stderr)
    pin, expiry, how = evaluate(st, now)
    if pin is None:
        save_state(st)
        print("apt-snapshot-guard: no pin found", file=sys.stderr)
        return 1
    if window:
        if expiry is None:
            save_state(st)
            print(f"apt-snapshot-guard: pin {pin} expiry unknown ({how}); repin not judged due", file=sys.stderr)
            return 1
        left_h = (expiry - now) / 3600
        if left_h > APPLY_HOURS:
            save_state(st)
            print(f"apt-snapshot-guard: pin {pin} valid to {iso(expiry)} ({left_h:.1f} h); repin not due "
                  f"(applies at <= {APPLY_HOURS} h)", file=sys.stderr)
            return 1
    relay, reason = prepare(st, pin, expiry or 0, now)
    st["prefetch_result"] = reason
    log(f"{'pending' if window else 'freshest'}: {reason}")
    save_state(st)
    if relay:
        print(relay)
        return 0
    return 3 if window else 1


def status() -> int:
    print(json.dumps(load_state(), indent=2, sort_keys=True))
    return 0


def main(argv=None) -> int:
    global LOG_TO_STDERR
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--check-rollout", action="store_true")
    g.add_argument("--pending", action="store_true")
    g.add_argument("--freshest", action="store_true")
    g.add_argument("--status", action="store_true")
    a = ap.parse_args(argv)
    if a.status:
        return status()
    # one guard at a time: the timer, a runner's --pending and a relay's --freshest share the work clone
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if a.check_rollout:
            return check_rollout()
        if a.pending or a.freshest:
            LOG_TO_STDERR = True
            return pending(window=a.pending)
        return run()


if __name__ == "__main__":
    sys.exit(main())
