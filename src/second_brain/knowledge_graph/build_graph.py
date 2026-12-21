"""
second_brain.knowledge_graph.build_graph -- build the vault knowledge graph
from real [[wikilink]] structure.

Model (settled 2026-08-11 after the framing correction): Karpathy's LLM-Wiki
method already has native graph logic -- notes cross-reference each other
with [[wikilinks]] and Obsidian's Graph View renders the backlink network.
The vault's ingestion pipeline had only ever implemented the filed-markdown
half of that pattern (pre-retrofit census: see meta.organic_links), so the
companion module retrofit_links.py first RETROFITS genuine links into the
content (entity hub notes in 03-Entities/ + marked per-note link footers).
This builder then does the faithful thing: nodes are notes, edges are the
actual [[wikilinks]] now present in the markdown -- no invented relationship
types. Edges carry origin="organic" (link appears above the retrofit
marker, i.e. written by a human/agent in the note body) or
origin="retrofit" (added by retrofit_links.py), so the visualization can
show which structure was native and which was backfilled.

Why a standalone HTML viz when Obsidian Graph View exists: the vault is
WebDAV-hosted and consumed by agents and the operator's browser, not a
desktop Obsidian instance; the standalone page needs no app, works over any
static channel, and can be regenerated on a timer -- same rationale as the
demo-archiver giving visual/longitudinal lookup over otherwise
event-by-event-buried data.

Code lives in src/second_brain/knowledge_graph/. Generated files default
to /var/lib/corporatetraveldc/knowledge_graph/, the directory served by
the web API. Source files remain untouched. --out selects an alternate
destination without changing the live graph. Publishing a rendered copy
into the vault remains an explicit --push-vault action.

Access pattern (corrected 2026-09-03, see enumerate_vault()'s own comment
for the full root-cause): this module was only ever run by hand before
2026-09-03, always outside a container, where 127.0.0.1:8090 genuinely
reaches Nextcloud's loopback-bound WebDAV port directly. That path is
structurally unreachable from inside a container (the port is strictly
loopback-bound on the host, under any pasta flag) -- when actually
scheduled as a container (corporatetraveldc-knowledge-graph-compile.
container), it must go through the nginx vhost like every other
containerized second-brain script does (host.containers.internal:80,
Host-header spoofed to cloud.example.com, same pattern as
corporatetraveldc-second-brain-daily.container). The vhost's real
"extra business-root path segment" requirement is a trailing slash on
the bare business-root PROPFIND -- omit it and nginx 301s to the public
https:// URL regardless of which host/port the request arrived on,
which is what looked like "the public vhost is broken" before this was
actually run in the environment it's scheduled to run in. Credentials
come from webdav_client._auth(), i.e. the NEXTCLOUD_ADMIN_USER /
NEXTCLOUD_APP_PASSWORD pattern backed by
/etc/corporatetraveldc/dispatch-secrets.env. This module is read-only
(PROPFIND + GET); only retrofit_links.py writes.

Scope: every markdown note under the business root EXCEPT 00-Inbox/rss/
(3,300+ hash-named untriaged feed items -- not wiki content until triaged
into the garden), notepad/processed/ (archived duplicates of notes already
in the graph), and .internal-backups/.

Usage (env comes from dispatch.env/dispatch-secrets.env as usual):
    python3 -m second_brain.knowledge_graph.build_graph [--out DIR] [--json-only]

Outputs (default DIR = the live-served shared directory):
    graph.json        nodes/edges/meta as structured data
    vault-graph.html  self-contained interactive viz (template + inline data)
"""
import argparse
import gzip
import json
import logging
import os
import re
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

import psycopg
import requests

from second_brain import webdav_client
from second_brain.index_db import get_conn
from second_brain.knowledge_graph import layout
from second_brain.knowledge_graph.lexicon import SUBTYPE_OF

log = logging.getLogger(__name__)

_PKG_DIR = os.path.dirname(os.path.abspath(__file__))
_TEMPLATE = os.path.join(_PKG_DIR, "viz_template.html")
_LIVE_DIR = "/var/lib/corporatetraveldc/knowledge_graph"
# 2026-12-13: every run re-downloaded every curated note (6,366 GETs, ~25 min); under load one run passed the unit's
# 30-min TimeoutStartSec and was killed. The fetch now keeps a cache of note text keyed by the WebDAV ETag the
# enumeration already returns, and GETs only notes whose ETag changed. Kept OUTSIDE the served directory (only
# graph.json and vault-graph.html are served from _LIVE_DIR), mode 0600, and written only after a complete fetch.
_CACHE_PATH = "/var/lib/corporatetraveldc/knowledge_graph_cache/fetch-cache.json.gz"
_LAST_ETAGS: dict[str, str] = {}

WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
MARKER = "<!-- auto-wikilinks"
HUB_DIR = "03-Entities"
RSS_PREFIX = "00-Inbox/rss/"
SKIP_PREFIXES = (".internal-backups/", RSS_PREFIX,
                 "06-AI-Memory/notepad/processed/")
MD_EXT = ".md"


# ── WebDAV enumeration / fetch (read-only, localhost) ─────────────────────────

def _session() -> requests.Session:
    s = requests.Session()
    s.auth = webdav_client._auth()
    s.headers["Host"] = webdav_client.HOST_HEADER
    a = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8)
    s.mount("http://", a)
    return s


def enumerate_vault(sess: requests.Session) -> list[str]:
    """All file paths (relative to BUSINESS_ROOT) via one Depth:infinity
    PROPFIND -- the workaround path described in the module docstring.

    2026-09-03: root-caused the module docstring's "extra business-root
    path segment" bug precisely, while wiring the first-ever scheduled
    run of this script (previously only ever invoked by hand). It's a
    missing TRAILING SLASH: PROPFINDing the bare business-root path (no
    trailing slash) makes nginx's cloud.example.com vhost
    issue a 301 to the canonical public https:// URL regardless of which
    host/port the request actually arrived on (confirmed live: same 301
    whether hit via the public domain or host.containers.internal) --
    and requests' default allow_redirects=True follows it transparently,
    landing on a URL/auth context that then 401s. A trailing slash routes
    correctly with no redirect at all (confirmed live: 207 Multi-Status).
    fetch_all() below never hit this because it always PROPFINDs/GETs a
    real sub-path, never the bare root."""
    url = f"{webdav_client._base_url()}/{webdav_client.BUSINESS_ROOT}/"
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/><d:getetag/></d:prop>'
            '</d:propfind>')
    r = sess.request("PROPFIND", url, data=body, timeout=120,
                     headers={"Content-Type": "application/xml",
                              "Depth": "infinity"})
    r.raise_for_status()
    root = ET.fromstring(r.content)
    marker = (f"/remote.php/dav/files/{webdav_client.NEXTCLOUD_USER}/"
              f"{webdav_client.BUSINESS_ROOT}/")
    paths = []
    _LAST_ETAGS.clear()
    for resp in root.findall("{DAV:}response"):
        href = resp.find("{DAV:}href")
        rt = resp.find(".//{DAV:}resourcetype")
        is_dir = rt is not None and rt.find("{DAV:}collection") is not None
        if href is None or href.text is None or is_dir:
            continue
        h = requests.utils.unquote(href.text)
        if marker in h:
            rel = h.split(marker, 1)[1]
            paths.append(rel)
            et = resp.find(".//{DAV:}getetag")
            if et is not None and et.text and et.text.strip():
                _LAST_ETAGS[rel] = et.text.strip()
    return paths


def load_fetch_cache(path: str = "") -> dict[str, dict]:
    """{rel_path: {"etag": str, "text": str}} from the last complete fetch; {} when missing or unreadable."""
    path = path or _CACHE_PATH
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, EOFError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items()
            if isinstance(v, dict) and isinstance(v.get("etag"), str) and isinstance(v.get("text"), str)}


def save_fetch_cache(contents: dict[str, str], etags: dict[str, str], path: str = "") -> int:
    """Atomically write the cache (0600) for every fetched note that has an ETag; returns the entry count."""
    path = path or _CACHE_PATH
    data = {p: {"etag": etags[p], "text": t} for p, t in contents.items() if etags.get(p)}
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".fetch-cache-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=5) as f:
            f.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return len(data)


_FETCH_MAX_RETRIES = 2
_FETCH_RETRY_BACKOFF_S = 1.5


def fetch_all(sess: requests.Session, rel_paths: list[str],
              etags: dict[str, str] | None = None,
              cache: dict[str, dict] | None = None,
              save=None, save_every: int = 1000) -> dict[str, str]:
    """Fetch every vault file's content over WebDAV, 8-way concurrent.

    With etags (from enumerate_vault) and cache (load_fetch_cache), a note whose ETag matches its cached entry is
    taken from the cache and not fetched; a note with no ETag is always fetched. With save, it is called with
    everything gathered so far every save_every fetched notes, so a run killed by the unit's timeout still leaves the
    cache warmer for the next one (2026-12-14: the cold first run was killed at 30 min and saved nothing).

    2026-09-05 (real incident): _one() used to have no exception handling
    at all -- a single flaky file GET (requests.exceptions.ReadTimeout,
    among several hundred concurrent 8-way requests against Nextcloud)
    propagated straight out of ex.map()'s iteration and killed the ENTIRE
    multi-minute compile, discarding every file already successfully
    fetched. Confirmed live: an 8-minute run (462s) still failed on one
    bad request near the end, twice in a row -- not the "isolated network
    blip" it first looked like from a single failure alone. Now retries
    each individual file up to _FETCH_MAX_RETRIES times (short backoff)
    before giving up on JUST that one file -- same "log and skip, don't
    abort the batch" treatment already given to a non-200 status code
    below, just extended to cover a request that raises instead of
    returning a bad status."""
    from concurrent.futures import ThreadPoolExecutor

    base = f"{webdav_client._base_url()}/{webdav_client.BUSINESS_ROOT}"

    def _one(p: str) -> tuple[str, str | None]:
        last_exc: Exception | None = None
        for attempt in range(_FETCH_MAX_RETRIES + 1):
            try:
                r = sess.get(f"{base}/{requests.utils.quote(p)}", timeout=30)
            except requests.exceptions.RequestException as e:
                last_exc = e
                if attempt < _FETCH_MAX_RETRIES:
                    time.sleep(_FETCH_RETRY_BACKOFF_S * (attempt + 1))
                    continue
                log.warning(
                    "knowledge-graph fetch: %s failed after %d attempt(s), skipping "
                    "just this file (%s: %s)",
                    p, _FETCH_MAX_RETRIES + 1, type(last_exc).__name__, last_exc,
                )
                return p, None
            if r.status_code != 200:
                return p, None
            return p, r.content.decode("utf-8", "replace")
        return p, None  # unreachable, satisfies type checkers

    out: dict[str, str] = {}
    etags, cache = etags or {}, cache or {}
    todo = []
    for p in rel_paths:
        hit = cache.get(p)
        if etags.get(p) and hit and hit["etag"] == etags[p]:
            out[p] = hit["text"]
        else:
            todo.append(p)
    fetched = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        for p, text in ex.map(_one, todo):
            if text is not None:
                out[p] = text
                fetched += 1
                if save is not None and fetched % save_every == 0:
                    try:
                        save(out)
                    except OSError:
                        pass  # the cache only saves time
    return out


# ── Extraction helpers ────────────────────────────────────────────────────────

def note_title(path: str, text: str) -> str:
    m = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
    if m:
        return m.group(1).strip()[:80]
    return os.path.splitext(os.path.basename(path))[0]


def _frontmatter_field(text: str, key: str) -> str | None:
    m = re.search(rf"^{key}:\s*(.+)$", text[:2000], re.MULTILINE)
    return m.group(1).strip() if m else None


def _norm_target(raw: str) -> str:
    t = raw.strip().split("/")[-1]
    return re.sub(r"\.md$", "", t, flags=re.IGNORECASE).lower()


# ── Semantic layer overlay: concept nodes + concept/note edges ────────────────
# 2026-08-18: the semantic layer (second_brain.semantic, built independently
# on branch semantic-layer-2026-08-18) computes its own concept vocabulary
# and per-note concept assignments, materialized into the same index DB this
# module already knows how to read (INDEX_DB). This overlay folds that in as
# additional nodes/edges on the SAME graph the wikilink structure already
# produces, so the visualization and every consumer of graph.json see one
# graph, not two disconnected ones. Read-only (sqlite3 + second_brain.semantic
# .model.load()); does not touch the semantic layer's own compiled artifacts.

def _load_semantic(existing_note_ids: set[str], *, required: bool = False,
                   snapshot: dict | None = None) -> tuple[dict[str, dict], list[dict]]:
    """Returns (concept_nodes, concept_edges) to merge into build()'s graph.
    concept_nodes keyed like nodes (concept:<id>); concept_edges include both
    concept-to-concept (broader/related) and note-to-concept (tagged) edges.
    Silently returns (empty) if the semantic layer isn't available/compiled
    yet when required=False. The scheduled compiler requires the overlay:
    a database failure must preserve the prior served graph and fail the
    job, rather than publishing a graph stripped of semantic links."""
    try:
        from second_brain.semantic.model import load as load_semantic
    except ImportError:
        if required:
            raise
        return {}, []

    try:
        model = load_semantic()
    except Exception:
        if required:
            raise
        return {}, []

    concept_nodes: dict[str, dict] = {}
    concept_edges: list[dict] = []
    for c in model.concepts():
        cid = f"concept:{c.id}"
        concept_nodes[cid] = {
            "id": cid, "label": c.pref_label,
            "type": "concept", "subtype": c.facet,
            "definition": getattr(c, "definition", None),
        }
        if getattr(c, "broader", None):
            concept_edges.append({
                "source": cid, "target": f"concept:{c.broader}",
                "type": "broader_than", "origin": "semantic", "weight": 1,
            })
        for rel in getattr(c, "related", None) or []:
            concept_edges.append({
                "source": cid, "target": f"concept:{rel}",
                "type": "related_to", "origin": "semantic", "weight": 1,
            })
        if getattr(c, "in_domain", None):
            concept_edges.append({
                "source": cid, "target": f"concept:{c.in_domain}",
                "type": "in_domain", "origin": "semantic", "weight": 1,
            })

    # Note assignments and compile metadata come from one read-only snapshot.
    # Stream the assignments instead of buffering the whole result in libpq.
    prefix = f"{webdav_client.BUSINESS_ROOT}/"
    tag_acc: dict[tuple, dict] = {}
    try:
        with get_conn() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            meta = {r["key"]: r["value"] for r in conn.execute(
                "SELECT key,value FROM semantic_meta WHERE key IN ('compiled_at','compile_seq')").fetchall()}
            if required and not all(meta.get(key) for key in ('compiled_at', 'compile_seq')):
                raise RuntimeError("semantic layer has no successful compile metadata")
            cur = conn.cursor(name="knowledge_graph_concepts")
            cur.itersize = 1000
            try:
                cur.execute("SELECT path, concept_id, facet, rule FROM semantic_note_concepts")
                for row in cur:
                    path = row["path"]
                    relative = path[len(prefix):] if path.startswith(prefix) else path
                    note_id = f"note:{relative}"
                    cid = f"concept:{row['concept_id']}"
                    if note_id not in existing_note_ids or cid not in concept_nodes:
                        continue
                    key = (note_id, cid)
                    if key in tag_acc:
                        tag_acc[key]["weight"] += 1
                    else:
                        tag_acc[key] = {"source": note_id, "target": cid,
                                        "type": "concept_tag", "origin": "semantic",
                                        "facet": row["facet"], "rule": row["rule"], "weight": 1}
            finally:
                cur.close()
            if snapshot is not None and meta.get('compiled_at') and meta.get('compile_seq'):
                snapshot.update(semantic_compiled_at=meta['compiled_at'],
                                semantic_compile_seq=int(meta['compile_seq']))
    except psycopg.Error:
        if required:
            raise
        tag_acc.clear()

    if required and existing_note_ids and not tag_acc:
        raise RuntimeError("no semantic note links matched the curated graph; previous output preserved")

    concept_edges.extend(tag_acc.values())

    return concept_nodes, concept_edges


# ── Graph assembly: nodes = notes, edges = real wikilinks ─────────────────────

# 2026-12-21 (one governed scheme, pipeline stage 6): every edge also names its predicate as a CURIE from the
# scheme or a reused standard, beside the untyped "type" and "weight" the viewer and the layout use. New typed edges
# (origin "typed") come from the derivation rows of the semantic compile, the council pilot and front-matter
# supersedes lines. They are added AFTER the layout, so node positions do not change, and their layer starts off in
# the viewer (meta.layout.layers_off), so the page looks the same until a reader turns the layer on.
PREDICATE_PREFIXES = {
    "sb": "https://example.com/ns/second-brain/",
    "dct": "http://purl.org/dc/terms/",
    "prov": "http://www.w3.org/ns/prov#",
    "skos": "http://www.w3.org/2004/02/skos/core#",
}
EDGE_PREDICATES = {
    "wikilink": "dct:references",
    "broader_than": "skos:broader",
    "related_to": "skos:related",
    "in_domain": "sb:inDomain",
    "concept_tag": "dct:subject",
}
HUB_PREDICATE = "sb:member_of_hub"      # a wikilink whose target is an entity hub note
DERIVATION_PREDICATES = {"derives_from": "prov:wasDerivedFrom", "leans_on": "sb:leans_on",
                         "reutilizes": "sb:reutilizes"}
TYPED_LAYER = "edge:typed"
PILOT_TTL = os.environ.get("SEMANTIC_PILOT_TTL", "/var/lib/corporatetraveldc/semantic/pilot/councils.ttl")


def edge_predicate(edge: dict, nodes: dict[str, dict]) -> str:
    if edge.get("type") == "wikilink" and (nodes.get(edge.get("target")) or {}).get("type") == "hub":
        return HUB_PREDICATE
    return EDGE_PREDICATES.get(edge.get("type"), "")


def _load_typed_inputs() -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    """(derivation rows (path, relation, target), pilot derivation pairs (path, path)). Best effort: the
    graph never fails for want of these; an absent table or file gives no typed edges of that kind."""
    rows: list[tuple[str, str, str]] = []
    pairs: list[tuple[str, str]] = []
    try:
        with get_conn() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            for r in conn.execute(
                    "SELECT path, relation, target FROM semantic_note_derivations "
                    "WHERE kind = 'evidenced' AND relation IN ('derives_from', 'leans_on', 'reutilizes')").fetchall():
                rows.append((r["path"], r["relation"], r["target"]))
    except Exception as e:  # noqa: BLE001 -- best effort, logged by type only
        log.warning("knowledge-graph: no derivation rows for typed edges (%s)", type(e).__name__)
    try:
        from common import turtle_lite as tl
        with open(PILOT_TTL, encoding="utf-8") as f:
            triples, _ = tl.parse(f.read())
        cite = {s: o.value for s, p, o in triples
                if p == "http://purl.org/dc/terms/bibliographicCitation" and isinstance(o, tl.Literal)}
        for s, p, o in triples:
            if p == "http://www.w3.org/ns/prov#wasDerivedFrom" and s in cite and o in cite:
                pairs.append((cite[s], cite[o]))
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("knowledge-graph: council pilot not read for typed edges (%s)", type(e).__name__)
    return rows, pairs


def typed_edges(nodes: dict[str, dict], resolve: dict[str, str], contents: dict[str, str],
                derivation_rows, pilot_pairs) -> list[dict]:
    """Note-to-note typed edges. Pure: every input is given. Each edge names its predicate and its rule."""
    prefix = f"{webdav_client.BUSINESS_ROOT}/"

    def note_of(path: str) -> str | None:
        rel = path[len(prefix):] if path.startswith(prefix) else path
        nid = f"note:{rel}"
        return nid if nid in nodes else None

    acc: dict[tuple, dict] = {}

    def add(src: str | None, tgt: str | None, predicate: str, rule: str) -> None:
        if not src or not tgt or src == tgt:
            return
        key = (src, tgt, predicate)
        if key in acc:
            acc[key]["weight"] += 1
        else:
            acc[key] = {"source": src, "target": tgt, "type": "typed", "origin": "typed",
                        "predicate": predicate, "rule": rule, "weight": 1}

    for path, relation, target in derivation_rows:
        pred = DERIVATION_PREDICATES.get(relation)
        if pred:
            add(note_of(path), resolve.get(_norm_target(target)), pred, "provenance_section")
    for src_path, tgt_path in pilot_pairs:
        add(note_of(src_path), note_of(tgt_path), "prov:wasDerivedFrom", "council_pilot_named_input")
    for nid, node in nodes.items():
        if node.get("type") not in ("note", "hub"):
            continue
        text = contents.get(nid[len("note:"):], "")
        for key in ("supersedes", "replaces"):
            val = _frontmatter_field(text, key) if text.startswith("---") else None
            if val:
                add(nid, resolve.get(_norm_target(val.strip().strip('"[]'))), "sb:supersedes", "front_matter_" + key)
    return sorted(acc.values(), key=lambda e: (e["predicate"], e["source"], e["target"]))


def build(paths: list[str], contents: dict[str, str], *,
          require_semantic: bool = False, typed_inputs=None) -> dict:
    curated = [p for p in paths if p.endswith(MD_EXT)
               and not p.startswith(SKIP_PREFIXES)]

    nodes: dict[str, dict] = {}
    # resolution index: lowered basename and lowered H1 title -> node id
    resolve: dict[str, str] = {}
    for p in curated:
        text = contents.get(p, "")
        nid = f"note:{p}"
        is_hub = p.startswith(f"{HUB_DIR}/")
        label = note_title(p, text)
        if is_hub:
            subtype = (_frontmatter_field(text, "entity_type")
                       or SUBTYPE_OF.get(label, "entity"))
        else:
            subtype = p.split("/", 1)[0]
        nodes[nid] = {
            "id": nid, "label": label,
            "type": "hub" if is_hub else "note",
            "subtype": subtype,
            "source_file": f"{webdav_client.BUSINESS_ROOT}/{p}",
        }
        resolve.setdefault(_norm_target(os.path.basename(p)), nid)
        resolve.setdefault(label.lower(), nid)

    # edges from actual [[wikilinks]]; position vs the retrofit marker
    # decides origin (organic wiki structure vs backfilled)
    edge_acc: dict[tuple, dict] = {}
    organic_links = retrofit_links = unresolved = 0
    notes_with_links = 0
    for p in curated:
        text = contents.get(p, "")
        marker_pos = text.find(MARKER)
        found = list(WIKILINK_RE.finditer(text))
        if found:
            notes_with_links += 1
        for m in found:
            origin = ("retrofit" if marker_pos != -1 and m.start() > marker_pos
                      else "organic")
            if origin == "organic":
                organic_links += 1
            else:
                retrofit_links += 1
            tgt = resolve.get(_norm_target(m.group(1)))
            if not tgt or tgt == f"note:{p}":
                if not tgt:
                    unresolved += 1
                continue
            key = (f"note:{p}", tgt, origin)
            if key in edge_acc:
                edge_acc[key]["weight"] += 1
            else:
                edge_acc[key] = {"source": f"note:{p}", "target": tgt,
                                 "type": "wikilink", "origin": origin,
                                 "weight": 1}
    edges = list(edge_acc.values())

    # semantic layer overlay: concept nodes + concept/note edges, additive
    semantic_snapshot: dict = {}
    concept_nodes, concept_edges = _load_semantic(
        set(nodes.keys()), required=require_semantic, snapshot=semantic_snapshot)
    nodes.update(concept_nodes)
    edges.extend(concept_edges)

    # degree bookkeeping for meta (viz recomputes its own)
    deg: dict[str, int] = defaultdict(int)
    for e in edges:
        deg[e["source"]] += 1
        deg[e["target"]] += 1
    isolated = sum(1 for nid in nodes if deg[nid] == 0)

    # 2026-12-19 (graph v3 stage 1): the layout is computed here, once, so the browser only draws
    for e in edges:
        pred = edge_predicate(e, nodes)
        if pred:
            e["predicate"] = pred

    node_list = list(nodes.values())
    t_layout = time.perf_counter()
    layout_meta = layout.compute_layout(node_list, edges, layers_off=(TYPED_LAYER,))
    layout_meta["seconds"] = round(time.perf_counter() - t_layout, 3)

    # The typed inputs read the database and the volume, so only the scheduled build (require_semantic) loads them;
    # a test or an ad hoc build passes typed_inputs or gets none.
    if typed_inputs is None:
        typed_inputs = _load_typed_inputs() if require_semantic else ([], [])
    rows, pairs = typed_inputs
    typed = typed_edges(nodes, resolve, contents, rows, pairs)
    edges.extend(typed)
    by_pred: dict[str, int] = defaultdict(int)
    for e in edges:
        if e.get("predicate"):
            by_pred[e["predicate"]] += 1

    return {
        "meta": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "vault_root": webdav_client.BUSINESS_ROOT,
            "semantic_concept_nodes": len(concept_nodes),
            "semantic_concept_edges": len(concept_edges),
            "semantic_note_links": sum(e["type"] == "concept_tag" for e in concept_edges),
            **semantic_snapshot,
            # 2026-08-12: base for the "Open in Nextcloud" deep-link on each
            # node in the viz -- always the public web vhost (not whatever
            # NEXTCLOUD_WEBDAV_BASE happens to be pointed at for this build
            # run, e.g. the 127.0.0.1:8090 local-bypass override), since
            # this is a link a human clicks in a browser.
            "nextcloud_web_base": "https://cloud.example.com",
            # 2026-08-12: found live -- this vhost only routes the WebDAV
            # API (/remote.php/dav/...), NOT the Nextcloud web UI itself
            # (/, /index.php, /apps/files/ all 404 -- deliberately narrow
            # public surface, same posture as the root-PROPFIND WAF block).
            # The viz's "Open in Nextcloud" link was built against
            # nextcloud_web_base + /apps/files/, which 404'd for real on a
            # live click-through. A direct WebDAV GET to a known file path
            # DOES resolve (401 -- auth required, not 404), so that's the
            # link that actually works; the browser will prompt for the
            # operator's own Nextcloud credentials.
            # 2026-08-12 (rev 4): both the Files-app link and a direct
            # WebDAV-GET link failed on a real browser click -- Nextcloud's
            # own CSRF "strict cookie" middleware rejects unauthenticated
            # top-level navigations to the DAV endpoint, and there's no
            # login page on that vhost to ever set that cookie. Routing
            # through our own backend (GET /api/v1/vault/file, web/main.py)
            # fixes that -- but rev 3's fallback here was ALSO wrong: it
            # hardcoded dispatch-runner.example.com, which
            # cloudflared/config.yml documents explicitly as the PUBLIC
            # ROLLING DEMO hostname, not the real internal instance. Real
            # internal access is Tailscale-only
            # (corporatetraveldc-dispatch.tailxxxxxxx.ts.net) with no stable
            # public HTTPS hostname of its own. The viz template now prefers
            # a same-origin RELATIVE link whenever it detects it's iframed
            # (the normal PWA case -- inherits whatever host is actually
            # serving the PWA, internal or demo, no hardcoding needed at
            # all); this absolute URL is only the fallback for the
            # standalone vault-hosted copy (opened outside the PWA, e.g. a
            # locally synced file) -- Tailscale hostname since that's the
            # real instance, not the demo.
            "file_open_base": "https://corporatetraveldc-dispatch.tailxxxxxxx.ts.net/api/dispatch/api/v1/vault/file?path=",
            "builder": "second_brain.knowledge_graph.build_graph",
            "curated_notes": len(curated),
            "node_count": len(nodes),
            "edge_count": len(edges),
            "organic_links": organic_links,
            "retrofit_links": retrofit_links,
            "unresolved_links": unresolved,
            "notes_with_links": notes_with_links,
            "isolated_notes": isolated,
            "excluded": list(SKIP_PREFIXES),
            "layout": layout_meta,
            "typed_edges": len(typed),
            "predicates": dict(sorted(by_pred.items())),
            "predicate_prefixes": PREDICATE_PREFIXES,
        },
        "nodes": node_list,
        "edges": edges,
    }


def render_html(graph: dict, out_path: str) -> None:
    with open(_TEMPLATE, encoding="utf-8") as f:
        template = f.read()
    payload = json.dumps(graph, separators=(",", ":"))
    # </script> inside data would break the inline block; escape defensively.
    payload = payload.replace("</", "<\\/")
    html = template.replace("/*__GRAPH_DATA__*/null", payload)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)


def publish_graph(graph: dict, out_dir: str, *, json_only: bool = False) -> None:
    """Finish every render before replacing a served file.

    Each replacement is atomic on the destination filesystem; the two files
    are not a multi-file transaction. JSON is published last so metadata does
    not claim a completed generation before its HTML replacement succeeds.
    Failures propagate to systemd rather than silently serving stale output
    behind a successful unit result. No writes to the source package tree.
    """
    os.makedirs(out_dir, exist_ok=True)
    staged: list[tuple[str, str]] = []
    try:
        def temporary(name: str) -> str:
            fd, path = tempfile.mkstemp(prefix=f".{name}.", dir=out_dir)
            os.close(fd)
            staged.append((path, os.path.join(out_dir, name)))
            return path

        json_path = temporary("graph.json")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(graph, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        if not json_only:
            html_path = temporary("vault-graph.html")
            render_html(graph, html_path)
            with open(html_path, "rb") as f:
                os.fsync(f.fileno())
        # Preserve the prior access mode; initial installation matches the
        # regular artifact convention (0644 filtered by the caller's umask).
        for path, destination in staged:
            if os.path.exists(destination):
                os.chmod(path, os.stat(destination).st_mode & 0o777)
            else:
                current_umask = os.umask(0)
                os.umask(current_umask)
                os.chmod(path, 0o644 & ~current_umask)
        for path, destination in reversed(staged):
            os.replace(path, destination)
    finally:
        for path, _ in staged:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass


# 2026-12-16: the graph takes its semantic edges from the last committed semantic compile. From 12-14 11:41Z the
# compile failed on every run, and this job kept "succeeding" for two days: edges frozen at 18,921 while new notes
# piled up as isolated nodes. The graph is still published (the notes are current), but the run now fails -- and so
# notifies -- when its semantic input is older than SEMANTIC_STALE_HOURS (default 13 h: the compile is scheduled
# four times a day, so this means at least two missed compiles in a row).
SEMANTIC_STALE_HOURS_DEFAULT = 13.0


def semantic_staleness_hours(meta: dict, now: "datetime | None" = None) -> "float | None":
    """Hours since the semantic compile the graph was built from; None when the graph carries no compile time."""
    from datetime import datetime, timezone
    raw = meta.get("semantic_compiled_at")
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return (now - ts).total_seconds() / 3600.0


def _stale_limit_hours() -> float:
    try:
        v = float(os.environ.get("SEMANTIC_STALE_HOURS", SEMANTIC_STALE_HOURS_DEFAULT))
        return v if v > 0 else SEMANTIC_STALE_HOURS_DEFAULT
    except ValueError:
        return SEMANTIC_STALE_HOURS_DEFAULT


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=_LIVE_DIR,
                        help="output directory (default: the live-served shared directory)")
    parser.add_argument("--json-only", action="store_true",
                        help="skip the HTML render")
    parser.add_argument("--push-vault", action="store_true",
                        help="also push the rendered HTML into the vault "
                             "itself (04-Syntheses/vault-graph.html) via "
                             "webdav_client.put(), so it's reachable "
                             "directly through Nextcloud, not just as a "
                             "repo build artifact. Deliberately opt-in, "
                             "not automatic -- see module docstring.")
    args = parser.parse_args()

    sess = _session()
    paths = enumerate_vault(sess)
    md = [p for p in paths if p.endswith(MD_EXT)
          and not p.startswith(SKIP_PREFIXES)]
    if not md:
        print("knowledge-graph: no curated notes enumerated; previous output preserved",
              file=sys.stderr)
        return 1
    print(f"vault: {len(paths)} files, fetching {len(md)} curated markdown",
          flush=True)
    etags = dict(_LAST_ETAGS)
    cache = load_fetch_cache() if etags else {}
    saver = (lambda got: save_fetch_cache(got, etags)) if etags else None
    contents = fetch_all(sess, md, etags, cache, saver)
    reused = sum(1 for p in md if etags.get(p) and cache.get(p, {}).get("etag") == etags[p])
    print(f"fetched {len(contents)} readable notes ({reused} unchanged, from the cache)", flush=True)
    missing = len(set(md) - contents.keys())
    if missing:
        if saver is not None:
            try:
                saver(contents)
            except OSError:
                pass
        print(f"knowledge-graph: incomplete fetch ({missing} of {len(md)} notes missing); "
              "previous output preserved", file=sys.stderr)
        return 1

    if etags:
        try:
            save_fetch_cache(contents, etags)
        except OSError as e:  # the cache only saves time; a failed write never fails the compile
            print(f"knowledge-graph: fetch cache not saved ({type(e).__name__})", file=sys.stderr)

    try:
        graph = build(paths, contents, require_semantic=True)
    except psycopg.errors.LockNotAvailable:
        # 2026-12-14 (17:40Z): a running semantic compile holds its tables from its TRUNCATE to its commit, so the
        # overlay read waited out lock_timeout and the job failed. Deferred, not failed: the served graph is kept and
        # the .path unit rebuilds the graph as soon as that compile commits (the timer covers a compile that fails).
        print("knowledge-graph: the semantic compile is running and holds the semantic tables; previous output "
              "preserved, the graph rebuilds when the compile commits", file=sys.stderr)
        return 0
    publish_graph(graph, args.out, json_only=args.json_only)
    m = graph["meta"]
    print(f"graph.json: {m['node_count']} nodes, {m['edge_count']} edges "
          f"(links: {m['organic_links']} organic, "
          f"{m['retrofit_links']} retrofit, {m['unresolved_links']} "
          f"unresolved; {m['isolated_notes']} isolated notes)")
    lay = m.get("layout") or {}
    print(f"graph layout: computed on the box in {lay.get('seconds')} s; {lay.get('groups')} groups around "
          f"{lay.get('anchors')} anchors, {lay.get('unanchored')} unanchored nodes in {lay.get('layer_clusters')} "
          f"layer clusters")

    if not args.json_only:
        html_path = os.path.join(args.out, "vault-graph.html")
        print(f"wrote {html_path}")

        if args.push_vault:
            # webdav_client.put() always writes through NEXTCLOUD_WEBDAV_BASE
            # as currently set -- fine here since this write targets a
            # normal subfolder, not the root PROPFIND path this module's
            # own enumerate_vault() has to work around.
            with open(html_path, encoding="utf-8") as f:
                html = f.read()
            vault_path = f"{webdav_client.BUSINESS_ROOT}/04-Syntheses/vault-graph.html"
            webdav_client.put(vault_path, html)
            print(f"pushed to vault: {vault_path}")

    age = semantic_staleness_hours(m)
    if age is not None and age > _stale_limit_hours():
        print(f"knowledge-graph: STALE semantic input: the last committed semantic compile is {age:.1f} h old "
              f"(limit {_stale_limit_hours():.0f} h). The graph is published, but its semantic edges are frozen at "
              "that compile; fix the semantic compile.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
