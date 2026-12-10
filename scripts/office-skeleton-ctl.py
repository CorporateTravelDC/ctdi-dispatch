#!/usr/bin/env python3
"""scripts/office-skeleton-ctl.py -- secrets files and database bootstrap for the
office skeletons (Firefly III, Paperless-ngx, Vikunja on corporatetraveldc-pgsql-office;
operator 2026-10-20; TEMPLATE, disabled until after the feature freeze).
docs/deployment-profiles/office-skeletons/README.md, relay steps there.

Subcommands (none prints a secret value; none puts one on a command line):

  check          names, modes and states only, one line per file; exit 1 on any
                 problem (missing file, wrong mode/owner, placeholder left, a
                 forbidden name such as an engine override or a platform
                 setting, a quoted value, PAPERLESS_REDIS not matching the
                 broker password)
  fill           every CHANGE_ME / empty value in the five secrets files is
                 replaced IN PLACE by a generated one (Python `secrets`; hex, so
                 it is safe unquoted in an env file and inside a URL); a real
                 value is never replaced; PAPERLESS_REDIS is derived from
                 VALKEY_PASSWORD. Rerun-safe: a second run changes nothing.
  init-db        src/common/pg_schema_office/0001_office_roles.sql to psql on
                 STDIN inside corporatetraveldc-pgsql-office, as office_owner
                 with the container's own POSTGRES_PASSWORD (idempotent)
  set-passwords  per role (firefly, paperless, vikunja): the value in that
                 service's secrets file logs in -> nothing to do; otherwise a
                 SCRAM-SHA-256 verifier computed here is applied
                 (`ALTER ROLE ... PASSWORD 'SCRAM-SHA-256$...'` on psql's stdin;
                 the plaintext never reaches the server, its logs or argv), then
                 the login is checked over the socket (PGPASSWORD passed through
                 podman's environment, `-e PGPASSWORD` without a value)
  status         container state, and which of the roles and databases
                 exist (names only)
  start-enabled  (2026-11-27) start the ENABLED office units -- the office
                 database, FreshRSS, whisper.cpp -- in that order, once the
                 one-minute load is under the bring-up bar (max(ENABLE_LOAD_MAX 24,
                 24 h baseline median + 4), never above 34; 2026-12-07);
                 waits up to an hour, then exits 1 (OnFailure alerts). Run by
                 corporatetraveldc-office-enabled.timer after boot. Every other
                 office unit stays a template and is never started here.

The files are rewritten IN PLACE (open r+, truncate): /etc/corporatetraveldc is
root:corporatetraveldc 0750, so only `sudo install -m 600 -o corporatetraveldc
-g corporatetraveldc config/<name>.example /etc/corporatetraveldc/<name>` creates
them (hand step); mode and owner are checked, never changed. OFFICE_SECRETS_DIR
overrides the directory (tests only).

Exit: 0 ok, 1 check/login failure, 2 usage or file state.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import pathlib
import re
import secrets
import stat
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
SECRETS_DIR = pathlib.Path(os.environ.get("OFFICE_SECRETS_DIR", "/etc/corporatetraveldc"))
CONTAINER = "corporatetraveldc-pgsql-office"
BROKER_HOST = "corporatetraveldc-valkey-office"
INIT_SQL = REPO / "src/common/pg_schema_office/0001_office_roles.sql"
PLACEHOLDER = "CHANGE_ME"
SCRAM_ITERATIONS = 4096
TAG = "[office-skeleton]"

# file -> {key: kind}; kind decides how `fill` generates a value.
FILES: dict[str, dict[str, str]] = {
    "pgsql-office-secrets.env": {"POSTGRES_PASSWORD": "password"},
    "valkey-office-secrets.env": {"VALKEY_PASSWORD": "password"},
    "firefly-secrets.env": {"APP_KEY": "key32", "DB_PASSWORD": "password", "STATIC_CRON_TOKEN": "key32"},
    "paperless-secrets.env": {"PAPERLESS_SECRET_KEY": "key64", "PAPERLESS_DBPASS": "password",
                              "PAPERLESS_REDIS": "broker_url"},
    "vikunja-secrets.env": {"VIKUNJA_DATABASE_PASSWORD": "password", "VIKUNJA_SERVICE_SECRET": "key64"},
    # 2026-11-27: the vertical skeletons (docs/deployment-profiles/office-skeletons/VERTICAL-SKELETONS.md)
    "freshrss-secrets.env": {"FRESHRSS_DB_PASSWORD": "password", "FRESHRSS_ADMIN_PASSWORD": "password"},
    "umami-secrets.env": {"APP_SECRET": "key64", "UMAMI_DB_PASSWORD": "password", "DATABASE_URL": "pg_url"},
    "twenty-secrets.env": {"APP_SECRET": "key64", "TWENTY_DB_PASSWORD": "password", "PG_DATABASE_URL": "pg_url",
                           "REDIS_URL": "broker_url"},
    "firefly-importer-secrets.env": {"FIREFLY_III_ACCESS_TOKEN": "manual"},
}
# Derived connection URLs: file -> (key, scheme, role, password key). The password is the role's own; the host
# and database are fixed, so a secrets file can never point an app at another instance.
PG_URLS: dict[str, tuple[str, str, str, str]] = {
    "umami-secrets.env": ("DATABASE_URL", "postgresql", "umami", "UMAMI_DB_PASSWORD"),
    "twenty-secrets.env": ("PG_DATABASE_URL", "postgres", "twenty", "TWENTY_DB_PASSWORD"),
}
# Broker URLs derived from VALKEY_PASSWORD: file -> (key, Valkey database number).
BROKER_URLS: dict[str, tuple[str, int]] = {
    "paperless-secrets.env": ("PAPERLESS_REDIS", 0),
    "twenty-secrets.env": ("REDIS_URL", 1),
}
# The office units that RUN (operator 2026-11-27), in start order. Everything else is a template.
ENABLED_UNITS = ("corporatetraveldc-pgsql-office", "corporatetraveldc-freshrss", "corporatetraveldc-whisper")
ENABLE_LOAD_MAX = 24.0
ENABLE_WAIT_S = 3600
# role -> (secrets file, key holding its password)
ROLES: dict[str, tuple[str, str]] = {
    "firefly": ("firefly-secrets.env", "DB_PASSWORD"),
    "paperless": ("paperless-secrets.env", "PAPERLESS_DBPASS"),
    "vikunja": ("vikunja-secrets.env", "VIKUNJA_DATABASE_PASSWORD"),
    "freshrss": ("freshrss-secrets.env", "FRESHRSS_DB_PASSWORD"),
    "umami": ("umami-secrets.env", "UMAMI_DB_PASSWORD"),
    "twenty": ("twenty-secrets.env", "TWENTY_DB_PASSWORD"),
}
# Never in a secrets file: the engine and connection settings (they are tracked
# Environment= lines in the quadlets; an override here could point an app at
# SQLite or at another instance) and any platform name.
FORBIDDEN_KEYS = {"DB_CONNECTION", "DB_HOST", "DB_DATABASE", "DB_USERNAME", "DB_SOCKET",
                  "PAPERLESS_DBENGINE", "PAPERLESS_DBHOST", "PAPERLESS_DBNAME", "PAPERLESS_DBUSER",
                  "VIKUNJA_DATABASE_TYPE", "VIKUNJA_DATABASE_HOST", "VIKUNJA_DATABASE_PATH",
                  "VIKUNJA_DATABASE_DATABASE", "VIKUNJA_DATABASE_USER", "POSTGRES_USER", "POSTGRES_DB",
                  "FRESHRSS_INSTALL", "FRESHRSS_USER", "FRESHRSS_DB_TYPE", "FRESHRSS_DB_HOST", "FRESHRSS_DB_BASE",
                  "FRESHRSS_DB_USER", "FIREFLY_III_URL", "PG_DATABASE_HOST", "DATABASE_TYPE"}
FORBIDDEN_PREFIXES = ("DISPATCH_", "DEMO_", "PGSQL_", "SWIM_")
VALUE_RE = re.compile(r"[A-Za-z0-9._~+/=:@-]{20,256}")


class OfficeError(RuntimeError):
    pass


# -- files ---------------------------------------------------------------------

def path_of(name: str) -> pathlib.Path:
    return SECRETS_DIR / name


def check_file(path: pathlib.Path) -> None:
    try:
        st = path.stat()
    except FileNotFoundError:
        raise OfficeError(f"{path} does not exist -- hand step: sudo install -m 600 -o corporatetraveldc "
                          f"-g corporatetraveldc config/{path.name}.example {path}")
    if not stat.S_ISREG(st.st_mode):
        raise OfficeError(f"{path} is not a regular file")
    if stat.S_IMODE(st.st_mode) != 0o600:
        raise OfficeError(f"{path} must be mode 0600 (is {stat.S_IMODE(st.st_mode):o})")
    if st.st_uid != os.getuid():
        raise OfficeError(f"{path} must be owned by the service user (uid {os.getuid()})")


def read_env(path: pathlib.Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.lstrip().startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v
    return out


def write_keys(path: pathlib.Path, updates: dict[str, str]) -> list[str]:
    """Set KEY=value lines in place; returns the key NAMES changed. Never renames
    or recreates the file (mode and owner untouched); no symlink is followed."""
    check_file(path)
    for k, v in updates.items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", k) or not VALUE_RE.fullmatch(v):
            raise OfficeError(f"refusing to write {k}: name or value shape")
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    changed: list[str] = []
    with os.fdopen(fd, "r+", encoding="utf-8") as f:
        lines = f.read().splitlines()
        seen: set[str] = set()
        out: list[str] = []
        for line in lines:
            key = line.split("=", 1)[0].strip() if (line and not line.lstrip().startswith("#") and "=" in line) else None
            if key in updates:
                if key in seen:
                    changed.append(key)
                    continue
                seen.add(key)
                new = f"{key}={updates[key]}"
                if new != line:
                    changed.append(key)
                out.append(new)
            else:
                out.append(line)
        for k, v in updates.items():
            if k not in seen:
                out.append(f"{k}={v}")
                changed.append(k)
        if changed:
            f.seek(0)
            f.write("\n".join(out) + "\n")
            f.truncate()
            f.flush()
            os.fsync(f.fileno())
    return sorted(set(changed))


def is_placeholder(v: str | None) -> bool:
    return v is None or v.strip() in ("", PLACEHOLDER)


def broker_url(password: str, db: int = 0) -> str:
    return f"redis://:{password}@{BROKER_HOST}:6379/{db}"


def pg_url(scheme: str, role: str, password: str) -> str:
    return f"{scheme}://{role}:{password}@{CONTAINER}:5432/{role}"


def derived(name: str, env: dict[str, str], valkey_pw: str | None) -> dict[str, str]:
    """The URL values file `name` must hold, from the passwords already in it (and the broker's)."""
    want: dict[str, str] = {}
    if name in PG_URLS:
        key, scheme, role, pwkey = PG_URLS[name]
        if not is_placeholder(env.get(pwkey)):
            want[key] = pg_url(scheme, role, env[pwkey])
    if name in BROKER_URLS and not is_placeholder(valkey_pw):
        key, db = BROKER_URLS[name]
        want[key] = broker_url(valkey_pw, db)
    return want


def generate(kind: str) -> str:
    if kind == "password":
        return secrets.token_hex(24)          # 48 hex characters
    if kind == "key32":
        return secrets.token_hex(16)          # exactly 32 characters (Laravel APP_KEY, Firefly cron token)
    if kind == "key64":
        return secrets.token_hex(32)
    raise OfficeError(f"no generator for {kind}")


def file_problems(name: str) -> list[str]:
    path = path_of(name)
    try:
        check_file(path)
    except OfficeError as e:
        return [str(e)]
    env = read_env(path)
    probs: list[str] = []
    for k, kind in FILES[name].items():
        if k not in env:
            probs.append(f"{name}: {k} missing")
        elif kind == "manual" and is_placeholder(env[k]):
            print(f"{TAG} note: {name}: {k} is set by hand when that unit is enabled (template)", file=sys.stderr)
        elif is_placeholder(env[k]):
            probs.append(f"{name}: {k} still a placeholder (run: office-skeleton-ctl.py fill)")
    for k, v in env.items():
        if k in FORBIDDEN_KEYS or k.startswith(FORBIDDEN_PREFIXES):
            probs.append(f"{name}: forbidden name {k} (non-secret settings live in the tracked quadlet)")
        if v[:1] in ("'", '"'):
            probs.append(f"{name}: {k} is quoted (scripts/check-env-quoting.sh)")
    return probs


def check() -> list[str]:
    probs: list[str] = []
    for name in FILES:
        probs += file_problems(name)
    try:
        v = read_env(path_of("valkey-office-secrets.env")).get("VALKEY_PASSWORD")
    except FileNotFoundError:
        return probs
    for name in sorted(set(PG_URLS) | set(BROKER_URLS)):
        try:
            env = read_env(path_of(name))
        except FileNotFoundError:
            continue
        for k, want in derived(name, env, v).items():
            if not is_placeholder(env.get(k)) and env[k] != want:
                src = "VALKEY_PASSWORD" if name in BROKER_URLS and k == BROKER_URLS[name][0] else "its password"
                probs.append(f"{name}: {k} does not match {src} (run: fill)")
    return probs


def fill() -> list[str]:
    """Generate every placeholder; returns 'file:KEY' names changed (never values)."""
    for name in FILES:
        check_file(path_of(name))
    changed: list[str] = []
    for name, keys in FILES.items():
        env = read_env(path_of(name))
        updates = {k: generate(kind) for k, kind in keys.items()
                   if kind not in ("broker_url", "pg_url", "manual") and is_placeholder(env.get(k))}
        if updates:
            changed += [f"{name}:{k}" for k in write_keys(path_of(name), updates)]
    valkey_pw = read_env(path_of("valkey-office-secrets.env"))["VALKEY_PASSWORD"]
    for name in sorted(set(PG_URLS) | set(BROKER_URLS)):
        env = read_env(path_of(name))
        want = {k: v for k, v in derived(name, env, valkey_pw).items() if env.get(k) != v}
        if want:
            changed += [f"{name}:{k}" for k in write_keys(path_of(name), want)]
    return changed


# -- SCRAM (was a byte twin of scripts/demo-env.py, retired 2026-12-10; RFC 7677 test) --

def scram_verifier(password: str, salt: bytes | None = None, iterations: int = SCRAM_ITERATIONS) -> str:
    salt = salt if salt is not None else secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", "sha256").digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", "sha256").digest()
    b64 = lambda b: base64.b64encode(b).decode("ascii")  # noqa: E731
    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


# -- podman --------------------------------------------------------------------

def _run(argv: list[str], *, stdin: str | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(argv, input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL,
                          capture_output=True, text=True, env=env, timeout=120)


OWNER_PSQL = ['podman', 'exec', '-i', CONTAINER, 'sh', '-c',
              'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -X -q -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" '
              '-d "$POSTGRES_DB" -f -']


def container_running() -> bool:
    r = _run(["podman", "container", "inspect", "--format", "{{.State.Running}}", CONTAINER])
    return r.returncode == 0 and r.stdout.strip() == "true"


def owner_sql(sql: str) -> str:
    r = _run(OWNER_PSQL, stdin=sql)
    if r.returncode != 0:
        # psql's stderr can echo the failing statement; print the class only.
        raise OfficeError(f"psql as office_owner failed in {CONTAINER} (rc={r.returncode})")
    return r.stdout


def init_db() -> None:
    if not container_running():
        raise OfficeError(f"{CONTAINER} is not running -- start it first (relay step)")
    owner_sql(INIT_SQL.read_text(encoding="utf-8"))


def login_ok(role: str, password: str) -> bool:
    env = {**os.environ, "PGPASSWORD": password}
    r = _run(["podman", "exec", "-e", "PGPASSWORD", CONTAINER, "psql", "-X", "-At", "-U", role, "-d", role,
              "-c", "SELECT 1"], env=env)
    return r.returncode == 0 and r.stdout.strip() == "1"


def apply_verifier(role: str, verifier: str) -> None:
    if role not in ROLES or not verifier.startswith("SCRAM-SHA-256$") or "'" in verifier:
        raise OfficeError("not a known role or not a SCRAM verifier")
    owner_sql("SET log_statement = 'none';\nSET log_min_error_statement = 'panic';\n"
              f"ALTER ROLE {role} PASSWORD '{verifier}';\n")


def set_passwords() -> int:
    if not container_running():
        raise OfficeError(f"{CONTAINER} is not running -- start it first (relay step)")
    rc = 0
    for role, (fname, key) in ROLES.items():
        pw = read_env(path_of(fname)).get(key)
        if is_placeholder(pw) or not VALUE_RE.fullmatch(pw or ""):
            print(f"{TAG} role {role}: {fname} {key} is unset or a refused shape -- run fill first", file=sys.stderr)
            rc = 2
            continue
        if login_ok(role, pw):
            print(f"{TAG} role {role}: the value in {fname} already logs in -- nothing to do")
            continue
        apply_verifier(role, scram_verifier(pw))
        if login_ok(role, pw):
            print(f"{TAG} role {role}: password set (SCRAM verifier on stdin), login verified over the socket")
        else:
            print(f"{TAG} role {role}: still cannot log in after ALTER ROLE -- stop", file=sys.stderr)
            rc = 1
    return rc


def _load1() -> float:
    return os.getloadavg()[0]


def _enable_bar() -> float:
    """2026-12-07: starting the office units is bring-up work, so the bar is the bring-up rule over the measured
    baseline (common/load_baseline.py: max(ENABLE_LOAD_MAX, median_24h + 4), never above 34), read at each run;
    ENABLE_LOAD_MAX is the floor and the fallback. Never raises."""
    try:
        if str(REPO / "src") not in sys.path:
            sys.path.insert(0, str(REPO / "src"))
        from common.load_baseline import bringup_bar
        return bringup_bar(ENABLE_LOAD_MAX)
    except Exception:
        return ENABLE_LOAD_MAX


def start_enabled(sleep=None, load=None, clock=None) -> int:
    """Start ENABLED_UNITS in order once the box is quiet; the database must report healthy first."""
    import time
    sleep, load, clock = sleep or time.sleep, load or _load1, clock or time.monotonic
    t0 = clock()
    bar = _enable_bar()
    while load() >= bar:
        if clock() - t0 >= ENABLE_WAIT_S:
            print(f"{TAG} start-enabled: load stayed at or above {bar:g} for an hour -- not starting",
                  file=sys.stderr)
            return 1
        sleep(60)
    for unit in ENABLED_UNITS:
        r = _run(["systemctl", "--user", "start", f"{unit}.service"])
        if r.returncode != 0:
            print(f"{TAG} start-enabled: {unit} did not start (rc={r.returncode})", file=sys.stderr)
            return 1
        if unit == CONTAINER:
            for _ in range(30):
                if _run(["podman", "healthcheck", "run", CONTAINER]).returncode == 0:
                    break
                sleep(5)
            else:
                print(f"{TAG} start-enabled: {CONTAINER} never reported healthy -- the apps are not started",
                      file=sys.stderr)
                return 1
        print(f"{TAG} start-enabled: {unit} started")
    return 0


def status() -> list[str]:
    if not container_running():
        return [f"{CONTAINER}: not running"]
    names = ", ".join(f"'{r}'" for r in ROLES)
    out = owner_sql(f"SELECT 'role:' || rolname FROM pg_roles WHERE rolname IN ({names});\n"
                    f"SELECT 'db:' || datname FROM pg_database WHERE datname IN ({names});\n")
    have = set(out.split())
    return [f"{CONTAINER}: running"] + [f"{kind} {r}: {'present' if f'{kind}:{r}' in have else 'absent'}"
                                        for r in ROLES for kind in ("role", "db")]


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if len(args) == 1 else None
    try:
        if cmd == "check":
            probs = check()
            for p in probs:
                print(f"{TAG} {p}", file=sys.stderr)
            if not probs:
                print(f"{TAG} ok: {len(FILES)} secrets files, names and modes as expected")
            return 1 if probs else 0
        if cmd == "fill":
            changed = fill()
            print(f"{TAG} fill: {len(changed)} value(s) generated or derived (never shown): "
                  + (", ".join(changed) if changed else "none -- already filled"))
            return 0
        if cmd == "init-db":
            init_db()
            print(f"{TAG} init-db: roles and databases present (idempotent)")
            return 0
        if cmd == "set-passwords":
            return set_passwords()
        if cmd == "start-enabled":
            return start_enabled()
        if cmd == "status":
            for line in status():
                print(f"{TAG} {line}")
            return 0
    except OfficeError as e:
        print(f"{TAG} {e}", file=sys.stderr)
        return 2
    print(f"{TAG} usage: check | fill | init-db | set-passwords | status | start-enabled", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
