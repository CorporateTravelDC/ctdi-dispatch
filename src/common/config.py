"""
Config loader.
Reads /etc/corporatetraveldc/dispatch.env (non-secrets) and /etc/corporatetraveldc/dispatch-secrets.env (mode 0600).
Falls back to environment variables for local dev.
"""

import os
from pathlib import Path


def _load_env_file(path: Path) -> None:
    """Load KEY=VALUE pairs from a file into os.environ if not already set."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


# Load on import — idempotent.
_load_env_file(Path("/etc/corporatetraveldc/dispatch.env"))
_load_env_file(Path("/etc/corporatetraveldc/dispatch-secrets.env"))


def require(key: str) -> str:
    """Return env var or raise at startup — fail fast."""
    val = os.environ.get(key)
    if not val:
        raise RuntimeError(f"Required env var {key!r} is not set. "
                           "Check /etc/corporatetraveldc/dispatch.env or dispatch-secrets.env.")
    return val


def get(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


# ── Named accessors ────────────────────────────────────────────────────────────


_CONTAINER_HOST = "host.containers.internal"
BOX_ADDRESS = "100.x.x.x"
# Operator address rule (2026-11-04): ntfy runs in its own container, so every call to it goes INTO another container
# and uses the box's tailnet address, hard-set. Never an alias. tests/containers/test_ntfy_url_hardset.py holds this.
NTFY_HARDSET_URL = "http://100.x.x.x:2586"


def _in_container() -> bool:
    return os.path.exists("/run/.containerenv") or os.path.exists("/.dockerenv")


def ntfy_url() -> str:
    # 2026-12-13: dispatch.env carries the container form (host.containers.internal), and host scripts that load it
    # through with-dispatch-env.sh (the backup's sync gate) could not resolve it: every backup push since 11-29 was
    # dropped, including "weekly signature needed". On the host the box's own address is used instead.
    # 2026-12-21: the same swap inside a container too. ntfy is always another container, and the address rule says
    # "into one" is 100.x.x.x, hard-set. The alias resolves only with pasta --map-gw, so a unit that lost its own
    # NTFY_URL pin and fell back to dispatch.env would push to an alias the rule forbids. Any other explicit address
    # (a test harness, a loopback set on purpose) is left as given.
    url = get("NTFY_URL", NTFY_HARDSET_URL)
    if _CONTAINER_HOST in url:
        url = url.replace(_CONTAINER_HOST, BOX_ADDRESS)
    return url

def ntfy_fallback_url() -> str:
    """Secondary ntfy endpoint (native fallback on :2587). Empty = disabled."""
    return get("NTFY_FALLBACK_URL", "")

def ntfy_token() -> str:
    return get("NTFY_TOKEN", "")

def operator_email() -> str:
    """Inbox destination for ntfy's X-Email relay (send(..., email=True)).
    2026-09-02: same address blog-substack-reminder.sh already delivers to
    -- a Gmail forwarder, not a mailbox itself (see memory: no Gmail for
    outbound, this is inbound-only)."""
    return get("OPERATOR_EMAIL", "csexecutiveservices@gmail.com")

def db_path() -> str:
    """The SQLite file behind the test-only sqlite backend. ~~Defaulted to
    /var/lib/corporatetraveldc/corporatetraveldc.db~~ -- 2026-10-20: no
    default (operator decision 2026-10-19: platform SQLite is retired and
    that file was destroyed; a default here could only re-create it).
    DISPATCH_DB must be set explicitly, which only tests do."""
    p = get("DISPATCH_DB", "").strip()
    if not p:
        raise RuntimeError(
            "DISPATCH_DB is not set and has no default: platform SQLite is retired "
            "(operator 2026-10-19). Production and the demo run on Postgres "
            "(DISPATCH_DB_BACKEND=postgres); SQLite is for the test suite only.")
    return p

def state_dir() -> str:
    return get("DISPATCH_STATE_DIR", "/var/lib/corporatetraveldc")

def trigger_dir() -> str:
    return get("DISPATCH_TRIGGER_DIR", "/run/corporatetraveldc/triggers")

def token_secret() -> str:
    return require("DISPATCH_TOKEN_SECRET")

def web_host() -> str:
    return get("DISPATCH_WEB_HOST", "127.0.0.1")

def web_port() -> int:
    return int(get("DISPATCH_WEB_PORT", "8000"))

def vip_watchlist_path() -> str:
    return get("VIP_WATCHLIST_PATH",
               "/var/lib/corporatetraveldc/vip_watchlist.txt")

def tailscale_domain_suffix() -> str:
    """Tailscale magic DNS suffix — used by Tier 1 auth."""
    return get("TAILSCALE_DOMAIN_SUFFIX", ".example.ts.net")

def runner_click_base() -> str:
    """
    Base URL for ntfy click-through links (common/ntfy_push.py TOPIC_CLICK).

    2026-08-03: defaults to the Tailscale hostname, not a public domain --
    ops.example.com was retired 2026-08-02 (see runner/main.py's
    _RETIRED_HOSTNAMES) and now hard-rejects requests, so every click-through
    still pointing at it was landing on a dead link, not just an insecure one.
    Override with NTFY_CLICK_BASE only for a deliberately public-facing
    deployment (the demo instance does not use this module at all -- it
    never imports common.ntfy_push, see src/demo/*.py).
    """
    return get("NTFY_CLICK_BASE", "https://corporatetraveldc-dispatch.tailxxxxxxx.ts.net")


def faa_notam_api_key() -> str:
    """FAA NOTAM API key — register free at https://api.faa.gov"""
    return get("FAA_NOTAM_API_KEY", "")

def amtrak_local_url() -> str:
    """URL of the local Amtrak tracker container. Empty string to disable."""
    return get("AMTRAK_LOCAL_URL", "http://host.containers.internal:8898")

def ops_plan_path() -> str:
    """Path to the operator-populated ops plan JSON file."""
    return get("OPS_PLAN_PATH",
               "/var/lib/corporatetraveldc/ops-plan.json")
