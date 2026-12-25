"""common.licence -- the CTDI Dispatch licence key, phase 1: REPORT ONLY (operator 2026-12-24).

Design: docs/LICENCE_KEYS.md (vault: Series/contributions/licence-key-design/, v0.1 and v0.2).

Phase 1 blocks nothing. No capability is disabled and no account goes inert. A caller asks for a verdict and only
logs it. The privacy guards (LADD, withheld aircraft, trains and vessels, the demo and public scrubs) are NEVER
behind the key. This module does not read or change them.

The token
---------
    ctdi1.<base64url payload>.<base64url signature>

The signature is Ed25519 over the ASCII bytes "ctdi1.<base64url payload>". The payload is canonical JSON. A payload
has a type ("typ"):

- "licence": the key itself. It names the holder, the class, the capabilities and the machine fingerprint.
- "refresh": the reply to an accepted check-in. It resets the 30-day staleness clock and clears a pause.
- "revocation": a signed list of revoked licence ids, fingerprints and token hashes.

Unknown keys are rejected. The developer's public keys are TRUSTED_KEYS below. Phase 1 ships none, so every key
verifies as "unverifiable" until the operator adds the public half of an offline signing key in a signed change.

Crypto: the `cryptography` package when it is present (the web image has it, requirements.txt). Otherwise the
`openssl` command (OpenSSL 3, `pkeyutl -rawin`). No new dependency.

Classes and clocks
------------------
- personal: every capability ("*"), never expires. A yearly good-faith update by email is not enforced.
- research: every capability ("*"), one calendar year (v0.1 term; the operator has not restated it).
- commercial and api: named capabilities only. The first key is provisional for 30 days. A full key runs for one
  calendar year. More than 7 days with no use of a capability pauses it on that machine, until a fresh refresh
  token. More than 30 days with no accepted check-in makes the licence stale (inactive). An api key must name
  the "api" capability.

The gate works at the capability level: a capability is on or off for the key as a whole. Watchlists are one
capability whatever their scope (flight, train, vessel, batch, permanent).
"""
from __future__ import annotations

import base64
import binascii
import calendar
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

TOKEN_PREFIX = "ctdi1"
MAX_TOKEN_BYTES = 8192
SCHEMA_VERSION = 1

# -- the capability registry (operator 2026-12-24: every capability, at the capability level) --------------------
# A small fixed list, read from the code. Each one is on or off in the key as a whole.
CAPABILITIES: dict[str, str] = {
    "watchlists": "Flight, train and vessel watches and their milestone pushes (web/routes/watchlist.py, every scope).",
    "positions": "Live positions and tracks: ADS-B, ACARS, AIS, SWIM positions and the airspace map.",
    "flow_alerts": "NAS ground stops, ground delay programs, EDCTs and TMI pushes, and the NAS map.",
    "assignments": "Airport board data: gate, terminal and baggage belt for each leg (FIDS, assignments).",
    "runner": "The runner, the live dispatch panel on production data.",
    "briefs": "Model-written briefs, digests and daily watches (ops brief, advance brief, digests).",
    "ask": "The ask bar and its lookups.",
    "api": "The dispatch API for admin actions and action-scoped tokens.",
    "ingest": "The feed ingest: SWIM (FDPS, STDDS, TFMS, TBFM, ITWS, AIM), NWS, Amtrak and the local receivers.",
    "second_brain": "The vault, the research routes and the shared workspace.",
}
ALL = "*"

# Usage types: each one counts against exactly one capability. Counts only, by type and capability, per day.
USAGE_TYPES: dict[str, str] = {
    "watch_add_flight": "watchlists",
    "watch_add_train": "watchlists",
    "watch_add_vessel": "watchlists",
    "watch_add_flight_batch": "watchlists",
    "watch_add_train_batch": "watchlists",
    "watch_add_permanent_batch": "watchlists",
    "admin_action": "api",
}

CLASSES = ("personal", "research", "commercial", "api")
NAMED_CLASSES = ("commercial", "api")       # the classes that name capabilities and run the clocks
TERMS = ("perpetual", "annual", "provisional")
PROVISIONAL_DAYS = 30
PAUSE_DAYS = 7
STALE_DAYS = 30

# The developer's licence verify keys: ("<key id>", "<base64url of the 32-byte Ed25519 public key>").
# Phase 1 ships none. The operator adds the public half of an offline key in a signed change.
TRUSTED_KEYS: tuple[tuple[str, str], ...] = ()

DEFAULT_CONTACT = "developer@csexecutiveservices.com"

ATTESTATION = (
    "I request a CTDI Dispatch licence of the class above. I state that my use matches that class and the use "
    "statement I give. I will not use the software to locate, follow or monitor a person without their consent, "
    "or to get round privacy protections such as LADD or withheld aircraft. I understand that the software keeps a "
    "local usage log of counts by type and capability, with no location data, and that the developer may ask for "
    "it. I understand that the licence, this machine's fingerprint and the key may be revoked on provable evidence "
    "of deliberate misuse, or on signs that the usage log was changed."
)

_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_LID_RE = re.compile(r"^lic-[0-9a-f]{16}$")
_FP_RE = re.compile(r"^fp1-[0-9a-f]{32}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SPKI_ED25519_PREFIX = bytes.fromhex("302a300506032b6570032100")


class LicenceError(Exception):
    """A key, token or file that fails a check. The message is safe to print (no secret, no key material)."""


# -- encoding -------------------------------------------------------------------------------------------------

def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64u(text: str) -> bytes:
    if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise LicenceError("bad base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as e:
        raise LicenceError("bad base64url") from e


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text) -> datetime:
    if not isinstance(text, str) or not _ISO_RE.match(text):
        raise LicenceError("time must be YYYY-MM-DDTHH:MM:SSZ")
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as e:
        raise LicenceError("time is not a real date") from e


def add_calendar_year(dt: datetime) -> datetime:
    """The same day one calendar year later. 29 February becomes 28 February."""
    y = dt.year + 1
    day = min(dt.day, calendar.monthrange(y, dt.month)[1])
    return dt.replace(year=y, day=day)


def fingerprint_of(public_raw: bytes) -> str:
    """The machine fingerprint: a hash of the install's own public key (the install's machine key)."""
    if len(public_raw) != 32:
        raise LicenceError("an Ed25519 public key has 32 bytes")
    return "fp1-" + hashlib.sha256(b"ctdi-install-v1\0" + public_raw).hexdigest()[:32]


# -- Ed25519: cryptography when present, else the openssl command ---------------------------------------------

def _backend() -> str:
    forced = os.environ.get("LICENCE_CRYPTO_BACKEND", "")
    if forced in ("cryptography", "openssl"):
        return forced
    try:
        import cryptography.hazmat.primitives.asymmetric.ed25519  # noqa: F401
        return "cryptography"
    except ImportError:
        return "openssl"


def _openssl(args: list[str], data: bytes | None = None) -> subprocess.CompletedProcess:
    exe = shutil.which("openssl")
    if not exe:
        raise LicenceError("no Ed25519 backend: the cryptography package and the openssl command are both missing")
    return subprocess.run([exe, *args], input=data, capture_output=True, timeout=30, check=False)


def generate_keypair(private_path: Path) -> bytes:
    """Write a NEW Ed25519 private key (PKCS8 PEM, mode 0600) at private_path. Return the 32-byte public key.
    It refuses to replace a file that exists."""
    private_path = Path(private_path)
    if _backend() == "cryptography":
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        pem = Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    else:
        r = _openssl(["genpkey", "-algorithm", "ed25519"])
        if r.returncode != 0 or b"PRIVATE KEY" not in r.stdout:
            raise LicenceError("openssl could not make an Ed25519 key")
        pem = r.stdout
    private_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(private_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    return public_raw_of(private_path)


def public_raw_of(private_path: Path) -> bytes:
    if _backend() == "cryptography":
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        key = serialization.load_pem_private_key(Path(private_path).read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise LicenceError("the key file is not an Ed25519 key")
        return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    r = _openssl(["pkey", "-in", str(private_path), "-pubout", "-outform", "DER"])
    if r.returncode != 0 or len(r.stdout) != 44 or not r.stdout.startswith(_SPKI_ED25519_PREFIX):
        raise LicenceError("the key file is not an Ed25519 key")
    return r.stdout[-32:]


def sign(private_path: Path, message: bytes) -> bytes:
    if _backend() == "cryptography":
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        key = serialization.load_pem_private_key(Path(private_path).read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise LicenceError("the key file is not an Ed25519 key")
        return key.sign(message)
    with tempfile.TemporaryDirectory(prefix="ctdi-lic-") as td:
        msg = Path(td) / "m"
        msg.write_bytes(message)
        r = _openssl(["pkeyutl", "-sign", "-inkey", str(private_path), "-rawin", "-in", str(msg)])
    if r.returncode != 0 or len(r.stdout) != 64:
        raise LicenceError("openssl could not sign")
    return r.stdout


def verify(public_raw: bytes, message: bytes, signature: bytes) -> bool:
    if len(public_raw) != 32 or len(signature) != 64:
        return False
    if _backend() == "cryptography":
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        try:
            Ed25519PublicKey.from_public_bytes(public_raw).verify(signature, message)
            return True
        except InvalidSignature:
            return False
    with tempfile.TemporaryDirectory(prefix="ctdi-lic-") as td:
        p = Path(td)
        (p / "k").write_bytes(_SPKI_ED25519_PREFIX + public_raw)
        (p / "m").write_bytes(message)
        (p / "s").write_bytes(signature)
        r = _openssl(["pkeyutl", "-verify", "-pubin", "-keyform", "DER", "-inkey", str(p / "k"), "-rawin",
                      "-in", str(p / "m"), "-sigfile", str(p / "s")])
    return r.returncode == 0


def trusted_keys() -> list[tuple[str, bytes]]:
    """TRUSTED_KEYS, plus the file that LICENCE_TRUSTED_KEYS_FILE names (lines "<key id> <base64url>"). The file is
    for tests and for a developer's own offline check only."""
    out = []
    for kid, raw in TRUSTED_KEYS:
        out.append((kid, unb64u(raw)))
    extra = os.environ.get("LICENCE_TRUSTED_KEYS_FILE")
    if extra:
        try:
            lines = Path(extra).read_text().splitlines()
        except OSError:
            lines = []
        for ln in lines:
            parts = ln.split()
            if len(parts) == 2 and not ln.startswith("#"):
                try:
                    out.append((parts[0], unb64u(parts[1])))
                except LicenceError:
                    continue
    return [(k, r) for k, r in out if len(r) == 32]


# -- payload schemas ------------------------------------------------------------------------------------------

LICENCE_KEYS = frozenset({"v", "typ", "licence_id", "holder", "class", "term", "capabilities", "fingerprint",
                          "seats", "issued", "not_after", "renew_by"})
REFRESH_KEYS = frozenset({"v", "typ", "licence_id", "fingerprint", "issued", "checkin_head", "checkin_count"})
REVOCATION_KEYS = frozenset({"v", "typ", "issued", "licence_ids", "fingerprints", "token_sha256"})
_SCHEMAS = {"licence": LICENCE_KEYS, "refresh": REFRESH_KEYS, "revocation": REVOCATION_KEYS}


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _check_text(v, name: str, limit: int) -> None:
    if not isinstance(v, str) or not v.strip() or len(v) > limit or any(ord(ch) < 32 for ch in v):
        raise LicenceError(f"{name} must be one line of text, at most {limit} characters")


def validate_payload(p: dict) -> dict:
    """Check the shape of a payload and its class rules. Return it unchanged, or raise LicenceError."""
    if not isinstance(p, dict):
        raise LicenceError("a payload is a JSON object")
    typ = p.get("typ")
    if typ not in _SCHEMAS:
        raise LicenceError("unknown payload type")
    keys = set(p)
    if keys != _SCHEMAS[typ]:
        extra, missing = sorted(keys - _SCHEMAS[typ]), sorted(_SCHEMAS[typ] - keys)
        raise LicenceError(f"payload keys do not match the {typ} schema (unknown: {extra}, missing: {missing})")
    if p["v"] != SCHEMA_VERSION:
        raise LicenceError("unknown payload version")
    issued = parse_iso(p["issued"])
    if typ == "licence":
        _validate_licence(p, issued)
    elif typ == "refresh":
        if not _LID_RE.match(str(p["licence_id"])) or not _FP_RE.match(str(p["fingerprint"])):
            raise LicenceError("bad licence id or fingerprint")
        if not isinstance(p["checkin_head"], str) or not _HEX64_RE.match(p["checkin_head"]):
            raise LicenceError("checkin_head must be 64 hex characters")
        if not _is_int(p["checkin_count"]) or p["checkin_count"] < 0:
            raise LicenceError("checkin_count must be a whole number")
    else:
        for k, rx in (("licence_ids", _LID_RE), ("fingerprints", _FP_RE), ("token_sha256", _HEX64_RE)):
            if not isinstance(p[k], list) or not all(isinstance(x, str) and rx.match(x) for x in p[k]):
                raise LicenceError(f"{k} has a bad entry")
    return p


def _validate_licence(p: dict, issued: datetime) -> None:
    if not _LID_RE.match(str(p["licence_id"])):
        raise LicenceError("licence_id must be lic- and 16 hex characters")
    _check_text(p["holder"], "holder", 120)
    if not _FP_RE.match(str(p["fingerprint"])):
        raise LicenceError("fingerprint must be fp1- and 32 hex characters")
    if not _is_int(p["seats"]) or not 1 <= p["seats"] <= 10000:
        raise LicenceError("seats must be a whole number from 1 to 10000")
    cls, term, caps = p["class"], p["term"], p["capabilities"]
    if cls not in CLASSES:
        raise LicenceError("unknown licence class")
    if term not in TERMS:
        raise LicenceError("unknown licence term")
    if not isinstance(caps, list) or not all(isinstance(c, str) for c in caps):
        raise LicenceError("capabilities must be a list of names")
    not_after = None if p["not_after"] is None else parse_iso(p["not_after"])
    renew_by = None if p["renew_by"] is None else parse_iso(p["renew_by"])
    if not_after is not None and not_after <= issued:
        raise LicenceError("not_after must be after issued")
    if cls in ("personal", "research"):
        if caps != [ALL]:
            raise LicenceError(f"a {cls} key carries every capability: capabilities must be [\"*\"]")
    else:
        if not caps or ALL in caps or caps != sorted(set(caps)) or not set(caps) <= set(CAPABILITIES):
            raise LicenceError(f"a {cls} key names known capabilities, sorted, each once")
        if cls == "api" and "api" not in caps:
            raise LicenceError("an api key must name the api capability")
    if cls == "personal":
        if term != "perpetual" or not_after is not None:
            raise LicenceError("a personal key never expires: term perpetual, not_after null")
    elif cls == "research":
        if term != "annual" or not_after is None or not_after > add_calendar_year(issued):
            raise LicenceError("a research key runs for one calendar year at most")
    else:
        if term == "perpetual" or not_after is None:
            raise LicenceError(f"a {cls} key is provisional or annual, never perpetual")
        limit = issued + timedelta(days=PROVISIONAL_DAYS) if term == "provisional" else add_calendar_year(issued)
        if not_after > limit:
            raise LicenceError(f"a {term} {cls} key runs past its limit")
        if renew_by is None or renew_by > not_after:
            raise LicenceError(f"a {cls} key has a renew_by on or before not_after")


# -- tokens ---------------------------------------------------------------------------------------------------

def encode_token(payload: dict, private_path: Path) -> str:
    validate_payload(payload)
    body = b64u(canonical(payload))
    sig = sign(private_path, f"{TOKEN_PREFIX}.{body}".encode("ascii"))
    return f"{TOKEN_PREFIX}.{body}.{b64u(sig)}"


def decode_token(token: str, keys: list[tuple[str, bytes]] | None = None) -> dict:
    """Verify a token against the trusted keys and check its payload. Return the payload, or raise LicenceError."""
    token = (token or "").strip()
    if len(token) > MAX_TOKEN_BYTES:
        raise LicenceError("token is too long")
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        raise LicenceError("not a ctdi1 token")
    keys = trusted_keys() if keys is None else keys
    if not keys:
        raise LicenceError("unverifiable: this build has no trusted licence key")
    signed, sig = f"{parts[0]}.{parts[1]}".encode("ascii"), unb64u(parts[2])
    if not any(verify(raw, signed, sig) for _kid, raw in keys):
        raise LicenceError("signature does not verify")
    try:
        payload = json.loads(unb64u(parts[1]))
    except ValueError as e:
        raise LicenceError("payload is not JSON") from e
    return validate_payload(payload)


def token_sha256(token: str) -> str:
    return hashlib.sha256((token or "").strip().encode("ascii", "replace")).hexdigest()


# -- verdicts (pure) ------------------------------------------------------------------------------------------

ALLOWED_STATES = ("provisional", "active")


@dataclass(frozen=True)
class Verdict:
    capability: str
    state: str           # unlicensed, unverifiable, invalid, revoked, wrong_machine, not_yet_valid, expired, stale,
                         # capability_off, paused, provisional, active
    allowed: bool        # what an enforcing phase WOULD do. Phase 1 never acts on it.
    reason: str
    licence_id: str | None = None
    licence_class: str | None = None
    enforced: bool = False

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Revocations:
    licence_ids: frozenset = frozenset()
    fingerprints: frozenset = frozenset()
    token_sha256: frozenset = frozenset()


def capability_enabled(lic: dict, capability: str) -> bool:
    caps = lic.get("capabilities") or []
    return ALL in caps or capability in caps


def licence_state(lic: dict, now: datetime, *, fingerprint: str | None, last_checkin: datetime | None,
                  revoked: Revocations = Revocations(), token_hash: str | None = None) -> tuple[str, str]:
    """The state of the licence as a whole on this machine at `now` (pure). lic is a verified licence payload."""
    if (lic["licence_id"] in revoked.licence_ids or lic["fingerprint"] in revoked.fingerprints
            or (token_hash and token_hash in revoked.token_sha256)):
        return "revoked", "the licence, the machine fingerprint or the key is on a signed revocation list"
    if fingerprint != lic["fingerprint"]:
        return "wrong_machine", "the key names a different machine fingerprint"
    issued = parse_iso(lic["issued"])
    if now < issued:
        return "not_yet_valid", "the key is issued in the future (check the clock)"
    if lic["not_after"] is not None and now >= parse_iso(lic["not_after"]):
        return "expired", f"the {lic['term']} term ended at {lic['not_after']}"
    if lic["class"] in NAMED_CLASSES:
        ref = max(issued, last_checkin) if last_checkin else issued
        if now - ref > timedelta(days=STALE_DAYS):
            return "stale", f"no accepted check-in for more than {STALE_DAYS} days (since {iso(ref)})"
        if lic["term"] == "provisional":
            return "provisional", f"provisional key, valid until {lic['not_after']}"
    return "active", f"{lic['class']} licence"


def evaluate_capability(capability: str, lic: dict | None, now: datetime, *, fingerprint: str | None,
                        last_use: dict[str, str] | None = None, last_checkin: datetime | None = None,
                        revoked: Revocations = Revocations(), token_hash: str | None = None,
                        problem: str | None = None) -> Verdict:
    """The verdict for one capability (pure). problem is a load or verify failure, already found by the caller."""
    if capability not in CAPABILITIES:
        raise LicenceError(f"unknown capability {capability!r}")
    if problem is not None:
        state = "unverifiable" if problem.startswith("unverifiable") else "invalid"
        return Verdict(capability, state, False, f"{problem} (report only)")
    if lic is None:
        return Verdict(capability, "unlicensed", False, "unlicensed (report only)")
    lid, cls = lic["licence_id"], lic["class"]
    state, reason = licence_state(lic, now, fingerprint=fingerprint, last_checkin=last_checkin, revoked=revoked,
                                  token_hash=token_hash)
    if state not in ALLOWED_STATES:
        return Verdict(capability, state, False, reason, lid, cls)
    if not capability_enabled(lic, capability):
        return Verdict(capability, "capability_off", False, f"the key does not name {capability}", lid, cls)
    if cls in NAMED_CLASSES:
        refs = [parse_iso(lic["issued"])]
        if last_checkin:
            refs.append(last_checkin)
        used = (last_use or {}).get(capability)
        if used:
            refs.append(datetime.strptime(used, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1))
        ref = max(refs)
        if now - ref > timedelta(days=PAUSE_DAYS):
            return Verdict(capability, "paused", False,
                           f"no use of {capability} on this machine for more than {PAUSE_DAYS} days; "
                           "a fresh refresh token clears the pause", lid, cls)
    return Verdict(capability, state, True, reason, lid, cls)


# -- the install's local state (impure) -----------------------------------------------------------------------

def state_dir() -> Path:
    """LICENCE_STATE_DIR, else <DISPATCH_STATE_DIR>/licence (/var/lib/corporatetraveldc/licence). The web container
    mounts the same directory."""
    env = os.environ.get("LICENCE_STATE_DIR")
    if env:
        return Path(env)
    from common import config
    return Path(config.state_dir()) / "licence"


def contact() -> str:
    """The developer contact for requests, check-ins and renewals (LICENCE_CONTACT, the deployment setting)."""
    return (os.environ.get("LICENCE_CONTACT") or DEFAULT_CONTACT).strip()


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def load_install(sd: Path) -> dict | None:
    inst = _read_json(sd / "install.json")
    if not isinstance(inst, dict) or set(inst) != {"v", "fingerprint", "public_key", "created"}:
        return None
    try:
        if fingerprint_of(unb64u(inst["public_key"])) != inst["fingerprint"]:
            return None
    except LicenceError:
        return None
    return inst


def load_revocations(sd: Path, keys) -> Revocations:
    lids, fps, toks = set(), set(), set()
    rdir = sd / "revocations"
    if rdir.is_dir():
        for f in sorted(rdir.glob("*.token")):
            try:
                p = decode_token(f.read_text(), keys)
            except (OSError, LicenceError):
                continue
            if p["typ"] == "revocation":
                lids.update(p["licence_ids"]); fps.update(p["fingerprints"]); toks.update(p["token_sha256"])
    return Revocations(frozenset(lids), frozenset(fps), frozenset(toks))


def load_last_use(sd: Path) -> dict[str, str]:
    d = _read_json(sd / "last-use.json")
    if not isinstance(d, dict):
        return {}
    return {k: v for k, v in d.items() if k in CAPABILITIES and isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v)}


def save_last_use(sd: Path, capability: str, day: str) -> None:
    if capability not in CAPABILITIES or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise LicenceError("last use holds a capability and a date only")
    d = load_last_use(sd)
    if d.get(capability) == day:
        return
    d[capability] = day
    tmp = sd / "last-use.json.tmp"
    tmp.write_text(json.dumps(d, sort_keys=True))
    tmp.replace(sd / "last-use.json")


@dataclass
class Loaded:
    licence: dict | None
    token_hash: str | None
    fingerprint: str | None
    last_checkin: datetime | None
    refresh: dict | None
    revoked: Revocations
    last_use: dict
    problem: str | None


def load(sd: Path | None = None, keys=None) -> Loaded:
    """Everything evaluate() needs, from the state dir. It never raises: a failure becomes `problem`."""
    sd = Path(sd) if sd else state_dir()
    keys = trusted_keys() if keys is None else keys
    inst = load_install(sd)
    fp = inst["fingerprint"] if inst else None
    last_use = load_last_use(sd)
    tok_path = sd / "licence.token"
    if not tok_path.exists():
        return Loaded(None, None, fp, None, None, Revocations(), last_use, None)
    try:
        token = tok_path.read_text().strip()
        lic = decode_token(token, keys)
        if lic["typ"] != "licence":
            raise LicenceError("licence.token does not hold a licence")
    except (OSError, LicenceError) as e:
        return Loaded(None, None, fp, None, None, Revocations(), last_use, str(e))
    last_checkin, refresh = parse_iso(lic["issued"]), None
    rpath = sd / "refresh.token"
    if rpath.exists():
        try:
            r = decode_token(rpath.read_text(), keys)
            if r["typ"] == "refresh" and r["licence_id"] == lic["licence_id"] and r["fingerprint"] == lic["fingerprint"]:
                refresh = r
                last_checkin = max(last_checkin, parse_iso(r["issued"]))
        except (OSError, LicenceError):
            pass
    return Loaded(lic, token_sha256(token), fp, last_checkin, refresh, load_revocations(sd, keys), last_use, None)


def evaluate(capability: str, now: datetime | None = None, sd: Path | None = None, keys=None) -> Verdict:
    """The verdict for one capability on this install. Phase 1: callers only LOG it."""
    now = now or datetime.now(timezone.utc)
    st = load(sd, keys)
    return evaluate_capability(capability, st.licence, now, fingerprint=st.fingerprint, last_use=st.last_use,
                               last_checkin=st.last_checkin, revoked=st.revoked, token_hash=st.token_hash,
                               problem=st.problem)


_LOGGED: dict[str, str] = {}


def report(usage_type: str, now: datetime | None = None, sd: Path | None = None, keys=None) -> Verdict | None:
    """Phase 1 hook: evaluate the capability of usage_type, count one use, log the verdict. It NEVER raises and
    NEVER blocks. A pause is not cleared by a use: last use moves only while the capability is not paused."""
    try:
        capability = USAGE_TYPES[usage_type]
        now = now or datetime.now(timezone.utc)
        sd = Path(sd) if sd else state_dir()
        verdict = evaluate(capability, now, sd, keys)
        try:
            from common import licence_usage
            licence_usage.UsageLog(sd).record(usage_type, now)
            if verdict.state != "paused":
                save_last_use(sd, capability, now.strftime("%Y-%m-%d"))
        except Exception as e:  # noqa: BLE001 -- a full disk or a read-only mount must never block a request
            log.debug("licence usage not counted: %s", type(e).__name__)
        if _LOGGED.get(capability) != verdict.state:
            _LOGGED[capability] = verdict.state
            log.info("licence (report only): %s -> %s: %s", capability, verdict.state, verdict.reason)
        return verdict
    except Exception as e:  # noqa: BLE001
        log.debug("licence report failed: %s", type(e).__name__)
        return None


# -- signed documents: the request, the check-in and the log export (signed with the install's own key) ---------

DOC_DOMAINS = {"licence-request": b"ctdi-request-v1\n", "checkin": b"ctdi-checkin-v1\n",
               "usage-export": b"ctdi-usage-export-v1\n"}


def sign_document(body: dict, private_path: Path) -> dict:
    typ = body.get("typ")
    if typ not in DOC_DOMAINS:
        raise LicenceError("unknown document type")
    return {"body": body, "sig": b64u(sign(private_path, DOC_DOMAINS[typ] + canonical(body)))}


def verify_document(doc: dict, typ: str, public_raw: bytes | None = None) -> dict:
    """Check the shape and the install signature of a document. With no public_raw, the key comes from the body's
    install_public_key (a request), and its fingerprint must match the body. Return the body."""
    if not isinstance(doc, dict) or set(doc) != {"body", "sig"} or not isinstance(doc["body"], dict):
        raise LicenceError("a signed document has exactly the fields body and sig")
    body = doc["body"]
    if body.get("typ") != typ:
        raise LicenceError(f"not a {typ} document")
    if public_raw is None:
        public_raw = unb64u(str(body.get("install_public_key", "")))
    if body.get("fingerprint") != fingerprint_of(public_raw):
        raise LicenceError("the fingerprint does not match the install key")
    if not verify(public_raw, DOC_DOMAINS[typ] + canonical(body), unb64u(str(doc["sig"]))):
        raise LicenceError("the install signature does not verify")
    return body


REQUEST_KEYS = frozenset({"v", "typ", "request_id", "created", "holder", "class", "use_statement", "capabilities",
                          "fingerprint", "install_public_key", "attestation", "contact"})


def validate_request(body: dict) -> dict:
    if set(body) != REQUEST_KEYS or body["v"] != SCHEMA_VERSION:
        raise LicenceError("the request does not match the request schema")
    if not re.fullmatch(r"req-[0-9a-f]{16}", str(body["request_id"])):
        raise LicenceError("bad request id")
    parse_iso(body["created"])
    _check_text(body["holder"], "holder", 120)
    if body["class"] not in CLASSES:
        raise LicenceError("unknown licence class")
    if not isinstance(body["use_statement"], str) or not 20 <= len(body["use_statement"].strip()) <= 2000:
        raise LicenceError("the use statement has 20 to 2000 characters")
    if body["attestation"] != ATTESTATION:
        raise LicenceError("the attestation wording is changed or missing")
    caps = body["capabilities"]
    if body["class"] in NAMED_CLASSES:
        if not isinstance(caps, list) or not caps or caps != sorted(set(caps)) or not set(caps) <= set(CAPABILITIES):
            raise LicenceError("a commercial or api request names known capabilities, sorted, each once")
        if body["class"] == "api" and "api" not in caps:
            raise LicenceError("an api request must name the api capability")
    elif caps != [ALL]:
        raise LicenceError("a personal or research request carries every capability")
    return body
