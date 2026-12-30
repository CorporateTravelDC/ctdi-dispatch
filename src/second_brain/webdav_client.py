"""
second_brain.webdav_client -- shared WebDAV client for writing into the
Nextcloud second-brain vault. Extracted 2026-07-22 from the ad hoc scripts
used to build the corporatetraveldc/ business root and PARA folder
scaffolding, so the daily/weekly/manual/RSS ingestion paths share one
tested implementation instead of copy-pasted ones.

Never prints the password. Uses the same app-password secrets file and
Host-header-spoofing approach as second_brain.index_db (Nextcloud validates
Host against trusted_domains even for loopback requests).

2026-08-08: the vault/account split (Option B) was EXECUTED. The vault now
lives under a dedicated non-admin "corporatetraveldc" Nextcloud account. The
business folder stays nested (BUSINESS_ROOT="corporatetraveldc"), so the live
DAV path is files/corporatetraveldc/corporatetraveldc/ -- i.e. only the account
changed, not the folder layout. Because this module is entirely env-driven
(NEXTCLOUD_ADMIN_USER), NO code change was needed: the cutover was a pure env
flip in dispatch.env (NEXTCLOUD_ADMIN_USER=corporatetraveldc) + a fresh
app-password for that account in dispatch-secrets.env.
(The earlier 2026-08-06 note about a "flattened BUSINESS_ROOT" split that was
drafted-but-never-run is superseded: we deliberately kept the folder nested and
only swapped the account, which is why the same code path serves both eras.)

2026-08-09: NEXTCLOUD_ADMIN_USER's silent "operator" default was removed (see
_require_nextcloud_user() below) after it caused a real incident: an ad hoc
interactive run of second_brain.remember without dispatch.env sourced wrote a
genuine vault note to operator's (retired) account instead of corporatetraveldc's,
with no error anywhere -- the write succeeded, the read-back succeeded, it just
silently went to the wrong account. Recovered by hand (copied the file into
the correct account's data dir, removed the stray copy, occ files:scan on
both). Now raises immediately at import if the env var isn't set, rather than
guessing which account you meant.
"""
import os
import time
import urllib.parse
from xml.etree import ElementTree as ET

import requests

def _require_nextcloud_user() -> str:
    """No silent fallback (2026-08-09 postmortem): a `NEXTCLOUD_ADMIN_USER`-less
    interactive/ad hoc invocation of this module used to default to "operator" --
    the account, RETIRED 2026-08-08 by the vault/account split -- and silently
    wrote a real vault note there instead of the current corporatetraveldc
    account. The write itself succeeded (no error anywhere), so nothing caught
    it; the note only turned up missing when someone went looking for it in
    the UI. Fail loudly at import time instead: production containers already
    get this from dispatch.env's EnvironmentFile, so this only ever fires for
    the ad hoc case that needs it."""
    user = os.environ.get("NEXTCLOUD_ADMIN_USER")
    if not user:
        raise RuntimeError(
            "NEXTCLOUD_ADMIN_USER is not set. This used to silently default to "
            "the retired 'operator' account (see this function's docstring for why "
            "that's exactly the failure mode being avoided) -- source "
            "/etc/corporatetraveldc/dispatch.env, or export "
            "NEXTCLOUD_ADMIN_USER=corporatetraveldc explicitly, before importing "
            "second_brain.webdav_client."
        )
    return user


def _default_webdav_base() -> str:
    """Pick a base URL that works for THIS process, host or container.

    2026-09-22. The old unconditional default was
    http://127.0.0.1:8090/... , which is correct on the host and silently
    wrong inside a container, where 127.0.0.1 is the container's own
    loopback. That cost knowledge-graph-compile every run for ~3 weeks
    ("[Errno 111] Connection refused") and would have cost audit_log_archive
    its first real run in November, because both were verified on the host
    where the default happens to be right.

    A single configured value cannot fix this -- measured 2026-09-22:
      127.0.0.1:8090            host OK,  container unreachable
      host.containers.internal  host n/a, container OK
      cloud.example.com   401 from BOTH, even with a valid app
                                password -- external WebDAV auth is refused,
                                so the public URL is not a shared option.
    Setting one global in dispatch.env therefore breaks whichever side it
    was not written for, and dispatch.env is sourced by host processes too.

    So the default is resolved per-process instead. An explicit
    NEXTCLOUD_WEBDAV_BASE always wins, so the 21 Quadlets that already set
    one are unaffected; this only replaces the fallback that was previously
    wrong half the time.
    """
    env = os.environ.get("NEXTCLOUD_WEBDAV_BASE")
    if env:
        return env
    # 2026-10-29: the Podman host alias timed out following uplink failure.
    # Tailnet nginx was verified from inside the web container. Host callers
    # retain loopback, and an explicit deployment override still wins.
    # /run/.containerenv is podman's own marker; /.dockerenv covers the
    # docker-compatible case. Checking the filesystem rather than trying to
    # resolve a hostname keeps this free and side-effect-less at import time.
    in_container = os.path.exists("/run/.containerenv") or os.path.exists("/.dockerenv")
    if in_container:
        return "http://100.x.x.x:80/remote.php/dav/files"
    return "http://127.0.0.1:8090/remote.php/dav/files"


WEBDAV_BASE = _default_webdav_base()
NEXTCLOUD_USER = _require_nextcloud_user()
_SECRETS_FILE = os.environ.get(
    "NEXTCLOUD_SECRETS_FILE",
    "/etc/corporatetraveldc/dispatch-secrets.env",
)
HOST_HEADER = "cloud.example.com"
BUSINESS_ROOT = "corporatetraveldc"

_DAV_NS = "{DAV:}"


def _load_password() -> str | None:
    """Prefer the NEXTCLOUD_APP_PASSWORD env var (how every container-invoked
    skill gets it -- threaded via the same EnvironmentFile=dispatch-secrets.env
    every other Quadlet already uses), falling back to reading the secrets
    file directly for host-direct invocation (e.g. `python3 -m
    second_brain.index_db --scan` run straight over SSH, matching how this
    module has been used since 2026-07-20). Never prints the value either way.
    """
    env_pw = os.environ.get("NEXTCLOUD_APP_PASSWORD")
    if env_pw:
        return env_pw
    if not os.path.exists(_SECRETS_FILE):
        return None
    with open(_SECRETS_FILE) as f:
        for line in f:
            line = line.strip()
            if line.startswith("NEXTCLOUD_APP_PASSWORD="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def _auth() -> tuple[str, str]:
    pw = _load_password()
    if not pw:
        raise RuntimeError(f"could not read NEXTCLOUD_APP_PASSWORD from {_SECRETS_FILE}")
    return (NEXTCLOUD_USER, pw)


def _base_url() -> str:
    return f"{WEBDAV_BASE}/{NEXTCLOUD_USER}"


def _url(rel_path: str) -> str:
    """Percent-encoded URL for a decoded vault path. 2026-11-12: paths were
    sent raw, so a '#' or '?' in a note name became a fragment/query and a
    PUT of '#CTDI ....md' landed on its parent folder (409 Conflict)."""
    return f"{_base_url()}/{urllib.parse.quote(rel_path.strip('/'), safe='/')}"


def mkcol(rel_path: str) -> int:
    """Create a single folder. 201 = created, 405 = already exists (both fine)."""
    url = _url(rel_path)
    r = requests.request("MKCOL", url, auth=_auth(), headers={"Host": HOST_HEADER}, timeout=15)
    return r.status_code


# 2026-12-30: folders this process made (201) or found (405) in the last _FOLDER_TTL_S seconds. mkdirs sent one
# MKCOL for every ancestor of every file, about 8 a vault note; under load Nextcloud took seconds each, and the
# handoff mirror spent its 600 s limit on MKCOLs. Any other answer is asked again. The TTL keeps a long-lived
# process (the web service) from trusting a folder that someone has since removed.
_FOLDER_TTL_S = 600.0
_FOLDERS_SEEN: dict[str, float] = {}


def mkdirs(rel_path: str) -> None:
    """Create every ancestor folder of rel_path that doesn't already exist."""
    parts = rel_path.strip("/").split("/")
    acc: list[str] = []
    for part in parts:
        acc.append(part)
        folder = "/".join(acc)
        seen = _FOLDERS_SEEN.get(folder)
        if seen is not None and time.monotonic() - seen < _FOLDER_TTL_S:
            continue
        if mkcol(folder) in (201, 405):
            _FOLDERS_SEEN[folder] = time.monotonic()


# 2026-12-23 (operator: every file the platform writes carries the front-matter title rule): a Markdown note
# written as text gets a title through common.frontmatter.ensure_title -- a real title is kept, a missing one is
# derived from the note (heading, subject, first sentence; draft.<task>.<stamp> only as the last resort) and marked
# title_generated: true. The body is never changed. Bytes are written as given (binaries, archives, verbatim copies:
# a caller that wants the rule for bytes decodes first). ensure_title=False opts a caller out.
def _with_title(rel_path: str, content: str | bytes, ensure_title: bool) -> str | bytes:
    if not ensure_title or not isinstance(content, str) or not rel_path.lower().endswith(".md"):
        return content
    try:
        from common import frontmatter
    except ImportError:          # a caller without the common package on its path writes as before
        return content
    try:
        content = frontmatter.ensure_title(content, task=rel_path.rsplit("/", 2)[-2] if "/" in rel_path else None)
    except Exception:            # noqa: BLE001 -- the title rule never blocks a write
        return content
    # 2026-12-23 (operator: every note carries its front matter, so the vocabulary gaps close): the note's sb:
    # concepts from the one governed scheme, the same rules as the semantic compile (note_concepts.py), marked
    # concepts_inferred: true. An author's own `concepts:` is kept. FRONTMATTER_CONCEPTS=0 turns this off.
    try:
        from second_brain.semantic import note_concepts
        if note_concepts.enabled():
            content = note_concepts.ensure_concepts(content, rel_path)
    except Exception:            # noqa: BLE001 -- the concept rule never blocks a write either
        pass
    return content


def put(rel_path: str, content: str | bytes, content_type: str = "text/markdown", ensure_title: bool = True) -> int:
    """Write a file, creating parent folders as needed."""
    rel_path = rel_path.strip("/")
    content = _with_title(rel_path, content, ensure_title)
    if "/" in rel_path:
        mkdirs(rel_path.rsplit("/", 1)[0])
    if isinstance(content, str):
        content = content.encode("utf-8")
    url = _url(rel_path)
    r = requests.request(
        "PUT", url, auth=_auth(), data=content,
        headers={"Host": HOST_HEADER, "Content-Type": content_type},
        timeout=30,
    )
    r.raise_for_status()
    return r.status_code


class AlreadyExists(Exception):
    """put_create_only: the target already exists (HTTP 412)."""


def put_create_only(rel_path: str, content: str | bytes, content_type: str = "text/markdown",
                    ensure_title: bool = True) -> int:
    """Create a file, never overwrite one (2026-10-04, shared workspace):
    If-None-Match: * makes the server refuse with 412 when the path exists,
    atomically on its side -- no check-then-write race. A Markdown text note gets the title rule (see put)."""
    rel_path = rel_path.strip("/")
    content = _with_title(rel_path, content, ensure_title)
    if "/" in rel_path:
        mkdirs(rel_path.rsplit("/", 1)[0])
    if isinstance(content, str):
        content = content.encode("utf-8")
    url = _url(rel_path)
    r = requests.request(
        "PUT", url, auth=_auth(), data=content,
        headers={"Host": HOST_HEADER, "Content-Type": content_type, "If-None-Match": "*"},
        timeout=30,
    )
    if r.status_code == 412:
        raise AlreadyExists(rel_path)
    r.raise_for_status()
    return r.status_code


def get(rel_path: str) -> bytes | None:
    """Fetch a file's content. Returns None if not found (404)."""
    url = _url(rel_path)
    r = requests.get(url, auth=_auth(), headers={"Host": HOST_HEADER}, timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.content


def delete(rel_path: str) -> int:
    """Delete a file or folder (recursive for folders, standard WebDAV DELETE
    semantics). 204/200 = deleted, 404 = already absent (both treated as
    success by the caller if desired). No move/rename verb exists in this
    module or in WebDAV itself as a single atomic op across arbitrary paths
    -- relocations are GET+PUT+DELETE at the call site, not here."""
    url = _url(rel_path)
    r = requests.request("DELETE", url, auth=_auth(), headers={"Host": HOST_HEADER}, timeout=15)
    return r.status_code


def list_files(rel_path: str = "") -> list[dict]:
    """List files (not folders) directly under rel_path (depth 1, non-recursive)."""
    # 2026-10-06: collections end in '/' and redirects are never followed --
    # the cloud. vhost 301s a slashless collection to another host, requests
    # drops Authorization on that hop and the result is a misleading 401
    # (root cause of the silent second-brain-index-scan failure; index_db.py).
    url = _url(rel_path).rstrip("/") + "/"
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<d:propfind xmlns:d="DAV:"><d:prop><d:getcontentlength/>'
            '<d:getlastmodified/><d:resourcetype/></d:prop></d:propfind>')
    r = requests.request(
        "PROPFIND", url, auth=_auth(), data=body,
        headers={"Host": HOST_HEADER, "Content-Type": "application/xml", "Depth": "1"},
        timeout=15, allow_redirects=False,
    )
    if 300 <= r.status_code < 400:
        raise requests.exceptions.HTTPError(
            f"{r.status_code} redirect to {r.headers.get('Location')!r} for {url}", response=r)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    marker = f"/remote.php/dav/files/{NEXTCLOUD_USER}/"
    results = []
    for resp in root.findall(f"{_DAV_NS}response"):
        href_el = resp.find(f"{_DAV_NS}href")
        if href_el is None or href_el.text is None:
            continue
        href = requests.utils.unquote(href_el.text)
        if marker not in href:
            continue
        item_path = href.split(marker, 1)[1]
        if not item_path or item_path.rstrip("/") == rel_path.rstrip("/"):
            continue
        propstat = resp.find(f"{_DAV_NS}propstat")
        if propstat is None:
            continue
        prop = propstat.find(f"{_DAV_NS}prop")
        resourcetype = prop.find(f"{_DAV_NS}resourcetype")
        is_dir = resourcetype is not None and resourcetype.find(f"{_DAV_NS}collection") is not None
        if is_dir:
            continue
        results.append({"path": item_path})
    return results
