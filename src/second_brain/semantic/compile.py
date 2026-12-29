"""
second_brain.semantic.compile -- materialise the semantic layer into the live
vault index, and assign concepts to real notes.

WHY MATERIALISE AT ALL
----------------------
model.py already answers every semantic question in Python. Compiling the same
answers into tables in the corporatetraveldc-pgsql Postgres instance
(pg_schema/0055_second_brain_index.sql -- moved from a standalone SQLite file
2026-09-19, docs/POSTGRES_MIGRATION.md sec2) buys the one thing a Python API
cannot: consumption by things that are not Python. A shell script, a future
Rust rewrite, a Grafana panel, a different vendor's agent, or a plain `psql`
one-liner from an SSH session can all join `semantic_note_concepts` against
`vault_notes_fulltext` with no import, no dependency, and no knowledge that
this package exists. That is what makes the layer interoperable rather than
merely shared.

It also makes the metric definitions in ontology.json executable: several of
them are SQL over these tables, so "notes by domain" stops being a thing each
consumer re-derives (differently) and becomes one governed query.

TABLES WRITTEN (all prefixed semantic_, all TRUNCATEd and rewritten every compile)
-----------------------------------------------------------------------------------
  semantic_meta             one row per compile: version, timestamp, counts
  semantic_facets           the concept schemes
  semantic_concepts         id, facet, pref_label, definition, broader,
                            in_domain, source, entity_subtype
  semantic_labels           concept_id -> surface form (pref/alt), normalized
  semantic_relations        concept_id -> related concept (typed edges)
  semantic_agents           producing skills/agents and their authority
  semantic_metrics          governed metric definitions incl. their SQL
  semantic_note_concepts    path -> concept, WITH the rule and evidence that
                            produced it (this is the audit trail; a wrong
                            assignment is debuggable, not mysterious)
  semantic_unmapped_tags    live tags no concept claims -- the governance
                            backlog, surfaced rather than swallowed
  semantic_note_instance_refs  path -> real flight/train instance a note
                            references (2026-09-20, geometric reasoning
                            Phase 0), regex-extracted, with resolved
                            lat/lon where live position data exists

Full TRUNCATE-and-rewrite rather than incremental upsert is deliberate: the
compile is a pure function of (ontology.json, lexicon.py, current index
contents), it runs well under a second against Postgres on the real
5,700+-document index, and rebuilding removes any chance of a stale
assignment surviving a vocabulary change. It writes ONLY semantic_* tables
and never touches vault_documents, vault_notes_fulltext or vault_links, so
a compile can never damage the vault index it reads.

WHY THE ASSIGNMENT IS DETERMINISTIC
-----------------------------------
No embeddings, no LLM classification. Every assignment is a literal match of a
normalized string against a declared surface form, a path prefix, or an ingest
method, plus transitive closure over broader/in_domain. Same standing bias as
lexicon.py and retrofit_links.py (docs/SECOND_BRAIN_STATUS.md): reviewable,
reproducible, and identical on identical input forever. Every row records
`rule` and `evidence` so a human can audit exactly why a note was filed.

Usage:
    python3 -m second_brain.semantic --compile
"""
from __future__ import annotations

import json
import logging
import math
import os
import bisect
import re
import sys
import time
from itertools import count, islice
import sqlite3  # only for isinstance() in _create_schema()'s test-double branch -- see its docstring
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import psycopg

from common import db_backend
from second_brain.semantic.model import SemanticModel, load, normalize

# 2026-09-19: the vault index (and this semantic layer materialized on top
# of it) moved from a standalone SQLite file to the corporatetraveldc-pgsql
# Postgres instance (pg_schema/0055_second_brain_index.sql) --
# docs/POSTGRES_MIGRATION.md sec2's JOIN exception (geometric reasoning
# needs to JOIN semantic_note_derivations against flight/vault data; see
# db_backend.py's REFERENCE_TABLES comment for the same reasoning applied
# to the dispatch write path). _connect() below now wraps
# common.db_backend.pg_conn() directly -- NOT second_brain.index_db.get_conn(),
# on purpose: index_db raises RuntimeError at import time when
# NEXTCLOUD_ADMIN_USER is unset, and this module must stay usable with no
# credentials in the environment, same constraint as always.
INDEX_DB = os.environ.get(
    "SECOND_BRAIN_INDEX_DB",
    "/var/lib/corporatetraveldc/second_brain_index.db",
)  # vestigial (no longer read by _connect()); kept for anything still importing it for display/logging.

# Raw feed intake. Excluded from "curated" everywhere, because 4,540 of the
# vault's 5,706 documents live here and including them makes every corpus-level
# number describe an RSS reader instead of a second brain.
RSS_PREFIX_FRAGMENT = "/00-Inbox/rss/"

_TABLES = (
    "semantic_meta", "semantic_facets", "semantic_concepts", "semantic_labels",
    "semantic_relations", "semantic_agents", "semantic_metrics",
    "semantic_note_concepts", "semantic_unmapped_tags", "semantic_note_derivations",
    "semantic_note_instance_refs",
)

# Geometric reasoning Phase 0 (docs/GEOMETRIC_REASONING_DESIGN_2026-09-17.md).
# Default matches the design doc's own worked example ("threshold 25km/30min").
# Same config.get(...)-style env-var override as AMTRAK_CORE_ROUTES/
# AMTRAK_REGIONAL_STATIONS (src/poller/fetchers/amtrak.py) -- no hardcoded
# km constant baked into assign_geometry() itself.
def _geo_proximity_radius_km() -> float:
    try:
        return float(os.environ.get("GEO_PROXIMITY_RADIUS_KM", "25").strip())
    except (TypeError, ValueError):
        return 25.0


GEO_TIME_WINDOW_MIN = 30  # sibling-scaled from the disruption-digest's days=30 (decision #2)

# ICAO callsign shape: 3-letter airline prefix + 1-4 digit flight number,
# optional trailing letter (some codeshares/cargo append one, e.g. "179G"
# seen live in flight_events.flight_num). The full (airline, flight_num)
# pair is validated against flight_events' REAL live rows at call time
# (_valid_flight_pairs() below), not a hardcoded list and not prefix-only
# (2026-09-20: prefix-only validation let 'MAX8'/'NEW269' through as false
# positives -- see _valid_flight_pairs()'s docstring) -- this is what keeps
# the regex from matching arbitrary 3-letter+digits text (acronyms, model
# numbers, etc.) as a false positive flight reference.
_CALLSIGN_RE = re.compile(r"\b([A-Z]{3})\s?(\d{1,4}[A-Z]?)\b")

# Matches this platform's own existing convention for naming a train in text
# (see src/poller/skills/transport_pattern_digest.py: f"Train {x['train_number']}"),
# not the design doc's illustrative "AMTK2157" -- checked live, "AMTK"-prefixed
# train identifiers are not how this codebase actually renders them anywhere.
_TRAIN_RE = re.compile(r"\btrain\s+(\d{1,4})\b", re.IGNORECASE)

# Vessels: the platform's one written convention, "MMSI <9 digits>"
# (transport_pattern_digest.py's vessel lines, poller watchlist summaries).
# Identity by MMSI only, never by name (docs/VESSEL_PARITY_SPEC_2026-09-23.md);
# AIS identity is self-reported, so a vessel position is evidence, not proof.
_VESSEL_RE = re.compile(r"\bMMSI\s+(\d{9})\b")

# Drones: "UAS <id>" / "UAS ID <id>" / "UAS: <id>" (utm_watcher's alert title
# form). The id must carry a digit and be 8-24 chars so ordinary words after
# "UAS" never match; normalised like utm_watcher.normalize_uas_id().
_DRONE_RE = re.compile(r"\bUAS(?:\s+ID)?[:\s]+([0-9A-Z][0-9A-Z-]{6,30}[0-9A-Z])\b")

# A consumer that writes format_all_angles_block() into a vault note wraps it
# in these markers (wrap_all_angles_for_vault()); assign_geometry() skips the
# wrapped text, or the next compile would read the block's own identifiers as
# fresh references from that note and feed the graph back into itself.
ALL_ANGLES_BEGIN = "<!-- all-angles:begin -->"
ALL_ANGLES_END = "<!-- all-angles:end -->"
_ALL_ANGLES_SPAN_RE = re.compile(
    re.escape(ALL_ANGLES_BEGIN) + r".*?(?:" + re.escape(ALL_ANGLES_END) + r"|\Z)", re.DOTALL)


def wrap_all_angles_for_vault(block: str) -> str:
    return f"{ALL_ANGLES_BEGIN}\n{block}\n{ALL_ANGLES_END}"


def _create_schema(conn) -> None:
    """2026-09-19: TRUNCATE, not DROP/CREATE, on the real (Postgres) path --
    the schema (tables + indexes) is now owned by
    pg_schema/0055_second_brain_index.sql, applied once by
    scripts/pg_migrate.py, same authority as every other Postgres table.
    Re-issuing this module's own copy of the DDL on every compile would
    risk silently drifting from that canonical schema (a missed index, a
    type change made in 0055 but not here) while buying nothing --
    TRUNCATE gives the exact same "no stale row survives a compile"
    guarantee the original DROP/CREATE was for, without owning a second
    copy of the DDL. Every original comment explaining a PK design choice
    (evidence in the PK, target never truncated, etc.) is still true and
    still enforced -- it just lives in 0055 now.

    The sqlite3.Connection branch below is test-only: tests/second_brain/
    test_semantic.py injects a raw, throwaway sqlite3 connection directly
    into this function (and assign()/_write_model()/etc. -- all of which
    take `conn` as an explicit parameter, not via _connect()) to get fast,
    isolated unit tests without touching the shared Postgres instance.
    That is a test-double substitution, not the app supporting two
    backends in production -- compile_layer() and every other real
    caller only ever reaches this through _connect(), which always wraps
    Postgres now (see its own docstring)."""
    if isinstance(conn, sqlite3.Connection):
        for t in _TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {t}")
        conn.executescript("""
            CREATE TABLE semantic_meta (
                key TEXT PRIMARY KEY, value TEXT
            );
            CREATE TABLE semantic_facets (
                id TEXT PRIMARY KEY, pref_label TEXT, definition TEXT,
                scope_note TEXT, polyhierarchy INTEGER
            );
            CREATE TABLE semantic_concepts (
                id TEXT PRIMARY KEY, facet TEXT NOT NULL, pref_label TEXT NOT NULL,
                definition TEXT, scope_note TEXT, broader TEXT, in_domain TEXT,
                source TEXT, entity_subtype TEXT
            );
            CREATE INDEX idx_semantic_concepts_facet ON semantic_concepts(facet);
            CREATE TABLE semantic_labels (
                concept_id TEXT NOT NULL, label TEXT NOT NULL,
                normalized TEXT NOT NULL, is_preferred INTEGER NOT NULL
            );
            CREATE INDEX idx_semantic_labels_norm ON semantic_labels(normalized);
            CREATE INDEX idx_semantic_labels_concept ON semantic_labels(concept_id);
            CREATE TABLE semantic_relations (
                source_id TEXT NOT NULL, predicate TEXT NOT NULL, target_id TEXT NOT NULL
            );
            CREATE INDEX idx_semantic_relations_source ON semantic_relations(source_id);
            CREATE TABLE semantic_agents (
                id TEXT PRIMARY KEY, pref_label TEXT, kind TEXT, writes_genre TEXT,
                writes_provenance TEXT, authority TEXT, domains TEXT
            );
            CREATE TABLE semantic_metrics (
                id TEXT PRIMARY KEY, pref_label TEXT, definition TEXT,
                scope_note TEXT, unit TEXT, grain TEXT, sql TEXT
            );
            CREATE TABLE semantic_note_concepts (
                path TEXT NOT NULL, concept_id TEXT NOT NULL, facet TEXT NOT NULL,
                rule TEXT NOT NULL, evidence TEXT NOT NULL, is_curated INTEGER NOT NULL,
                PRIMARY KEY (path, concept_id, rule, evidence)
            );
            CREATE INDEX idx_snc_concept ON semantic_note_concepts(concept_id);
            CREATE INDEX idx_snc_path ON semantic_note_concepts(path);
            CREATE INDEX idx_snc_facet ON semantic_note_concepts(facet);
            CREATE TABLE semantic_unmapped_tags (
                tag TEXT PRIMARY KEY, occurrences INTEGER NOT NULL
            );
            CREATE TABLE semantic_note_derivations (
                path TEXT NOT NULL, relation TEXT NOT NULL, target TEXT NOT NULL,
                evidence TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'evidenced',
                PRIMARY KEY (path, relation, target, evidence)
            );
            CREATE INDEX idx_snd_path ON semantic_note_derivations(path);
            CREATE INDEX idx_snd_relation ON semantic_note_derivations(relation);
            CREATE INDEX idx_snd_target ON semantic_note_derivations(target);
            CREATE INDEX idx_snd_kind ON semantic_note_derivations(kind);
            CREATE TABLE semantic_note_instance_refs (
                path TEXT NOT NULL, instance_type TEXT NOT NULL, identifier TEXT NOT NULL,
                note_ts TEXT NOT NULL, lat REAL, lon REAL, position_source TEXT,
                PRIMARY KEY (path, instance_type, identifier)
            );
            CREATE INDEX idx_snir_path ON semantic_note_instance_refs(path);
            CREATE INDEX idx_snir_type_id ON semantic_note_instance_refs(instance_type, identifier);
        """)
        # 2026-10-18: the run ledger is NOT in _TABLES (never dropped or
        # truncated); this is the test double of pg_schema/0077.
        conn.execute(_SQLITE_RUNS_DDL)
        return
    for t in _TABLES:
        conn.execute(f"TRUNCATE TABLE {t}")


# Lean-out L2 / D6 (2026-10-19): the compile is ONE batch transaction (TRUNCATE
# every semantic_* table, rewrite ~1.3 M rows, commit) but ran under the
# platform-wide OLTP guard rails in config/postgresql.conf (statement_timeout
# 60s, lock_timeout 10s, idle_in_transaction_session_timeout 60s): ~17% of
# runs failed (6 of 14 in the 04:02Z slot) on a lock or statement timeout.
# The compile now sets batch-sized limits with SET LOCAL -- they last only for
# its own transaction and revert at COMMIT/ROLLBACK, so a pooled connection
# never carries them to the next caller and nothing global changes. The
# idle-in-transaction limit covers the Python passes (geometry, clusters)
# between statements. Values are bounded, never 0 (unbounded is what the
# 2026-09-20 snapshot incident was). Env overrides accept only <n>, <n>ms,
# <n>s or <n>min.
COMPILE_TIMEOUTS = (
    ("statement_timeout", "SEMANTIC_COMPILE_STATEMENT_TIMEOUT", "15min"),
    ("lock_timeout", "SEMANTIC_COMPILE_LOCK_TIMEOUT", "90s"),
    ("idle_in_transaction_session_timeout", "SEMANTIC_COMPILE_IDLE_TIMEOUT", "10min"),
)
_TIMEOUT_RE = re.compile(r"^[1-9][0-9]{0,6}(ms|s|min)?$")


def _apply_batch_timeouts(conn) -> list[str]:
    """SET LOCAL the compile's batch limits on the Postgres path; no-op on the
    sqlite test double. Returns the statements issued (for tests/logging)."""
    if isinstance(conn, sqlite3.Connection):
        return []
    issued = []
    for guc, env, default in COMPILE_TIMEOUTS:
        val = (os.environ.get(env) or default).strip()
        if not _TIMEOUT_RE.match(val):
            _log.warning("semantic compile: %s=%r is not <n>[ms|s|min]; using %s", env, val, default)
            val = default
        stmt = f"SET LOCAL {guc} = '{val}'"
        conn.execute(stmt)
        issued.append(stmt)
    return issued


# Stream server-side on Postgres: fetchmany() on an unnamed psycopg cursor
# still buffers the complete result in libpq. Named cursors bound the read
# independently of corpus/edge count. The SQLite path is an isolated test twin.
_STREAM_CURSOR_IDS = count()
_COMPILE_BATCH_ROWS = 1000


def _iter_rows(conn, sql: str, params=()):
    if isinstance(conn, sqlite3.Connection):
        cur = conn.cursor()
    else:
        cur = conn.cursor(name=f"semantic_compile_{next(_STREAM_CURSOR_IDS)}")
        cur.itersize = _COMPILE_BATCH_ROWS
    try:
        cur.execute(sql, params)
        yield from cur
    finally:
        cur.close()


class _Pulse:
    """Keep a long pure-Python stretch from tripping the compile's idle-in-transaction limit.

    2026-12-16 root cause (no successful compile since 12-14 11:41Z): the causal phase's setup did tens of minutes of
    Python between statements, so Postgres ended the session at the 10-min idle limit and the whole compile was lost.
    Call the pulse inside such a loop: it touches the session at most every `every` seconds, so the limit still fires
    on a session that has really stopped, but never on one that is working."""

    def __init__(self, conn, every: float | None = None):
        self.conn, self.every = conn, (_CAUSAL_TOUCH_S if every is None else every)
        self.last = time.monotonic()

    def __call__(self) -> None:
        now = time.monotonic()
        if now - self.last >= self.every:
            self.conn.execute("SELECT 1").fetchone()
            self.last = now


def _write_batches(conn, sql: str, rows) -> int:
    """Write every row within the caller's transaction, with bounded buffers.

    Use the cursor API directly. The connection compatibility shim requests
    returning=True and retains per-statement results until its cursor closes;
    a million-edge write must not keep a million empty result objects alive.
    Neither this helper nor its callers commit independently.
    """
    rows = iter(rows)
    cur = conn.cursor()
    total = 0
    try:
        while batch := list(islice(rows, _COMPILE_BATCH_ROWS)):
            cur.executemany(sql, batch)
            total += len(batch)
    finally:
        cur.close()
    return total


def _write_model(conn, m: SemanticModel) -> None:
    for f in m.facets():
        conn.execute(
            "INSERT INTO semantic_facets VALUES (?,?,?,?,?)",
            (f.id, f.pref_label, f.definition, f.scope_note, int(f.polyhierarchy)),
        )
    for c in m.concepts():
        conn.execute(
            "INSERT INTO semantic_concepts VALUES (?,?,?,?,?,?,?,?,?)",
            (c.id, c.facet, c.pref_label, c.definition, c.scope_note,
             c.broader, c.in_domain, c.source, c.entity_subtype),
        )
        seen: set[tuple[str, str]] = set()
        for form in c.surface_forms():
            n = normalize(form)
            if not n or (form, n) in seen:
                continue
            seen.add((form, n))
            conn.execute(
                "INSERT INTO semantic_labels VALUES (?,?,?,?)",
                (c.id, form, n, int(form == c.pref_label)),
            )
        if c.broader:
            conn.execute("INSERT INTO semantic_relations VALUES (?,?,?)",
                         (c.id, "broader", c.broader))
        if c.in_domain:
            conn.execute("INSERT INTO semantic_relations VALUES (?,?,?)",
                         (c.id, "in_domain", c.in_domain))
        for r in c.related:
            conn.execute("INSERT INTO semantic_relations VALUES (?,?,?)",
                         (c.id, "related", r))
    for a in m.agents():
        conn.execute("INSERT INTO semantic_agents VALUES (?,?,?,?,?,?,?)",
                     (a.id, a.pref_label, a.kind, a.writes_genre,
                      a.writes_provenance, a.authority, a.domains))
    for mt in m.metrics():
        conn.execute("INSERT INTO semantic_metrics VALUES (?,?,?,?,?,?,?)",
                     (mt.id, mt.pref_label, mt.definition, mt.scope_note,
                      mt.unit, mt.grain, mt.sql))


def _is_curated(path: str) -> bool:
    return RSS_PREFIX_FRAGMENT not in path


# HISTORICAL, no longer true -- kept because it explains why compile_layer()
# below still reads vault-side tables before writing, even though the
# original reason (avoiding a lock) no longer applies:
#
# The vault index used to be a standalone SQLite file in rollback-journal
# mode (`PRAGMA journal_mode` = delete) with `busy_timeout` = 0, not WAL
# like the main corporatetraveldc.db. That combination meant a writer took
# an exclusive whole-database lock and any concurrent writer failed
# IMMEDIATELY with "database is locked" instead of retrying. index_note()
# is called by live ingest skills at unpredictable times, so a compile
# holding the write lock while it thinks was a real way to make an
# unrelated skill's vault write fail -- this was mitigated with a generous
# busy_timeout plus finishing all reads/computation before any write.
#
# 2026-09-19: moot. Postgres's MVCC means readers and writers never block
# each other this way (docs/POSTGRES_MIGRATION.md sec1) -- there is no
# busy_timeout equivalent needed and no exclusive lock to hold. The
# read-before-write ORDERING is harmless to keep (and does, since
# compile_layer() still calls assign() etc. before _create_schema()'s
# TRUNCATE... actually the reverse is now true, see compile_layer()) but is
# no longer load-bearing for correctness.


@contextmanager
def _connect(db_path: str | None = None):
    """db_path=None (the real default, every production caller) wraps
    common.db_backend.pg_conn() directly -- NOT
    second_brain.index_db.get_conn(), see the module docstring's note on
    why (NEXTCLOUD_ADMIN_USER must not be required just to import this
    module). An explicit db_path opens a raw sqlite3 connection to that
    file instead -- test-only (tests/second_brain/test_semantic.py's
    synthetic_index fixture), same test-double substitution as
    _create_schema()'s isinstance branch, not the app supporting two
    backends in production."""
    if db_path:
        # 2026-10-20: test-only path, refused outside the test suite
        # (platform SQLite retired, operator 2026-10-19).
        if not db_backend.sqlite_allowed_for_tests():
            raise db_backend.SqliteRetired(
                "semantic compile: an explicit sqlite db_path is test-only "
                f"({db_backend.SQLITE_TEST_FLAG}=1)")
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()
        return
    with db_backend.pg_conn() as conn:
        yield conn


def assign(conn, m: SemanticModel) -> dict:
    """Assign concepts to every note in the live index.

    Four direct rules then one closure pass, exactly as declared in
    ontology.json's assignment_rules. Each produces rows carrying the rule id
    and the literal evidence string that matched, so `SELECT rule, evidence
    FROM semantic_note_concepts WHERE path=?` fully explains any filing.

    Reads its surface-form index from semantic_labels, so it must run after
    _write_model(). compile_layer() gets the lock-hold window down a different
    way -- see _read_corpus() -- by pulling the vault-side rows before any
    write begins.
    """
    # Normalised surface form -> concept ids, built once.
    # 2026-09-19: iterate rows and index by key, not tuple-unpack the
    # cursor directly -- Postgres rows are dicts (dict_row), and
    # unpacking a dict yields its KEYS, not its values (a real, silent
    # bug found live during this migration -- see db_backend.py's module
    # docstring for the wider incident this pattern caused).
    by_form: dict[str, list[str]] = {}
    for row in conn.execute("SELECT concept_id, normalized FROM semantic_labels"):
        by_form.setdefault(row["normalized"], []).append(row["concept_id"])

    # Path prefixes and ingest methods declared as evidence on concepts.
    path_rules: list[tuple[str, str]] = []      # (vault path fragment, concept id)
    ingest_rules: list[tuple[str, str]] = []    # (ingest_method, concept id)
    for c in m.concepts():
        for p in c.observed_as.get("vault_paths", []) or []:
            path_rules.append((p.rstrip("*"), c.id))
        for im in c.observed_as.get("ingest_methods", []) or []:
            ingest_rules.append((im, c.id))

    rows: set[tuple] = set()
    facet_of = {c.id: c.facet for c in m.concepts()}

    def add(path: str, cid: str, rule: str, evidence: str) -> None:
        rows.add((path, cid, facet_of[cid], rule, evidence, int(_is_curated(path))))

    # --- rule: tag_exact -------------------------------------------------
    tag_counts: dict[str, int] = {}
    unmapped: dict[str, int] = {}
    for row in conn.execute("SELECT path, tags FROM vault_notes_fulltext"):
        path, tags = row["path"], row["tags"]
        for raw in (tags or "").split(","):
            raw = raw.strip()
            if not raw:
                continue
            tag_counts[raw] = tag_counts.get(raw, 0) + 1
            n = normalize(raw)
            hits = by_form.get(n)
            if hits:
                for cid in hits:
                    add(path, cid, "tag_exact", raw)
            else:
                unmapped[raw] = unmapped.get(raw, 0) + 1

    # --- rules: path_prefix + ingest_method -------------------------------
    for row in conn.execute(
            "SELECT path, COALESCE(ingest_method,'') AS ingest_method FROM vault_documents"):
        path, ingest = row["path"], row["ingest_method"]
        for frag, cid in path_rules:
            if frag and frag in path:
                add(path, cid, "path_prefix", frag)
        if ingest:
            for im, cid in ingest_rules:
                if im == ingest:
                    add(path, cid, "ingest_method", ingest)

    # --- rule: title_entity -----------------------------------------------
    # Lexicon regexes over the TITLE only. Body matching is retrofit_links.py's
    # job and running it here too would double-count the same evidence in two
    # different systems.
    try:
        from second_brain.knowledge_graph.lexicon import LEXICON
    except Exception:
        LEXICON = []
    if LEXICON:
        label_to_cid: dict[str, str] = {}
        for c in m.concepts():
            lex = c.observed_as.get("lexicon_label")
            if lex:
                label_to_cid[lex] = c.id
        for label, cid in m.lexicon_crosswalk.items():
            label_to_cid.setdefault(label, cid)
        for row in conn.execute("SELECT path, title FROM vault_notes_fulltext"):
            path, title = row["path"], row["title"]
            if not title:
                continue
            for label, _subtype, pattern in LEXICON:
                cid = label_to_cid.get(label)
                if cid and pattern.search(title):
                    add(path, cid, "title_entity", label)

    # --- rule: broader_closure -------------------------------------------
    direct = list(rows)
    for path, cid, _facet, _rule, _ev, _cur in direct:
        for anc in m.closure(cid)[1:]:
            add(path, anc, "broader_closure", cid)

    _write_batches(conn,
        "INSERT OR IGNORE INTO semantic_note_concepts VALUES (?,?,?,?,?,?)",
        sorted(rows))
    _write_batches(conn,
        "INSERT OR REPLACE INTO semantic_unmapped_tags(tag, occurrences) VALUES (?,?)",
        sorted(unmapped.items()))

    return {
        "assignments": len(rows),
        "distinct_tags": len(tag_counts),
        "unmapped_tags": len(unmapped),
        "mapped_tags": len(tag_counts) - len(unmapped),
    }


_PROVENANCE_HEADING_RE = re.compile(r"^##\s+Provenance\s*$")
_PROVENANCE_LINE_RE = re.compile(
    r"^[\s\-\*]*"
    r"(?P<label>Leaned on|Derived|Reutilized)\s*:\s*(?P<rest>.+)$"
)
_WIKILINK_RE = re.compile(r"\[\[([^\]|]+)")

_DERIVATION_RELATION = {
    "Leaned on": "leans_on",
    "Derived": "derives_from",
    "Reutilized": "reutilizes",
}


# 2026-08-23: FIXED -- the terminator used to be a literal `line.startswith("## ")`
# check, so it only ever matched an EXACT h2. A `#` (h1 -- shallower than the
# Provenance heading itself, unambiguously means the section ended) or a
# `###`+ (deeper -- should terminate too only if it's actually h1/h2; a truly
# deeper heading is a SUBSECTION of Provenance under normal markdown nesting
# and correctly stays in-section) fell through un-terminated in the old code
# for the wrong reason (string-prefix matching, not heading-level awareness).
# Reproduced live: a `### Sub Heading` inside the section did not end it
# under the old code, and a bare `# Heading` also didn't (starts with "# ",
# not "## "). Fixed to be level-aware: terminates on any heading of level 1
# or 2 (`#`, `##` -- equal to or shallower than Provenance's own h2), never
# on level 3+ (deeper headings nest *within* Provenance, they don't end it)
# and never on a bare "#" used as prose (e.g. a hashtag) since a real ATX
# heading requires whitespace (or end-of-line) right after the hash run.
_HEADING_TERMINATOR_RE = re.compile(r"^#{1,2}(?!#)(?:\s|$)")


def _provenance_lines(content: str) -> list[str]:
    """Lines inside a note's `## Provenance` section, up to the next heading
    of level 1 or 2 (see _HEADING_TERMINATOR_RE) or end of content.
    Deterministic line-scan, no markdown parser -- matches this module's
    existing bias against anything but literal string/regex matching."""
    lines = (content or "").splitlines()
    out: list[str] = []
    in_section = False
    for line in lines:
        if _PROVENANCE_HEADING_RE.match(line.strip("\n")):
            in_section = True
            continue
        if in_section:
            if _HEADING_TERMINATOR_RE.match(line):
                break
            out.append(line)
    return out


def assign_derivations(conn) -> int:
    """Rule `derivation_provenance` (ontology.json assignment_rules): parse
    each note's `## Provenance` section (see docs/SECOND_BRAIN_STATUS.md for
    the format) and record note-to-note/note-to-mechanism causal edges in
    semantic_note_derivations, kind='evidenced'. Separate from assign()
    because the target is whatever the line names -- often a [[wikilink]],
    sometimes free text -- not a controlled-vocabulary concept id, so this
    does not belong in semantic_note_concepts alongside the tag/path/
    ingest-method rules. See assign_chronology() below for the other kind
    of row this table holds."""
    rows: set[tuple[str, str, str, str, str]] = set()
    for row in _iter_rows(conn, "SELECT path, content FROM vault_notes_fulltext"):
        path, content = row["path"], row["content"]
        for raw_line in _provenance_lines(content or ""):
            m = _PROVENANCE_LINE_RE.match(raw_line.strip())
            if not m:
                continue
            relation = _DERIVATION_RELATION[m.group("label")]
            rest = m.group("rest").strip()
            evidence = raw_line.strip()
            targets = _WIKILINK_RE.findall(rest)
            if targets:
                for t in targets:
                    rows.add((path, relation, t.strip(), evidence, "evidenced"))
            elif rest:
                rows.add((path, relation, rest, evidence, "evidenced"))

    _write_batches(conn,
        "INSERT OR IGNORE INTO semantic_note_derivations VALUES (?,?,?,?,?)",
        sorted(rows))
    return len(rows)


def _resolve_derivation_target(conn, target: str) -> str | None:
    """Best-effort resolve a derivation edge's free-form `target` to a real
    vault_documents.path, for graph traversal. Two matches only, both
    exact -- same deterministic, no-fuzzy-matching bias as the rest of
    this module: the target is already a full path, or it's a bare name
    matching some note's basename (the common case today -- most
    `[[wikilink]]` targets are dated note stems like "20260823T064349Z").
    An unresolved target (free text, a code filename, an unwritten note)
    is a legitimate, expected terminal, not an error -- as of 2026-08-23
    the majority of derivation edges (41 of 50) are free-text targets by
    design (the operator's own directive was "leaned on / derived /
    reutilized" as prose, not a mandate that everything link), and
    trace_causal_chain() surfaces those as leaf evidence rather than
    silently dropping them."""
    row = conn.execute(
        "SELECT path FROM vault_documents WHERE path = ? OR path LIKE ('%/' || ? || '.md') LIMIT 1",
        (target, target)
    ).fetchone()
    return row["path"] if row else None


def trace_causal_chain(start: str, direction: str = "backward",
                       max_depth: int = 5, db_path: str | None = None) -> dict:
    """Causal-reasoning traversal over semantic_note_derivations -- ONE
    table, ONE traversal, for every note in the vault, whether its edges
    are kind='evidenced' (a real, authored ## Provenance line) or
    kind='chronological' (assign_chronology()'s timestamp-only
    preceded_by edges, for the ~7,000+ notes that predate this facet or
    simply never got a Provenance section). Operator directive,
    2026-08-24, after an earlier revision of this feature shipped
    chronology as a second, disconnected table/command: "I don't want it
    as a second mechanism... I want it baked into the causal chain."
    `kind` on every returned edge is what keeps that honest WITHOUT a
    second query surface -- a caller reads it off the same row, not off
    which command they happened to run.

    direction="backward" (default) -- "what led to this": starting at
    `start` (a vault path, or a bare note-stem that resolves to one),
    follow every outgoing edge (evidenced AND chronological alike).
    Each edge whose target resolves to a real note is recursed into (up
    to max_depth); an unresolved target is recorded as a terminal leaf.
    Cycle-safe via a visited set -- a note that transitively derived
    from itself, however unlikely, cannot loop forever.

    direction="forward" -- "what depends on this": the reverse edge --
    every row anywhere in the vault whose target resolves to `start`
    (or, if `start` itself never resolves to a real note -- e.g. tracing
    forward from a code filename or a named mechanism rather than a
    note -- every row whose target textually equals `start`). Also
    recursive and cycle-safe, so "what depends on what depends on this"
    chains correctly.

    Returns {"root": start, "direction": ..., "max_depth": ...,
    "edges": [{"depth", "from"/"path", "relation", "target",
    "resolved_path", "evidence", "kind"}, ...]} -- deliberately a flat
    edge list with depth annotations rather than a nested tree, so both
    a CLI printer and a future consumer (e.g. an auto-selfheal query,
    per the operator's stated end-goal) can walk it without depending on
    this module's own tree-shape choices."""
    with _connect(db_path) as conn:
        edges: list[dict] = []
        visited: set[str] = set()

        def _backward(cur: str, depth: int) -> None:
            if depth > max_depth or cur in visited:
                return
            visited.add(cur)
            rows = conn.execute(
                "SELECT relation, target, evidence, kind FROM semantic_note_derivations "
                "WHERE path = ? ORDER BY kind, relation, target", (cur,)
            ).fetchall()
            for row in rows:
                relation, target, evidence, kind = row["relation"], row["target"], row["evidence"], row["kind"]
                resolved = _resolve_derivation_target(conn, target)
                edges.append({
                    "depth": depth, "from": cur, "relation": relation,
                    "target": target, "resolved_path": resolved,
                    "evidence": evidence, "kind": kind,
                })
                if resolved:
                    _backward(resolved, depth + 1)

        def _forward(node_id: str, depth: int) -> None:
            if depth > max_depth or node_id in visited:
                return
            visited.add(node_id)
            all_rows = conn.execute(
                "SELECT path, relation, target, evidence, kind FROM semantic_note_derivations "
                "ORDER BY path, relation"
            ).fetchall()
            for row in all_rows:
                src_path, relation, target, evidence, kind = (
                    row["path"], row["relation"], row["target"], row["evidence"], row["kind"]
                )
                resolved = _resolve_derivation_target(conn, target)
                if (resolved or target) != node_id:
                    continue
                edges.append({
                    "depth": depth, "path": src_path, "relation": relation,
                    "target": target, "evidence": evidence, "kind": kind,
                })
                _forward(src_path, depth + 1)

        if direction == "backward":
            root = _resolve_derivation_target(conn, start) or start
            _backward(root, 0)
        else:
            root = _resolve_derivation_target(conn, start) or start
            _forward(root, 0)

        return {"root": start, "resolved_root": root if root != start else None,
                "direction": direction, "max_depth": max_depth, "edges": edges}


# 2026-12-28 (operator: geometry dating): the front-matter backfills of 12-23..12-28 rewrote about 23,500 notes through
# WebDAV, and each rewrite reset the note's mtime to the backfill time. The first pass kept the old time in the front
# matter as `original_mtime: "<RFC 1123>"` (scripts/frontmatter-backfill.py with_provenance; the concepts pass keeps
# the line). Every note time below prefers that value, so a bulk rewrite no longer moves a note in time: before this
# fix, 4,738 of 5,130 geometry facts sat in one 30-minute window and the time-only pairs passed the phase budget.
_ORIGINAL_MTIME_RE = re.compile(r'^original_mtime:[ \t]*"(?P<v>[^"\n]+)"[ \t]*$', re.M)


def _note_original_mtime(content: str | None) -> str | None:
    """The `original_mtime` value in a note's front matter, else None. Only the front-matter block is read."""
    if not content or not content.startswith("---"):
        return None
    end = content.find("\n---", 3)
    if end < 0:
        return None
    m = _ORIGINAL_MTIME_RE.search(content[:end])
    if not m:
        return None
    try:
        parsedate_to_datetime(m.group("v"))
    except (TypeError, ValueError, IndexError):
        return None
    return m.group("v")


def _original_mtimes(conn) -> dict[str, str]:
    """path -> original_mtime, for every indexed note whose front matter carries one (one read per caller)."""
    out: dict[str, str] = {}
    for r in conn.execute(
            "SELECT path, substr(COALESCE(content, ''), 1, 4000) AS head FROM vault_notes_fulltext "
            "WHERE content LIKE '%original_mtime:%'").fetchall():
        v = _note_original_mtime(r["head"])
        if v:
            out[r["path"]] = v
    return out


def _resolve_note_ts(mtime: str | None, indexed_at: str | None,
                     original_mtime: str | None = None) -> tuple[datetime, str]:
    """Real-timestamp resolution for a vault note, shared by assign_chronology()
    and assign_geometry() (hoisted from assign_chronology()'s own nested closure,
    2026-09-20 -- geometric reasoning needs the identical resolution logic, and
    a second copy would be exactly the kind of parallel mechanism the operator
    already rejected once, 2026-08-24, for chronology's own table). See
    assign_chronology()'s docstring for why mtime (not indexed_at) is the
    preferred source and why it must be parsed via email.utils.parsedate_to_datetime()
    rather than sorted as text. 2026-12-28: original_mtime (the note's time before a bulk rewrite, from its front
    matter) wins over mtime when it parses."""
    if original_mtime:
        mtime = original_mtime
    if mtime:
        try:
            dt = parsedate_to_datetime(mtime)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt, mtime
        except (TypeError, ValueError):
            pass
    try:
        return datetime.fromisoformat(indexed_at), indexed_at
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc), indexed_at or ""


def _parse_note_ts(s: str | None) -> datetime | None:
    """Parse a stored note_ts back to a datetime. note_ts is whatever
    _resolve_note_ts() returned as text: usually the WebDAV mtime in RFC 1123
    form ("Wed, 15 Oct 2026 17:58:00 GMT"), else indexed_at in ISO form.
    2026-10-15 (parity audit): the causal/cluster window read it with
    fromisoformat() only, which rejects the RFC 1123 form, so every note was
    skipped and both tiers stayed at 0 edges."""
    if not s:
        return None
    try:
        dt = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(s)
        except (TypeError, ValueError):
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def assign_chronology(conn) -> int:
    """Deterministic, timestamp-only temporal-precedence linking -- writes
    INTO semantic_note_derivations (relation='preceded_by',
    kind='chronological'), the SAME table and SAME graph
    trace_causal_chain() already walks. Ships with the platform, computed
    fresh from whatever real vault_documents/semantic_note_concepts a
    deployment actually has.

    Operator directive, 2026-08-24: this was originally a separate table
    with its own CLI command -- wrong, and corrected the same day. "I
    don't want it as a second mechanism... I want it baked into the
    causal chain. It's the whole point." One graph now; `kind` is what
    keeps a chronological edge from ever being mistaken for a verified
    leans_on/derives_from/reutilizes claim, not a second query surface
    nobody thinks to check.

    For every (note, concept) pair in semantic_note_concepts, finds that
    note's immediate chronological predecessor -- the most recent OTHER
    note sharing the same concept -- and a 1-indexed sequence number
    within that concept's whole history to date ("this is the Nth note
    ever indexed under this concept"), packed into `evidence` as
    "concept=<id>;seq=<n>;ts=<real timestamp>" so concept_history() below
    can recover them without a dedicated column. This is what makes "how
    many times has this happened" and "what was the prior note on this
    topic" answerable for EVERY note, including the ~7,000+ that predate
    this facet's own existence and will never have an authored
    ## Provenance section -- those notes get chronological-only edges
    forever in the SAME table, which is honest: nobody can retroactively
    verify what they actually leaned on, but they still show up when you
    --trace them, instead of --trace returning nothing for 99% of the
    vault.

    Ordering source, deliberately NOT vault_documents.indexed_at: that
    column is when the file was last (re-)scanned into the index, which
    clusters into a handful of batch-scan runs (1,482 distinct values
    across 7,132 notes, live-checked 2026-08-24) -- most of this vault's
    history would tie on it. vault_documents.mtime is the real file
    modification time and is properly fine-grained (6,802 distinct
    values), but arrives as an RFC 2822 string ("Tue, 11 Aug 2026
    22:41:59 GMT") that SQLite cannot sort correctly as text (the
    day-of-week/month-name prefix breaks lexicographic date order
    entirely) -- so this parses it in Python via email.utils.
    parsedate_to_datetime() and sorts on the real datetime. A note with
    a missing or unparseable mtime falls back to indexed_at rather than
    being dropped."""
    conn.execute("DELETE FROM semantic_note_derivations WHERE kind='chronological'")
    # 2026-09-19: vd.mtime/vd.indexed_at added to GROUP BY -- Postgres
    # enforces the SQL standard strictly (every selected column must be
    # grouped or aggregated); SQLite silently picked an arbitrary row's
    # value for them instead. Safe/no-op semantically: vault_documents.path
    # is UNIQUE, so mtime/indexed_at are already functionally dependent
    # on sc.path, which was already in the GROUP BY -- this just makes
    # that dependency explicit, not a behavior change.
    raw = conn.execute("""
        SELECT sc.path, sc.concept_id, vd.mtime, vd.indexed_at
        FROM semantic_note_concepts sc
        JOIN vault_documents vd ON vd.path = sc.path
        GROUP BY sc.path, sc.concept_id, vd.mtime, vd.indexed_at
    """).fetchall()

    orig = _original_mtimes(conn)
    resolved = sorted(
        ((r["path"], r["concept_id"], *_resolve_note_ts(r["mtime"], r["indexed_at"], orig.get(r["path"])))
         for r in raw),
        key=lambda r: (r[1], r[2], r[0]),  # concept_id, real timestamp, path
    )

    out: list[tuple] = []
    prev_path: dict[str, str] = {}
    seq: dict[str, int] = {}
    for path, concept_id, _dt, ts_str in resolved:
        n = seq.get(concept_id, 0) + 1
        seq[concept_id] = n
        # target is NOT NULL -- the first occurrence of a concept has no
        # real predecessor, so it gets an explicit sentinel rather than
        # being silently dropped from the table (which would make
        # concept_history() undercount by exactly one per concept and
        # --trace show nothing for the note that actually started a topic).
        # "(first...)" can never collide with a real vault path.
        predecessor = prev_path.get(concept_id, "(first on record)")
        evidence = f"concept={concept_id};seq={n};ts={ts_str}"
        out.append((path, "preceded_by", predecessor, evidence, "chronological"))
        prev_path[concept_id] = path

    _write_batches(conn,
        "INSERT OR IGNORE INTO semantic_note_derivations VALUES (?,?,?,?,?)", out)
    return len(out)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km. Deliberately a small local copy rather than
    importing one of this codebase's several existing _haversine_nm() helpers
    (cifp_lookup.py, geo_filter.py, local_airspace.py, runner/main.py,
    web/main.py) -- those are nautical-mile-native and private to their own
    modules; this design's evidence format wants distance_km (§6), and this
    module has no other reason to depend on ingest/runner/web internals."""
    r_km = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    return 2 * r_km * math.asin(math.sqrt(a))


def _valid_flight_pairs(conn) -> set[tuple[str, str]]:
    """The real guard against _CALLSIGN_RE false positives (2026-09-20 fix,
    replaces an earlier airline-prefix-only _valid_airline_codes()). Pulled
    live from flight_events rather than a hardcoded list -- self-maintaining,
    covers whatever carriers/flight numbers this platform actually sees,
    not a static dict someone has to remember to extend (flight_resolver.py's
    IATA_TO_ICAO_CARRIER is a smaller, curated subset for a different
    purpose -- API carrier filtering -- and was considered but rejected here
    for that reason: it would silently miss real carriers this platform
    already has live position data for).

    Airline-prefix-only validation let 'MAX8'/'MAX9'/'NEW269' through as
    extracted flight identifiers -- 'MAX' and 'NEW' are both real values in
    flight_events.airline, so any nearby 1-4 digit number satisfied the old
    check, regardless of whether that (airline, flight_num) pair ever
    actually flew. Requiring the EXACT pair to exist as a real flight_events
    row closes this off directly: flight_num '8'/'9' never occurred for
    airline 'MAX' (only '230'/'240' did, live-checked), and '269' never
    occurred for 'NEW' (only '111'/'115'/'232'/'442'/'443'/'961' did) --
    both false positives fail this check. A real trade-off, noted not
    hidden: a genuinely real flight_num that predates flight_events'
    ~30-35 day retention window, or one flown but never SWIM-observed,
    won't validate either -- same honesty-over-completeness principle
    Phase 0 already accepts for position resolution, now also gating
    extraction itself."""
    if isinstance(conn, sqlite3.Connection):
        rows = conn.execute(
            "SELECT DISTINCT airline, flight_num FROM flight_events "
            "WHERE airline IS NOT NULL AND flight_num IS NOT NULL").fetchall()
        return {(r["airline"], r["flight_num"]) for r in rows}
    # 2026-12-16: a loose index scan on idx_flight_events_airline_num -- one probe per distinct pair -- in place of
    # SELECT DISTINCT, which read the whole 7.3 GB table on every compile. Same set of pairs.
    return {(r["airline"], r["flight_num"]) for r in _iter_rows(conn, """
        WITH RECURSIVE t(airline, flight_num) AS (
            (SELECT airline, flight_num FROM flight_events
              WHERE airline IS NOT NULL AND flight_num IS NOT NULL
              ORDER BY airline, flight_num LIMIT 1)
            UNION ALL
            SELECT n.airline, n.flight_num FROM t, LATERAL (
                SELECT airline, flight_num FROM flight_events
                 WHERE (airline, flight_num) > (t.airline, t.flight_num)
                   AND airline IS NOT NULL AND flight_num IS NOT NULL
                 ORDER BY airline, flight_num LIMIT 1) n
        )
        SELECT airline, flight_num FROM t""")}


def _known_station_codes(conn) -> dict[str, tuple[float, float]]:
    """station_code -> (lat, lon) from the Phase 0 reference table
    (pg_schema/0058_station_coordinates.sql). This IS the
    Amtrak-side spatial gate the design doc's decision #2 calls for
    (reusing amtrak.py's regional_stations() membership) -- station_coordinates
    was seeded from that same default station set, so matching against this
    table's codes is equivalent without a cross-module import from
    second_brain.semantic into poller.fetchers.amtrak."""
    rows = conn.execute("SELECT station_code, lat, lon FROM station_coordinates").fetchall()
    return {r["station_code"]: (r["lat"], r["lon"]) for r in rows}


def _extract_flight_refs(text: str, valid_pairs: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """2026-09-20 fix: was airline-prefix-only ('MAX8'/'NEW269' false
    positives -- see _valid_flight_pairs()'s docstring). Two guards now,
    both evidence-backed against the real false positives found:

    1. Digit-adjacency context guard -- reject a candidate immediately
       preceded by a digit (ignoring at most one space). Confirmed live:
       every MAX8/MAX9 false positive came from "Boeing 737 MAX 8"-shaped
       aircraft-type text, where a real aircraft-type-designator or model
       number sits directly before the candidate. A genuine flight
       reference (a callsign standing on its own in prose) doesn't have a
       digit run immediately ahead of it. Cheap, no DB lookup, catches the
       whole aircraft-type-designator collision class in general, not just
       'MAX8'/'MAX9' specifically.
    2. Exact (airline, flight_num) pair validated against a real
       flight_events row (valid_pairs) -- the primary guard, closes both
       known false-positive cases (MAX8/MAX9 AND the unrelated NEW269
       "New 269-Foot Superyacht" case, which guard 1 alone would NOT catch
       since nothing aircraft-type-shaped precedes it)."""
    if not text or not valid_pairs:
        return set()
    upper = text.upper()
    out = set()
    for m in _CALLSIGN_RE.finditer(upper):
        pre = upper[:m.start()]
        if pre and (pre[-1].isdigit() or (pre[-1] == " " and len(pre) > 1 and pre[-2].isdigit())):
            continue
        airline, num = m.group(1), m.group(2)
        if (airline, num) in valid_pairs:
            out.add((airline, num))
    return out


def _extract_train_refs(text: str) -> set[str]:
    if not text:
        return set()
    return {m.group(1) for m in _TRAIN_RE.finditer(text)}


def _extract_station_codes_in_text(text: str, known: dict[str, tuple[float, float]]) -> set[str]:
    """Station codes written as codes: upper case, whole token (2026-12-16, see _train_station_anchors)."""
    if not text or not known:
        return set()
    return {code for code in known if _station_code_re(code).search(text)}


# 2026-12-16 (operator: "a parsing/indexing issue or a real gap?"): the geometry had 2,195,468 space-only edges,
# almost all trains. Two parsing faults, not a real gap:
#   1. station codes were matched in text.upper(), so the English words "was" and "met" read as WAS (Washington Union
#      Station) and MET (Metropark): nearly every note that named a train was put at one station;
#   2. every train in a note took the note's FIRST station, so a digest listing ten trains on ten routes put all ten
#      at one place.
# Now a code counts only as written (upper case, whole token, not inside an all-caps run of ordinary words), and each
# train mention takes the station on its OWN line (the platform writes "Train N (route): ORIG->DEST" and
# "Train N -> DEST" under a "Station: CODE" header), else no position: insufficient data, never a guess.
_STATION_HEADER_RE = re.compile(r"^\s*Station:\s*([A-Z]{3})\b", re.M)
_CAPS_WORD_RE = re.compile(r"\b[A-Z]{2,}\b")


def _station_code_re(code: str) -> re.Pattern:
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(code)}(?![A-Za-z0-9])")


# The full names ops_brief.py writes in place of codes (its AMTRAK_STATIONS), multi-word names only: a bare city
# name ("Alexandria", "Providence") is too common in prose to stand for a station.
_STATION_NAMES = {
    "Washington Union Station": "WAS", "New York Penn Station": "NYP", "Boston South Station": "BOS",
    "Philadelphia 30th St": "PHL", "Baltimore Penn Station": "BAL", "Newark Penn Station": "NWK",
    "BWI Rail Station": "BWI", "New Carrollton": "NCR",
}


def _codes_on_line(line: str, known: dict[str, tuple[float, float]]) -> list[tuple[int, str]]:
    """(offset, code) for each station code written as a code on one line. A line that is mostly upper-case words
    (a shouted heading such as 'IT WAS LATE') is prose, not codes, unless the code sits beside a route arrow."""
    caps = [w for w in _CAPS_WORD_RE.findall(line) if w not in known]
    shouting = len(caps) >= 2
    out = []
    for code in known:
        for m in _station_code_re(code).finditer(line):
            near = line[max(0, m.start() - 3):m.end() + 3]
            if shouting and not any(a in near for a in ("->", "→", "/", "(")):
                continue
            out.append((m.start(), code))
    for name, code in _STATION_NAMES.items():
        if code in known:
            out.extend((m.start(), code) for m in re.finditer(re.escape(name), line))
    return sorted(out)


def _train_station_anchors(text: str, known: dict[str, tuple[float, float]]) -> dict[str, str | None]:
    """train number -> the station written beside its FIRST anchored mention, else None.
    The same line first (the code nearest after the mention, else nearest before it), then the nearest
    "Station: CODE" header above the mention."""
    out: dict[str, str | None] = {}
    if not text:
        return out
    headers = [(m.start(), m.group(1)) for m in _STATION_HEADER_RE.finditer(text) if m.group(1) in known]
    for m in _TRAIN_RE.finditer(text):
        num = m.group(1)
        if out.get(num):
            continue
        ls = text.rfind("\n", 0, m.start()) + 1
        le = text.find("\n", m.end())
        le = len(text) if le < 0 else le
        codes = _codes_on_line(text[ls:le], known) if known else []
        at = m.start() - ls
        after = [c for off, c in codes if off >= m.end() - ls]
        before = [c for off, c in codes if off < at]
        anchor = after[0] if after else (before[-1] if before else None)
        if anchor is None:
            above = [c for off, c in headers if off < m.start()]
            anchor = above[-1] if above else None
        out[num] = anchor
    return out


# How far a note's own real timestamp may drift from a live flight_events row's
# updated_at and still be trusted as "this row IS the specific flight instance
# the note is about," not some other day's instance of the same recurring
# airline+flight_num. Not specified by the design doc -- a judgment call made
# here: wide enough to cover normal pre-departure/post-arrival note-writing lag
# for a single flight (hours, not minutes), tight enough that two instances of
# a daily scheduled flight (typically >12h apart) can't be confused for each
# other. Deliberately NOT the same number as GEO_TIME_WINDOW_MIN (30min) --
# that governs whether two DIFFERENT notes' real-world events are "proximate,"
# a different question from "is this the right instance of THIS note's flight."
_FLIGHT_INSTANCE_GATE_SECONDS = 6 * 3600


def _extract_vessel_refs(text: str) -> set[str]:
    return set(_VESSEL_RE.findall(text))


def _extract_drone_refs(text: str) -> set[str]:
    out = set()
    for raw in _DRONE_RE.findall(text):
        ident = raw.upper().replace("-", "")
        if any(ch.isdigit() for ch in ident) and 8 <= len(ident) <= 32:
            out.add(ident)
    return out


def _lookup_vessel_position(conn, mmsi: str, note_epoch: float) -> tuple[float, float, str] | None:
    """Live vessel_events first, then the labelled NOAA sample. Same instance
    gate as flights: a position more than _FLIGHT_INSTANCE_GATE_SECONDS from
    the note's own time is a different voyage, so it is not attached."""
    for sql, source in (
            ("SELECT lat, lon, fetched_at AS t FROM vessel_events WHERE mmsi = ? "
             "AND lat IS NOT NULL AND lon IS NOT NULL "
             "ORDER BY ABS(fetched_at - ?) ASC LIMIT 1", "vessel_events"),
            ("SELECT lat, lon, observed_at AS t FROM ais_sample_positions WHERE mmsi = ? "
             "ORDER BY ABS(observed_at - ?) ASC LIMIT 1", "ais_sample_positions")):
        row = conn.execute(sql, (mmsi, note_epoch)).fetchone()
        if row and abs(row["t"] - note_epoch) <= _FLIGHT_INSTANCE_GATE_SECONDS:
            return row["lat"], row["lon"], source
    return None


def _lookup_drone_position(conn, uas_id: str, note_epoch: float) -> tuple[float, float] | None:
    row = conn.execute(
        "SELECT lat, lon, observed_at FROM drone_events WHERE uas_id = ? "
        "AND lat IS NOT NULL AND lon IS NOT NULL "
        "ORDER BY ABS(observed_at - ?) ASC LIMIT 1", (uas_id, note_epoch)).fetchone()
    if not row or abs(row["observed_at"] - note_epoch) > _FLIGHT_INSTANCE_GATE_SECONDS:
        return None
    return row["lat"], row["lon"]


def _lookup_flight_context(conn, airline: str, flight_num: str, note_epoch: float) -> dict | None:
    """The flight row nearest the note's time inside the gate: its position (from the nearest row that has one) and
    its origin and destination (2026-12-18, geometry v2 airport and route hubs). None when no row is in the gate.
    The position is the same answer _lookup_flight_position() always gave: rows with a position sort first."""
    row = conn.execute(
        """SELECT position_lat, position_lon, origin, destination, updated_at FROM flight_events
           WHERE airline = ? AND flight_num = ?
             AND updated_at BETWEEN ? AND ?
           ORDER BY (position_lat IS NULL OR position_lon IS NULL) ASC, ABS(updated_at - ?) ASC LIMIT 1""",
        (airline, flight_num, note_epoch - _FLIGHT_INSTANCE_GATE_SECONDS,
         note_epoch + _FLIGHT_INSTANCE_GATE_SECONDS, note_epoch),
    ).fetchone()
    if not row or abs(row["updated_at"] - note_epoch) > _FLIGHT_INSTANCE_GATE_SECONDS:
        return None
    pos = None
    if row["position_lat"] is not None and row["position_lon"] is not None:
        pos = (row["position_lat"], row["position_lon"])
    return {"pos": pos, "origin": row["origin"] or None, "destination": row["destination"] or None}


def _lookup_flight_position(conn, airline: str, flight_num: str,
                            note_epoch: float) -> tuple[float, float] | None:
    # 2026-12-16: bounded to the gate window. Unbounded, every lookup read and sorted the flight number's whole
    # history in flight_events (7.3 GB), and the geometry phase grew to 24-35 min. The answer is the same: a row
    # outside the gate was rejected below anyway. Served by idx_flight_events_num_updated (scripts/pg-maintenance.sh).
    # 2026-12-18: one query with the airports (_lookup_flight_context); the position answer is unchanged.
    ctx = _lookup_flight_context(conn, airline, flight_num, note_epoch)
    return ctx["pos"] if ctx else None


def _geometry_candidates(facts: list[tuple], radius_km: float):
    """For each i (ascending), the sorted j > i that can be time_ok or space_ok. Superset of the real matches."""
    import math
    n = len(facts)
    window_s = GEO_TIME_WINDOW_MIN * 60.0
    order = sorted(range(n), key=lambda k: facts[k][3].timestamp())
    times = [facts[k][3].timestamp() for k in order]
    by_time: list[list[int]] = [[] for _ in range(n)]
    for a in range(n):
        ia, ta = order[a], times[a]
        b = a + 1
        while b < n and times[b] - ta <= window_s + 1.0:     # +1 s guards float edge cases; the exact test runs later
            ib = order[b]
            lo, hi = (ia, ib) if ia < ib else (ib, ia)
            by_time[lo].append(hi)
            b += 1
    located = [k for k in range(n) if facts[k][5] is not None and facts[k][6] is not None]
    by_space: list[list[int]] = [[] for _ in range(n)]
    if located:
        dlat = radius_km / 110.0 + 1e-9                        # a degree of latitude is >= 110.5 km
        max_abs_lat = min(89.0, max(abs(facts[k][5]) for k in located))
        dlon = dlat / max(math.cos(math.radians(max_abs_lat)), 0.01)
        grid: dict[tuple[int, int], list[int]] = {}
        for k in located:
            grid.setdefault((math.floor(facts[k][5] / dlat), math.floor(facts[k][6] / dlon)), []).append(k)
        for (cx, cy), members in grid.items():
            near = [m for dx in (-1, 0, 1) for dy in (-1, 0, 1) for m in grid.get((cx + dx, cy + dy), ())]
            for i in members:
                by_space[i].extend(j for j in near if j > i)
    for i in range(n):
        cand = by_time[i]
        if by_space[i]:
            cand = cand + by_space[i]
        if cand:
            yield i, sorted(set(cand))


def _geometry_edge_rows(facts: list[tuple], radius_km: float, place_of=None):
    """The geometric edges, row for row as the old all-pairs loop produced them.

    2026-12-17 (operator: pairing -> linking): with place_of (fact index -> "station:CODE" or None), a pair that
    matches on SPACE ONLY and has a station-anchored fact on either side is not written: _place_rows() links each
    fact once to the station's place node instead, so "same station" is one hub, not n x (n-1) / 2 pairs. Pairs that
    match on time (time_only, both) and space-only pairs between two free positions (flight, vessel, drone) stay."""
    for i, js in _geometry_candidates(facts, radius_km):
        path_i, type_i, id_i, dt_i, _epoch_i, lat_i, lon_i, _src_i, _ts_i = facts[i]
        for j in js:
            path_j, type_j, id_j, dt_j, _epoch_j, lat_j, lon_j, _src_j, _ts_j = facts[j]
            if path_i == path_j:
                continue
            if type_i == type_j and id_i == id_j:
                continue  # same real-world instance -- concept co-occurrence, not geometry

            time_delta_min = abs((dt_i - dt_j).total_seconds()) / 60.0
            time_ok = time_delta_min <= GEO_TIME_WINDOW_MIN

            distance_km = None
            space_ok = False
            if lat_i is not None and lat_j is not None:
                distance_km = _haversine_km(lat_i, lon_i, lat_j, lon_j)
                space_ok = distance_km <= radius_km

            if not time_ok and not space_ok:
                continue
            matched = "both" if (time_ok and space_ok) else ("space_only" if space_ok else "time_only")
            if matched == "space_only" and place_of is not None and (place_of(i) or place_of(j)):
                continue  # carried by the place node (_place_rows)
            dist_str = f"{distance_km:.2f}" if distance_km is not None else ""

            ev_fwd = (f"self={type_i}:{id_i};target={type_j}:{id_j};"
                      f"distance_km={dist_str};time_delta_min={time_delta_min:.1f};"
                      f"method=haversine;matched={matched}")
            ev_rev = (f"self={type_j}:{id_j};target={type_i}:{id_i};"
                      f"distance_km={dist_str};time_delta_min={time_delta_min:.1f};"
                      f"method=haversine;matched={matched}")
            yield (path_i, "proximate_to", path_j, ev_fwd, "geometric")
            yield (path_j, "proximate_to", path_i, ev_rev, "geometric")


PLACE_PREFIX = "place:"
_PLACE_EVIDENCE_RE = re.compile(
    r"^self=(?P<self>[^;]+);place=(?P<place>[^;]+);distance_km=(?P<distance_km>[^;]*);method=(?P<method>.+)$")


def _place_rows(facts: list[tuple], radius_km: float, stations: dict[str, tuple[float, float]], place_of):
    """One link per fact to each place it sits at (2026-12-17). A station-anchored fact is `located_at` its station;
    a fact with its own position (flight, vessel, drone) is `near_place` each station within radius_km. A station
    near another station needs no edge: the place nodes carry their own coordinates (station_coordinates)."""
    seen = set()
    for i, f in enumerate(facts):
        path, itype, ident, _dt, _ep, lat, lon, _src, _ts = f
        if lat is None:
            continue
        own = place_of(i)
        if own:
            hits = [(own, 0.0, "station_anchor", "located_at")]
        else:
            hits = [(f"station:{code}", d, "haversine", "near_place")
                    for code, (slat, slon) in sorted(stations.items())
                    if (d := _haversine_km(lat, lon, slat, slon)) <= radius_km]
        for place, dist, method, relation in hits:
            key = (path, place, itype, ident)
            if key in seen:
                continue
            seen.add(key)
            yield (path, relation, PLACE_PREFIX + place,
                   f"self={itype}:{ident};place={place};distance_km={dist:.2f};method={method}", "geometric")


# Geometry v2, phase 1 (operator 2026-12-17, DESIGN-v2 sections 2-4 and 12): hubs, links and pairs within a hub.
# Written beside the v1 rows as their own index version (kind='geometric_v2'). Nothing reads v2 yet: the causal
# tier and the note blocks stay on v1 until the operator switches, and a switch back is one DELETE.
GEOMETRY_V2_KIND = "geometric_v2"
HUB_PREFIX = "hub:"
# Delay limit per hub type, minutes. PLACEHOLDERS until rgeomeasure's grid sets them (DESIGN-v2 section 6).
# Override each with SEMANTIC_HUB_DELAY_<TYPE>_MIN; HUB_PAIR_K with SEMANTIC_HUB_PAIR_K.
HUB_DELAY_MIN = {"airport": 180.0, "station": 60.0, "carrier": 60.0, "route": 360.0}
HUB_PAIR_K = 3
_HUB_EVIDENCE_RE = re.compile(r"^self=(?P<self>[^;]+);hub=(?P<hub>[^;]+);role=(?P<role>[^;]+);at=(?P<at>.*)$")
_FOLLOWS_EVIDENCE_RE = re.compile(
    r"^self=(?P<self>[^;]+);target=(?P<target>[^;]+);hub=(?P<hub>[^;]+);delay_min=(?P<delay>[^;]+);rank=(?P<rank>\d+)$")


def _hub_delay_min(hub_type: str) -> float:
    raw = os.environ.get(f"SEMANTIC_HUB_DELAY_{hub_type.upper()}_MIN", "")
    try:
        v = float(raw) if raw else HUB_DELAY_MIN[hub_type]
    except ValueError:
        v = HUB_DELAY_MIN[hub_type]
    return max(0.0, v)


def _hub_pair_k() -> int:
    try:
        return max(1, int(os.environ.get("SEMANTIC_HUB_PAIR_K", "") or HUB_PAIR_K))
    except ValueError:
        return HUB_PAIR_K


def _hub_rows(facts: list[tuple], hubs_of: list[list[tuple[str, str]]]):
    """Links (member_of_hub, one per fact per hub) and pairs within a hub (follows_in_hub, earlier note to later
    note, at most k later members per fact per hub, inside that hub type's delay limit). hubs_of[i] lists
    (hub id "type:key", role) for facts[i]. A pair never joins a note to itself or one real instance to itself."""
    members: dict[str, list[int]] = {}
    seen_links = set()
    for i, f in enumerate(facts):
        path, itype, ident, _dt, _ep, _lat, _lon, _src, ts_str = f
        for hub, role in hubs_of[i]:
            members.setdefault(hub, []).append(i)
            key = (path, hub, itype, ident)
            if key in seen_links:
                continue
            seen_links.add(key)
            yield (path, "member_of_hub", HUB_PREFIX + hub,
                   f"self={itype}:{ident};hub={hub};role={role};at={ts_str}", GEOMETRY_V2_KIND)
    k = _hub_pair_k()
    seen_pairs = set()
    for hub in sorted(members):
        limit_s = _hub_delay_min(hub.split(":", 1)[0]) * 60.0
        idx = sorted(set(members[hub]), key=lambda m: (facts[m][4], facts[m][0], facts[m][1], facts[m][2]))
        for a_pos, a in enumerate(idx):
            fa = facts[a]
            taken = 0
            for b in idx[a_pos + 1:]:
                fb = facts[b]
                delay_s = fb[4] - fa[4]
                if delay_s > limit_s + 1e-6:
                    break
                if fb[0] == fa[0] or (fb[1] == fa[1] and fb[2] == fa[2]):
                    continue
                key = (fa[0], fb[0], hub)
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                taken += 1
                yield (fa[0], "follows_in_hub", fb[0],
                       f"self={fa[1]}:{fa[2]};target={fb[1]}:{fb[2]};hub={hub};"
                       f"delay_min={delay_s / 60.0:.1f};rank={taken}", GEOMETRY_V2_KIND)
                if taken >= k:
                    break


def _flight_hubs(airline: str, ctx: dict | None) -> list[tuple[str, str]]:
    hubs = [(f"carrier:{airline}", "operator")]
    if ctx:
        o, d = ctx.get("origin"), ctx.get("destination")
        if o:
            hubs.append((f"airport:{o}", "origin"))
        if d:
            hubs.append((f"airport:{d}", "destination"))
        if o and d:
            hubs.append((f"route:{o}-{d}", "city_pair"))
    return hubs


# 2026-12-27: geometry hung every run from 12-26 11:02Z (it took 160-580 s before; the unit is killed at about 1 h,
# so no run committed and every downstream layer went stale). The phase now has a wall-clock budget. Past it, the
# geometry writes roll back to a savepoint, the phase is reported as skipped, and the rest of the compile commits.
# SEMANTIC_GEOMETRY_BUDGET_S overrides the default; 0 or less turns the budget off.
GEOMETRY_BUDGET_S_DEFAULT = 1200
_GEOMETRY_PROGRESS_S = 60
_GEOMETRY_CHECK_EVERY = 5000      # edge rows between two clock checks


# What the last assign_geometry() call did: {"skipped": bool, "reason": str}. compile_layer() reads it after the call.
# A module-level report, not a new parameter, so that stage stubs with the old one-argument shape keep working.
last_geometry_report: dict = {}


class GeometryBudgetExceeded(Exception):
    """Raised inside assign_geometry() when its wall-clock budget is spent."""


def _geometry_budget_s() -> float:
    raw = os.environ.get("SEMANTIC_GEOMETRY_BUDGET_S", "").strip()
    if not raw:
        return float(GEOMETRY_BUDGET_S_DEFAULT)
    try:
        return float(raw)
    except ValueError:
        return float(GEOMETRY_BUDGET_S_DEFAULT)


class _GeoClock:
    """Budget and progress for the geometry phase. Progress lines go to stderr, like step(), so the unit keeps them."""

    def __init__(self, budget_s: float):
        self.t0 = time.monotonic()
        self.budget_s = budget_s
        self.last_log = self.t0
        self.stage = "start"

    def elapsed(self) -> float:
        return time.monotonic() - self.t0

    def log(self, msg: str) -> None:
        print(f"semantic compile: geometry {msg} at +{self.elapsed():.0f}s", file=sys.stderr, flush=True)

    def check(self, stage: str, detail: str = "") -> None:
        self.stage = stage
        now = time.monotonic()
        if self.budget_s > 0 and now - self.t0 > self.budget_s:
            raise GeometryBudgetExceeded(f"stage={stage} {detail}".strip())
        if now - self.last_log >= _GEOMETRY_PROGRESS_S:
            self.last_log = now
            self.log(f"progress stage={stage} {detail}".strip())


def assign_geometry(conn, budget_s: float | None = None) -> int:
    """Run the geometry phase inside a savepoint, within its wall-clock budget (2026-12-27).

    Returns the edge count. When the budget is spent, every geometry write of this run rolls back, 0 is returned,
    and last_geometry_report gets skipped=True and the reason. Any other error propagates as before."""
    last_geometry_report.clear()
    clock = _GeoClock(_geometry_budget_s() if budget_s is None else budget_s)
    conn.execute("SAVEPOINT semantic_geometry")
    try:
        edges = _assign_geometry_body(conn, clock)
    except GeometryBudgetExceeded as e:
        conn.execute("ROLLBACK TO SAVEPOINT semantic_geometry")
        conn.execute("RELEASE SAVEPOINT semantic_geometry")
        reason = f"budget {clock.budget_s:.0f}s spent ({e})"
        print(f"semantic compile: WARNING geometry skipped: {reason}; geometry rows rolled back, compile continues",
              file=sys.stderr, flush=True)
        _log.warning("semantic compile: geometry skipped: %s", reason)
        last_geometry_report.update(skipped=True, reason=reason)
        return 0
    conn.execute("RELEASE SAVEPOINT semantic_geometry")
    clock.log(f"done edges={edges}")
    last_geometry_report.update(skipped=False)
    return edges


def _assign_geometry_body(conn, clock: _GeoClock) -> int:
    """Geometric reasoning Phase 0 (docs/GEOMETRIC_REASONING_DESIGN_2026-09-17.md)
    -- writes INTO semantic_note_derivations (relation='proximate_to',
    kind='geometric'), same table/graph as chronology and derivations, same
    "one graph, not a second mechanism" precedent (2026-08-24).

    Two stages, both wholesale-recomputed every run (semantic_note_instance_refs
    is TRUNCATEd by _create_schema() like every other table in _TABLES;
    semantic_note_derivations' 'geometric' rows are cleared explicitly below,
    matching assign_chronology()'s own belt-and-suspenders DELETE even though
    the whole table is already empty on the real Postgres path):

    1. EXTRACT: regex over every note's title+content for a real flight
       reference (_CALLSIGN_RE, (airline, flight_num) pair validated live
       against flight_events -- see _valid_flight_pairs()) or train reference
       (_TRAIN_RE, matching this platform's own "Train N" convention, not the
       design doc's illustrative "AMTK2157" -- checked live, this codebase
       never renders trains that way). Each found instance is resolved to a
       real position where one exists: flights via flight_events, gated to
       rows within _FLIGHT_INSTANCE_GATE_SECONDS of the note's own real
       timestamp (never "whatever's currently live" -- airline+flight_num
       recurs daily for scheduled service, so an ungated join would silently
       attach today's position to an old note about a different day's flight);
       trains via whichever station_coordinates code is also mentioned in the
       same note (Amtrak has no live per-train position feed at all --
       ustrains_departures is 0 rows, checked live 2026-09-20 -- so a train
       reference's spatial anchor IS the station it's mentioned with, and its
       temporal anchor is the note's own real timestamp, not a live train feed
       that doesn't exist). No position resolves for either kind and the
       identifier is still recorded with lat/lon NULL: real per decision #1
       (all notes are candidates), honest per this design's established
       insufficient_data convention (never fabricate a position that doesn't
       exist), NOT a bug.

    2. LINK: every pair of instance-refs from DIFFERENT notes (excluding pairs
       that are literally the same real-world instance -- two notes about the
       identical flight are a concept-co-occurrence question, not a geometric
       one) is tested against BOTH dimensions independently, per decision #3
       ("dropping a real spatial-only or time-only match would be a travesty"):
       time_delta_min <= GEO_TIME_WINDOW_MIN (30, sibling-scaled from the
       disruption-digest's days=30) and, where both sides resolved a position,
       distance_km <= _geo_proximity_radius_km() (default 25, matching this
       design's own §6 worked example). A pair passing either test gets an
       edge; `evidence` records matched=both|space_only|time_only plus the
       real distance/time-delta so a consumer can tell a strong compound match
       from a partial one, never losing the partial case. Edges are written in
       BOTH directions (proximity is symmetric; the relation isn't a temporal
       ordering the way preceded_by is) so either note's own path resolves it
       without an OR-across-two-columns query.

    Structurally honest gap, not a bug to route around: flight_events retains
    only ~30-35 days live (960,934 rows / 564,586 with position, live-checked
    2026-09-20; older rows are archived to gzipped JSONL in the vault, not
    SQL-queryable) -- so the flight side of this backfill can only ever
    resolve real positions for notes referencing a flight from within that
    live window, not the full ~7,000+-note historical corpus decision #1
    describes as the seed. The Amtrak side has no equivalent retention
    ceiling (station_coordinates is static reference data, not a live feed),
    so its coverage is bounded only by whether a note actually names both a
    train number and a station -- not by data aging out."""
    valid_pairs = _valid_flight_pairs(conn)
    stations = _known_station_codes(conn)
    radius_km = _geo_proximity_radius_km()

    conn.execute("DELETE FROM semantic_note_derivations WHERE kind='geometric'")
    conn.execute("DELETE FROM semantic_note_derivations WHERE kind='geometric_v2'")    # GEOMETRY_V2_KIND

    notes = _iter_rows(conn, """
        SELECT vd.path, vd.mtime, vd.indexed_at,
               COALESCE(nf.title, '') AS title,
               substr(COALESCE(nf.content, ''), 1, 20000) AS content
        FROM vault_documents vd
        LEFT JOIN vault_notes_fulltext nf ON nf.path = vd.path
    """)

    # (path, instance_type, identifier, dt, epoch, lat, lon, source)
    facts: list[tuple] = []
    hubs_of: list[list[tuple[str, str]]] = []       # geometry v2: the hubs of facts[i], same index
    kinds = {"flight": 0, "train": 0, "vessel": 0, "drone": 0}
    scanned = 0
    try:
        for n in notes:
            scanned += 1
            clock.check("extract", f"notes={scanned} facts={len(facts)}")
            _extract_note_facts(conn, n, valid_pairs, stations, facts, hubs_of, kinds)
    finally:
        notes.close()   # close the server-side cursor before any savepoint rollback
    clock.log(f"extract done notes={scanned} facts={len(facts)} "
              + " ".join(f"{k}={v}" for k, v in kinds.items()))
    return _write_geometry(conn, clock, facts, hubs_of, stations, radius_km)


def _extract_note_facts(conn, n, valid_pairs, stations, facts, hubs_of, kinds) -> None:
    """One note's instance-refs (unchanged logic, moved out of the loop 2026-12-27 for the budget check)."""
    dt, ts_str = _resolve_note_ts(n["mtime"], n["indexed_at"], _note_original_mtime(n["content"]))
    epoch = dt.timestamp()
    # Bounded read: a pathological single note shouldn't make extraction
    # unbounded; 20k chars comfortably covers any real vault note's body.
    text = _ALL_ANGLES_SPAN_RE.sub("", f"{n['title']}\n{n['content'][:20000]}")

    for airline, num in _extract_flight_refs(text, valid_pairs):
        ctx = _lookup_flight_context(conn, airline, num, epoch)
        pos = ctx["pos"] if ctx else None
        lat, lon = pos if pos else (None, None)
        source = "flight_events" if pos else None
        facts.append((n["path"], "flight", f"{airline}{num}", dt, epoch, lat, lon, source, ts_str))
        hubs_of.append(_flight_hubs(airline, ctx))
        kinds["flight"] += 1

    # 2026-12-16: each train takes the station written beside it (_train_station_anchors), not the note's first.
    for train_num, anchor in sorted(_train_station_anchors(text, stations).items()):
        lat, lon, source = (None, None, None)
        if anchor:
            lat, lon = stations[anchor]
            source = "station_coordinates"
        facts.append((n["path"], "train", train_num, dt, epoch, lat, lon, source, ts_str))
        hubs_of.append([(f"station:{anchor}", "anchor")] if anchor else [])
        kinds["train"] += 1

    for mmsi in sorted(_extract_vessel_refs(text)):
        pos = _lookup_vessel_position(conn, mmsi, epoch)
        lat, lon, source = pos if pos else (None, None, None)
        facts.append((n["path"], "vessel", mmsi, dt, epoch, lat, lon, source, ts_str))
        hubs_of.append([])
        kinds["vessel"] += 1

    for uas_id in sorted(_extract_drone_refs(text)):
        pos = _lookup_drone_position(conn, uas_id, epoch)
        lat, lon = pos if pos else (None, None)
        source = "drone_events" if pos else None
        facts.append((n["path"], "drone", uas_id, dt, epoch, lat, lon, source, ts_str))
        hubs_of.append([])
        kinds["drone"] += 1


def _densest_window(facts) -> int:
    """The largest number of facts inside one GEO_TIME_WINDOW_MIN window (2026-12-27 diagnostic).

    Time-only pairs grow with the square of this number, so a mass rewrite that resets many notes' mtimes shows here."""
    epochs = sorted(f[4] for f in facts)
    span = GEO_TIME_WINDOW_MIN * 60.0
    best = lo = 0
    for hi, e in enumerate(epochs):
        while e - epochs[lo] > span:
            lo += 1
        best = max(best, hi - lo + 1)
    return best


def _budgeted(rows, clock: _GeoClock, stage: str, counts: dict):
    """Yield rows unchanged; check the budget and log progress every _GEOMETRY_CHECK_EVERY rows."""
    k = 0
    for k, row in enumerate(rows, 1):
        if k % _GEOMETRY_CHECK_EVERY == 0:
            clock.check(stage, f"rows={k}")
        yield row
    counts[stage] = k


def _write_geometry(conn, clock: _GeoClock, facts, hubs_of, stations, radius_km) -> int:
    with_pos = sum(1 for f in facts if f[5] is not None)
    clock.log(f"facts={len(facts)} with_position={with_pos} densest_{GEO_TIME_WINDOW_MIN}min_window="
              f"{_densest_window(facts)}")
    refs_out = ((path, itype, ident, ts_str, lat, lon, source)
                for path, itype, ident, _dt, _epoch, lat, lon, source, ts_str in facts)
    _write_batches(conn,
        "INSERT OR IGNORE INTO semantic_note_instance_refs VALUES (?,?,?,?,?,?,?)", refs_out)
    clock.check("instance_refs", f"refs={len(facts)}")

    # 2026-12-16: was an all-pairs loop (n^2/2 checks in Python; 22 min of the compile). The same pairs are now
    # found as the union of two candidate sets, then put through the SAME tests in the SAME order (i, then j):
    #   - time: facts sorted by epoch, so every j within GEO_TIME_WINDOW_MIN of i is a short forward scan;
    #   - space: facts with coordinates bucketed on a grid whose cells are at least radius_km on each side, so
    #     every j within radius_km of i sits in i's cell or one of the 8 around it.
    # The output rows are identical to the old loop (tests/second_brain/test_geometry_sweep_20261216.py).
    # 2026-12-17: station-anchored facts link once to their station's place node (_place_rows); the space-only
    # pairs between them are no longer written (2,195,468 rows before the 12-16 parse fix, 592,016 after).
    code_at = {(round(la, 6), round(lo, 6)): code for code, (la, lo) in stations.items()}

    def place_of(k):
        f = facts[k]
        if f[7] != "station_coordinates" or f[5] is None:
            return None
        code = code_at.get((round(f[5], 6), round(f[6], 6)))
        return f"station:{code}" if code else None

    counts: dict = {}

    def edge_rows():
        yield from _budgeted(_geometry_edge_rows(facts, radius_km, place_of), clock, "pair_edges", counts)
        yield from _budgeted(_place_rows(facts, radius_km, stations, place_of), clock, "place_edges", counts)
        # 2026-12-18: v2 index version beside v1 (GEOMETRY_V2_KIND)
        yield from _budgeted(_hub_rows(facts, hubs_of), clock, "hub_edges", counts)

    total = _write_batches(conn,
        "INSERT OR IGNORE INTO semantic_note_derivations VALUES (?,?,?,?,?)", edge_rows())
    clock.log("edges " + " ".join(f"{k}={v}" for k, v in counts.items()))
    return total


# Geometric reasoning Phase 2 (design doc §3, "provable tier"). Both numbers
# are the design's own locked-in 2026-09-17 decision -- deliberately the SAME
# values already governing every analyze_* function in common/db.py
# (analyze_flight_number_patterns, analyze_train_patterns,
# analyze_vessel_patterns all take min_samples=5; analyze_disruption_weather_split
# takes days=30), not new constants invented for this layer.
CAUSAL_WINDOW_DAYS = 30
CAUSAL_MIN_SAMPLES = 5

# Bounded per-entity-pair note-pair sample. Direction is a majority test and
# evidence quotes at most 3, so retaining more buys nothing and was the main
# term in the 2026-09-22 OOM (465M against a 384M ceiling).
_PAIR_SAMPLE_CAP = 64
CAUSAL_MATCH = "both"     # 2026-12-17: the only geometric match that counts as co-location for causal N
_CAUSAL_PROGRESS_EVERY = 1000
_CAUSAL_TOUCH_S = 60

_CAUSAL_EVIDENCE_RE = re.compile(
    r"^self=(?P<self>[^;]+);target=(?P<target>[^;]+);n=(?P<n>\d+);"
    r"expected=(?P<expected>[^;]+);lift=(?P<lift>[^;]+);"
    r"lead_lag_min=(?P<lead_lag_min>[^;]*);direction=(?P<direction>[^;]+);"
    r"event_lead_lag_min=(?P<event_lead_lag_min>[^;]*);"
    r"event_direction=(?P<event_direction>[^;]+);event_n=(?P<event_n>\d+);"
    r"window_days=(?P<window_days>\d+);samples=(?P<samples>.*)$"
)


def assign_causal_associations(conn, window_days: int = CAUSAL_WINDOW_DAYS,
                               min_samples: int = CAUSAL_MIN_SAMPLES) -> int:
    """Geometric reasoning Phase 2 -- the PROVABLE tier, aggregating Phase 1's
    per-instance `proximate_to` edges into per-entity-pair statistical
    associations (relation='statistically_associated', kind='causal').

    Same one graph as derivations/chronology/geometry, per the 2026-08-24
    precedent the operator set explicitly ("I don't want it as a second
    mechanism... I want it baked into the causal chain"). `kind` is what keeps
    the tiers honest, not a separate table or query surface.

    WHAT IT COMPUTES, per design doc §3:
      * N            -- how many DISTINCT note-pairs co-locate entity A with
                        entity B. Phase 1 writes each pair twice (both
                        directions, proximity being symmetric), so the pair is
                        canonicalised before counting or N would double.
      * Baseline     -- how often A and B each occur independently, as a share
                        of in-window notes. `expected` is the co-occurrence
                        count independence alone would predict
                        (n_A * n_B / n_notes); `lift` is observed/expected.
                        Lift near 1.0 means "these two show up together exactly
                        as often as chance would put them together" -- which is
                        the whole point of measuring a baseline at all, and the
                        reason a raw co-occurrence count is NOT evidence.
      * Direction    -- taken from the SAME note pairs' existing `preceded_by`
                        chronological edges (kind='chronological'), never
                        recomputed from timestamps here. If A's note reliably
                        precedes B's, direction=a_leads_b and lead_lag_min is
                        the median gap; if the order is inconsistent,
                        direction=ambiguous and the interval is omitted rather
                        than averaged into a meaningless number.
      * Minimum-N    -- nothing below `min_samples` is written at all.

    HONEST DEVIATION from the design doc's illustrative example, recorded
    rather than quietly resolved: §3 says "per entity-type pair (e.g. 'NEC
    Amtrak delay' x 'DCA arrival delay')". This platform has no delay-EVENT
    taxonomy -- semantic_note_instance_refs stores concrete identifiers
    (flight:DAL8, train:2157), and instance_type is only 'flight'|'train'
    (vessel/drone added 2026-10-22), so a
    literal type-pair reading yields three useless buckets. Associating
    identifier pairs is what the data actually supports, and it is strictly
    more drillable: every edge names the two real entities and carries sample
    note paths. If an event-class taxonomy is built later, this aggregates up
    to it without re-deriving anything.

    SHAPE OF THE ROW: `path` is the most recent in-window note evidencing the
    association (real, drillable), `target` is the partner ENTITY string, not a
    note. An entity target does not resolve to a vault note and is returned by
    trace_causal_chain() as a terminal leaf -- the behaviour Phase 1 already
    designed for, since most authored Provenance targets are free text too.
    One row per ordered entity pair, not one per evidencing note-pair, so this
    stays compact against Phase 1's ~900k edges.

    NOT causation. The relation is 'statistically_associated' and every
    consumer-facing string says associated. Two flights sharing an approach
    corridor will co-occur constantly with high lift and mean nothing causal.
    Lift and N are reported so a reader can judge; they are never asserted as
    cause, per §6's framing rules.

    READ lead_lag_min CAREFULLY -- it is the interval between the NOTES, not
    between the real-world movements. Much of this vault is daily digests, so a
    genuine daily service pattern shows up as lead_lag_min near 1440 (observed
    live: 1435.3 between two NEC trains). That is the notes being a day apart,
    not one train trailing another by a day. Treated as an event interval it
    would be nonsense; treated as "these appear in consecutive daily notes,
    consistently in this order" it is real and useful. A true
    event-to-event interval needs per-event timestamps this layer does not
    have, and is deliberately not faked here."""
    conn.execute("DELETE FROM semantic_note_derivations WHERE kind='causal'")

    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)

    # In-window notes, and how many distinct notes each entity appears in.
    # instance_refs is the right source for the baseline (it is one row per
    # note x entity), NOT the edge table, whose counts are already pair-shaped.
    in_window: dict[str, set[str]] = {}
    note_ts: dict[str, datetime] = {}
    for r in conn.execute(
            "SELECT path, instance_type, identifier, note_ts "
            "FROM semantic_note_instance_refs").fetchall():
        ts = _parse_note_ts(r["note_ts"])
        if ts is None:
            continue
        if ts < cutoff:
            continue
        ent = f"{r['instance_type']}:{r['identifier']}"
        in_window.setdefault(ent, set()).add(r["path"])
        note_ts[r["path"]] = ts

    n_notes = len({p for paths in in_window.values() for p in paths})
    if n_notes < 2:
        return 0

    # Canonicalised co-occurrence counts, plus a BOUNDED sample of the
    # note-pairs backing each one (direction + drill-down evidence).
    #
    # 2026-09-22 memory rewrite, after the first version was OOM-killed in
    # production at 465M against this unit's 384M ceiling. The original held
    # every note-pair for every entity-pair as a set of (path, target) string
    # tuples -- up to ~900k long-string tuples -- and materialised all 902,518
    # edge rows at once via fetchall(). It ran fine on the host, where no
    # cgroup limit applies, which is exactly why it was not caught before
    # deploying. Three changes, none of which alter a single output value:
    #
    #   1. N is COUNTED, not accumulated in a set. Phase 1 writes each
    #      note-pair exactly twice per entity-pair (both directions, and its
    #      PK includes the evidence string, so no third row can collide), so
    #      the exact distinct count is rows/2 -- no set required to dedupe.
    #   2. Only _PAIR_SAMPLE_CAP note-pairs are retained per entity-pair.
    #      Direction is a majority test over pairs; a bounded sample answers it
    #      identically once the sample exceeds the 5-sample floor by this much,
    #      and the evidence field only ever quotes 3 of them anyway.
    #   3. Rows are streamed with fetchmany() instead of fetchall(), so peak
    #      memory no longer scales with the edge count at all.
    pair_notes: dict[tuple[str, str], set[int]] = {}
    npair_id: dict[tuple[str, str], int] = {}
    npair_of: list[tuple[str, str]] = []
    # 2026-12-17 (operator: rework the causal link logic): only pairs that matched on BOTH time and place count as
    # co-location. A place-only pair (the same station three weeks apart) or a time-only pair (two notes written in
    # the same half hour) is not evidence that two events go together; before the 12-16 parse fix they were 98% of
    # the geometric rows and set most of the N values here. Place links (located_at / near_place) are not pairs and
    # never feed this step.
    for r in _iter_rows(conn,
            "SELECT path, target, evidence FROM semantic_note_derivations "
            "WHERE kind='geometric' AND relation='proximate_to' "
            f"AND evidence LIKE '%matched={CAUSAL_MATCH}'"):   # a fixed constant: no parameters (raw cursor on Postgres)
        m = _GEOMETRY_EVIDENCE_RE.match(r["evidence"] or "")
        if not m or m.group("matched") != CAUSAL_MATCH:
            continue
        a, b = m.group("self"), m.group("target")
        if a == b:
            continue
        pa, pb = r["path"], r["target"]
        if pa not in note_ts or pb not in note_ts:
            continue  # outside the rolling window
        npair = (pa, pb) if pa < pb else (pb, pa)
        nid = npair_id.get(npair)
        if nid is None:
            nid = npair_id[npair] = len(npair_of)
            npair_of.append(npair)
        key = (a, b) if a < b else (b, a)
        pair_notes.setdefault(key, set()).add(nid)

    # Chronological order between note pairs, read from the edges Phase 1.5
    # already wrote. Deliberately not recomputed from timestamps: preceded_by
    # is the platform's own answer to "which came first", and a second,
    # slightly-different answer computed here is exactly the "second mechanism"
    # failure the 2026-08-24 correction was about.
    precedes: set[tuple[str, str]] = set()
    for r in conn.execute(
            "SELECT path, target FROM semantic_note_derivations "
            "WHERE kind='chronological' AND relation='preceded_by'").fetchall():
        precedes.add((r["path"], r["target"]))

    # Baseline is computed INSIDE the proximity graph, not over raw note
    # counts, and the distinction is not academic. N counts note-PAIRS; a
    # baseline built from note counts (n_a * n_b / n_notes) mixes units and
    # inflates every lift -- measured on the live graph it produced lifts of
    # 28-64x for ordinary daily Amtrak service, which would have made "measured
    # against chance" worthless exactly where the design doc demands it be
    # meaningful.
    #
    # The right null model is: of all note-pairs that passed Phase 1's
    # proximity test at all, how often would A and B land together by chance,
    # given how often each appears in that graph? Both terms are then in
    # pair-units and lift is interpretable -- ~1.0 means "no more often than
    # the proximity graph's own structure already predicts".
    # Both baseline terms are counts of DISTINCT note-pairs, and they must be
    # derived from the sets, never by summing per-entity-pair counts: one
    # note-pair commonly backs several entity-pairs (a note naming six flights
    # backs fifteen), so summing counts it repeatedly and inflates the two
    # terms unequally. Measured 2026-09-22 when that shortcut was tried,
    # median lift moved 1.09 -> 0.84 and the maximum blew out from 100 to
    # 9,256 -- silently wrong, because every individual number still looked
    # plausible.
    total_pairs = len(npair_of)
    pulse = _Pulse(conn)
    ent_pairs: dict[str, set[int]] = {}
    for (a, b), nids in pair_notes.items():
        pulse()
        ent_pairs.setdefault(a, set()).update(nids)
        ent_pairs.setdefault(b, set()).update(nids)

    path_ents: dict[str, set[str]] = {}
    for ent, paths in in_window.items():
        pulse()
        for pth in paths:
            path_ents.setdefault(pth, set()).add(ent)

    print("semantic compile: causal: reading movement times", file=sys.stderr, flush=True)
    event_times = _entity_event_times(conn, window_days)
    # 2026-12-14 (18:58Z): this phase ran past the compile's 10-min idle-in-transaction limit and the whole compile
    # was lost after 2,411 s. Everything below is Python between statements: the transaction sat idle while every
    # entity pair rebuilt its partner's event-time list. Each entity's times are now built once, finished rows are
    # written in batches as they accumulate, a progress line goes out every _CAUSAL_PROGRESS_EVERY pairs, and a
    # stretch with nothing to write still touches the session every _CAUSAL_TOUCH_S, so the limit only fires on a
    # session that has really stopped.
    times_of = {ent: [t for t, _ in evs] for ent, evs in event_times.items()}
    insert_sql = "INSERT OR IGNORE INTO semantic_note_derivations VALUES (?,?,?,?,?)"
    written = 0
    last_touch = started = time.monotonic()
    print(f"semantic compile: causal: {len(pair_notes)} entity pairs, {total_pairs} note pairs, "
          f"{len(event_times)} entities with movements", file=sys.stderr, flush=True)

    out: list[tuple] = []
    for done, ((a, b), nids) in enumerate(pair_notes.items(), 1):
        if done % _CAUSAL_PROGRESS_EVERY == 0:
            print(f"semantic compile: causal: {done}/{len(pair_notes)} pairs, {written + len(out)} rows "
                  f"({time.monotonic() - started:.0f}s)", file=sys.stderr, flush=True)
        if len(out) >= _COMPILE_BATCH_ROWS:
            written += _write_batches(conn, insert_sql, out)
            out = []
            last_touch = time.monotonic()
        elif time.monotonic() - last_touch >= _CAUSAL_TOUCH_S:
            conn.execute("SELECT 1").fetchone()
            last_touch = time.monotonic()
        n = len(nids)
        if n < min_samples:
            continue
        npairs = [npair_of[i] for i in nids]

        p_a, p_b = len(ent_pairs.get(a, ())), len(ent_pairs.get(b, ()))
        expected = (p_a * p_b) / total_pairs if total_pairs else 0.0
        lift = (n / expected) if expected > 0 else float("inf")

        # Direction + lead/lag, from preceded_by only.
        a_first = b_first = 0
        gaps: list[float] = []
        for pa, pb in npairs:
            a_note = pa if a in path_ents.get(pa, ()) else pb
            b_note = pb if a_note == pa else pa
            if (a_note, b_note) in precedes:
                a_first += 1
            elif (b_note, a_note) in precedes:
                b_first += 1
            else:
                continue
            gaps.append(abs((note_ts[b_note] - note_ts[a_note]).total_seconds()) / 60.0)

        decided = a_first + b_first
        if decided and max(a_first, b_first) / decided >= 0.8 and gaps:
            direction = "a_leads_b" if a_first > b_first else "b_leads_a"
            gaps.sort()
            lead_lag = f"{gaps[len(gaps) // 2]:.1f}"
        else:
            # Inconsistent ordering, or no chronological edge joins these notes
            # at all. Reporting an averaged interval here would invent a
            # precision the data does not have.
            direction, lead_lag = "ambiguous", ""

        # Second, independent channel: the entities' REAL movements. The note
        # channel above answers "in what order were these written about"; this
        # answers "in what order did they actually move". They are reported
        # side by side and never merged -- when they disagree that IS the
        # finding (e.g. a diversion written up hours after it happened).
        ev_dir, ev_lag, ev_n = _event_lead_lag(
            event_times.get(a, []), event_times.get(b, []), times_of.get(b))

        sample = ";".join(sorted(p for p, _ in sorted(npairs))[:3])
        newest = max(npairs, key=lambda np: max(note_ts[np[0]], note_ts[np[1]]))
        anchor = max(newest, key=lambda p: note_ts[p])

        _flip = {"a_leads_b": "b_leads_a", "b_leads_a": "a_leads_b"}
        for self_ent, other_ent, dirn, edirn in (
                (a, b, direction, ev_dir),
                (b, a, _flip.get(direction, "ambiguous"), _flip.get(ev_dir, "ambiguous"))):
            ev = (f"self={self_ent};target={other_ent};n={n};"
                  f"expected={expected:.2f};lift={lift:.2f};"
                  f"lead_lag_min={lead_lag};direction={dirn};"
                  f"event_lead_lag_min={ev_lag};event_direction={edirn};event_n={ev_n};"
                  f"window_days={window_days};samples={sample}")
            out.append((anchor, "statistically_associated", other_ent, ev, "causal"))

    written += _write_batches(conn, insert_sql, out)
    print(f"semantic compile: causal: done, {written} rows in {time.monotonic() - started:.0f}s",
          file=sys.stderr, flush=True)
    return written


def _entities_of(in_window: dict[str, set[str]], path: str) -> set[str]:
    """Which entities a given note references, inverted from the baseline map
    already in memory -- avoids a second pass over instance_refs per pair."""
    return {ent for ent, paths in in_window.items() if path in paths}


# Real-world movement channel for Phase 2 (operator directive 2026-09-22:
# lead/lag "should both be between real world movements as well as the notes").
# ±6h is the pairing horizon for "these two movements are the same episode" --
# wider and a morning departure starts matching an evening one purely because
# both exist; narrower and a genuine multi-hour knock-on gets dropped.
_EVENT_PAIR_HORIZON_MIN = 360


def _parse_event_ts(val) -> float | None:
    """Epoch seconds from the several shapes these tables actually store:
    epoch floats (flight_events), ISO-with-Z (flight_ooooi_times), and
    ISO-with-offset (train_events). Returns None rather than guessing."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val) or None
    s = str(val).strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _entity_event_times(conn, window_days: int) -> dict[str, list[tuple[float, str]]]:
    """entity -> sorted [(epoch, event_kind)] of REAL movements, not notes.

    This is the channel that makes lead/lag mean what an operator expects.
    Sources, in order of how directly they describe a movement:

      * flight_ooooi_times -- OUT/OFF/ON/IN, the actual phase movements. These
        only became usable on 2026-09-22; before that the table held 4 rows
        because of the watchlist gate + ON CONFLICT bugs fixed the same day.
      * flight_events -- departure_time/arrival_time where the feed supplied
        them (frequently NULL, so this supplements OOOI, never replaces it).
      * fdps_diversion_continuations -- a diversion is exactly the kind of
        disruptive event the operator named, and it is keyed by callsign.
      * train_events -- estimated_time per station (the real movement),
        falling back to scheduled_time when no estimate exists.

    Entity strings match semantic_note_instance_refs: 'flight:DAL8',
    'train:97'."""
    cutoff = time.time() - window_days * 86400
    out: dict[str, list[tuple[float, str]]] = {}

    def add(ent: str, ts: float | None, kind: str) -> None:
        if ts and ts >= cutoff:
            out.setdefault(ent, []).append((ts, kind))

    # 2026-12-16 root cause of the 12-14..12-16 compile failures: these four reads were whole-table fetchall()s
    # (flight_events alone is 7.3 GB), filtered to the window in Python while the transaction sat idle past the
    # compile's 10-min limit. Each read now asks the server for the window only, and streams it (every batch of
    # _COMPILE_BATCH_ROWS is a server round trip, so the session is never idle for long). The add() filter above
    # still applies the exact cutoff; the SQL bounds only drop rows that add() would drop:
    #   - flight_ooooi_times: a row last updated before the cutoff (less a day) holds no time inside the window;
    #   - flight_events: departure_time/arrival_time are epochs, compared directly;
    #   - train_events: a stop fetched more than two days before the cutoff is not a stop inside the window.
    lo = int(cutoff) - 86400
    lo_train = int(cutoff) - 2 * 86400
    for r in _iter_rows(conn,
            "SELECT airline, flight_num, airline_out_time, airline_off_time, "
            "airline_on_time, airline_in_time FROM flight_ooooi_times "
            "WHERE airline IS NOT NULL AND flight_num IS NOT NULL "
            f"AND (updated_at IS NULL OR updated_at >= {lo})"):
        ent = f"flight:{r['airline']}{r['flight_num']}"
        for col, kind in (("airline_out_time", "out"), ("airline_off_time", "off"),
                          ("airline_on_time", "on"), ("airline_in_time", "in")):
            add(ent, _parse_event_ts(r[col]), kind)

    for r in _iter_rows(conn,
            "SELECT airline, flight_num, departure_time, arrival_time "
            "FROM flight_events WHERE airline IS NOT NULL AND flight_num IS NOT NULL "
            f"AND (departure_time >= {int(cutoff)} OR arrival_time >= {int(cutoff)})"):
        ent = f"flight:{r['airline']}{r['flight_num']}"
        add(ent, _parse_event_ts(r["departure_time"]), "dep")
        add(ent, _parse_event_ts(r["arrival_time"]), "arr")

    for r in _iter_rows(conn,
            "SELECT callsign, diversion_detected_at FROM fdps_diversion_continuations "
            "WHERE callsign IS NOT NULL"):
        add(f"flight:{r['callsign']}", _parse_event_ts(r["diversion_detected_at"]), "diversion")

    for r in _iter_rows(conn,
            "SELECT train_number, scheduled_time, estimated_time FROM train_events "
            f"WHERE train_number IS NOT NULL AND (fetched_at IS NULL OR fetched_at >= {lo_train})"):
        ts = _parse_event_ts(r["estimated_time"]) or _parse_event_ts(r["scheduled_time"])
        add(f"train:{r['train_number']}", ts, "train_stop")

    for ent in out:
        out[ent].sort()
    return out


def _event_lead_lag(ev_a: list[tuple[float, str]],
                    ev_b: list[tuple[float, str]],
                    b_times: list[float] | None = None) -> tuple[str, str, int]:
    """(direction, median_signed_minutes_as_str, n_matched) between two
    entities' REAL movements.

    For each movement of A, the temporally nearest movement of B within
    ±_EVENT_PAIR_HORIZON_MIN is paired with it and the signed gap recorded.
    Median, not mean -- one diversion or one held train should not drag the
    interval. Direction is only claimed when at least 80% of matched pairs
    agree on sign, the same consistency bar the note channel uses; otherwise
    'ambiguous' with no interval, because an averaged interval over
    inconsistent ordering is a fabricated number."""
    if not ev_a or not ev_b:
        return "ambiguous", "", 0
    if b_times is None:   # callers in a loop pass the entity's times, built once
        b_times = [t for t, _ in ev_b]
    horizon = _EVENT_PAIR_HORIZON_MIN * 60
    deltas: list[float] = []
    for ta, _ in ev_a:
        i = bisect.bisect_left(b_times, ta)
        best = None
        for j in (i - 1, i):
            if 0 <= j < len(b_times):
                d = b_times[j] - ta
                if abs(d) <= horizon and (best is None or abs(d) < abs(best)):
                    best = d
        if best is not None:
            deltas.append(best / 60.0)
    if not deltas:
        return "ambiguous", "", 0
    a_first = sum(1 for d in deltas if d > 0)   # B happens after A -> A leads
    b_first = sum(1 for d in deltas if d < 0)
    decided = a_first + b_first
    if not decided or max(a_first, b_first) / decided < 0.8:
        return "ambiguous", "", len(deltas)
    deltas.sort()
    median = deltas[len(deltas) // 2]
    return ("a_leads_b" if a_first > b_first else "b_leads_a",
            f"{abs(median):.1f}", len(deltas))


CLUSTER_MIN_SIZE = 3

_CLUSTER_EVIDENCE_RE = re.compile(
    r"^member=(?P<member>[^;]+);cluster=(?P<cluster>[^;]+);size=(?P<size>\d+);"
    r"internal_edges=(?P<internal_edges>\d+);median_lift=(?P<median_lift>[^;]+);"
    r"provable=(?P<provable>\d+);plausible=(?P<plausible>\d+);members=(?P<members>.*)$"
)


def assign_clusters(conn, min_size: int = CLUSTER_MIN_SIZE) -> int:
    """Geometric reasoning Phase 3 (design doc §4) -- `member_of_cluster`.

    Deterministic connected-components over the Phase 2 association graph.
    Components rather than modularity: §4 offers either, and components have no
    seed, no iteration count and no tunable resolution parameter. That matters
    more than tighter communities would, because ontology.json's own governance
    rule is "deterministic and reviewable, never LLM-in-the-loop" -- a
    clustering whose output shifted between runs on identical data could not be
    audited, and auditability is this layer's whole claim.

    EDGE SET -- associations at or above chance only (lift >= 1.0).
    §4 describes clusters as groups that "repeatedly show up interlinked". A
    pair with lift < 1.0 co-occurs LESS than chance: real evidence, but
    evidence of separation, and folding it in would assert belonging from data
    saying the opposite. Measured live 2026-09-22: 1,044 of 1,466 association
    edges sit at or below chance, so including them collapses nearly everything
    into one meaningless mega-component. This threshold is an INTERPRETATION of
    §4's wording, not a number the design doc states -- surfaced here as an
    operator decision rather than buried in the code.

    TIER PRESERVATION, per §4's explicit requirement that "each member edge
    carries its own plausible/provable tier ... the tiering doesn't get lost at
    the group level": every cluster records how many internal edges are
    provable (lift >= 2.0 -- at least twice chance) versus plausible
    (1.0 <= lift < 2.0), plus the cluster's median lift. A cluster of "3
    plausible, 1 provable" reads as exactly that, never flattened to one
    confidence number.

    Cluster ids are content-derived (`cluster:<alphabetically-first member>`),
    not sequential, so the same entity set yields the same id across runs and
    two compiles can be diffed meaningfully."""
    conn.execute("DELETE FROM semantic_note_derivations WHERE kind='cluster'")

    adj: dict[str, set[str]] = {}
    lifts: dict[tuple[str, str], float] = {}
    anchors: dict[str, str] = {}
    for r in conn.execute(
            "SELECT path, evidence FROM semantic_note_derivations "
            "WHERE kind='causal'").fetchall():
        m = _CAUSAL_EVIDENCE_RE.match(r["evidence"] or "")
        if not m:
            continue
        try:
            lift = float(m.group("lift"))
        except ValueError:
            continue
        if lift < 1.0:
            continue
        a, b = m.group("self"), m.group("target")
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
        lifts[(a, b) if a < b else (b, a)] = lift
        anchors.setdefault(a, r["path"])

    seen: set[str] = set()
    out: list[tuple] = []
    for start in sorted(adj):
        if start in seen:
            continue
        stack, comp = [start], []
        seen.add(start)
        while stack:                      # iterative: a deep component must not
            cur = stack.pop()             # blow the recursion limit
            comp.append(cur)
            for nxt in adj[cur]:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        if len(comp) < min_size:
            continue

        comp.sort()
        members = set(comp)
        internal = sorted(lv for (x, y), lv in lifts.items()
                          if x in members and y in members)
        provable = sum(1 for lv in internal if lv >= 2.0)
        plausible = len(internal) - provable
        median_lift = internal[len(internal) // 2] if internal else 0.0
        cluster_id = f"cluster:{comp[0]}"
        member_str = ",".join(comp[:12]) + (",..." if len(comp) > 12 else "")

        for ent in comp:
            # `member=` is FIRST and is what makes this row unique. The table's
            # PK is (path, relation, target, evidence); without the member in
            # the evidence, every entity in a cluster shares the same target
            # (the cluster id) and the same evidence, so members collapse to
            # one row per distinct anchor path and INSERT OR IGNORE silently
            # drops the rest. Observed 2026-09-22: 60 rows built, 6 stored,
            # and the function still returned 60 because it counted attempted
            # inserts. It also left the row unable to say WHICH entity it was
            # a membership record for, which is the one thing it exists to say.
            ev = (f"member={ent};cluster={cluster_id};size={len(comp)};"
                  f"internal_edges={len(internal)};median_lift={median_lift:.2f};"
                  f"provable={provable};plausible={plausible};members={member_str}")
            out.append((anchors.get(ent, cluster_id), "member_of_cluster",
                        cluster_id, ev, "cluster"))

    _write_batches(conn,
        "INSERT OR IGNORE INTO semantic_note_derivations VALUES (?,?,?,?,?)", out)
    return len(out)


# Concept-level association (2026-10-22, operator approval under the freeze).
# The transit tiers above measure flight/train identifiers that land together
# in place and time; nothing measured which CONCEPTS land together in notes,
# which is the ontology-level proximity the investor material describes. Same
# method, other unit: a note is the co-occurrence window, lift is measured
# against chance over curated notes, and nothing below the shared min-N floor
# (CAUSAL_MIN_SAMPLES, the analyze_* convention) is written.
CONCEPT_ASSOC_FACETS = ("domain", "entity")
# Clusters join concept edges at or above this lift. Not the transit tier's
# 1.0: one curated note carries several domains and entities, so concept
# pairs sit above chance far more often than identifier pairs do, and a 1.0
# floor risks the one-mega-component failure assign_clusters() measured on
# 2026-09-22. 2.0 is that function's own "provable" line. Tunable without a
# code change.
def _concept_cluster_min_lift() -> float:
    try:
        return float(os.getenv("SEMANTIC_CONCEPT_CLUSTER_MIN_LIFT", "2.0"))
    except ValueError:
        return 2.0


_CONCEPT_EVIDENCE_RE = re.compile(
    r"^self=concept:(?P<self>[^;]+);target=concept:(?P<target>[^;]+);n=(?P<n>\d+);"
    r"expected=(?P<expected>[^;]+);lift=(?P<lift>[^;]+);tier=(?P<tier>[^;]+);"
    r"notes=(?P<notes>\d+);samples=(?P<samples>.*)$"
)


def assign_concept_associations(conn, m: SemanticModel,
                                min_samples: int = CAUSAL_MIN_SAMPLES) -> int:
    """`concept_associated` / kind='conceptual': concept pairs that are filed
    on the same curated notes more (or less) often than chance.

      * Units are notes. N = curated notes filed under both concepts;
        expected = n_a * n_b / notes; lift = N / expected.
      * Only DIRECT filings count (rules other than broader_closure), and a
        pair where one concept is in the other's closure (broader ancestor,
        or an entity's own domain) is skipped: that pair co-occurs by
        construction, and measuring it would report the ontology back to
        itself as a finding.
      * Raw feed items are excluded (is_curated=0), same as the curated
        search path: the RSS pool is filed by catalog category, not by what
        a note says.
      * Rows go both directions so either concept's side resolves without an
        OR query; `path` is the most recent note evidencing the pair (real
        mtime), so --trace and query_all_angles() land on a real note.
      * Every pair at or above min_samples is written, lift < 1.0 included:
        evidence of separation is still evidence. Tier: provable at lift >=
        2.0, plausible at 1.0 <= lift < 2.0, below_chance under 1.0.
    Associated, never causes."""
    conn.execute("DELETE FROM semantic_note_derivations WHERE kind='conceptual'")

    facets = set(CONCEPT_ASSOC_FACETS)
    by_note: dict[str, set[str]] = {}
    for r in conn.execute(
            "SELECT path, concept_id, facet FROM semantic_note_concepts "
            "WHERE is_curated = 1 AND rule != 'broader_closure'").fetchall():
        if r["facet"] in facets:
            by_note.setdefault(r["path"], set()).add(r["concept_id"])
    if not by_note:
        return 0

    ts_of: dict[str, float] = {}
    orig = _original_mtimes(conn)
    for r in conn.execute("SELECT path, mtime, indexed_at FROM vault_documents").fetchall():
        if r["path"] in by_note:
            try:
                ts_of[r["path"]] = _resolve_note_ts(r["mtime"], r["indexed_at"], orig.get(r["path"]))[0].timestamp()
            except (TypeError, ValueError):
                ts_of[r["path"]] = 0.0

    closure = {c: set(m.closure(c)) for cs in by_note.values() for c in cs}
    n_notes = len(by_note)
    n_of: dict[str, int] = {}
    pair_notes: dict[tuple[str, str], list[str]] = {}
    for path in sorted(by_note):
        cs = sorted(by_note[path])
        for c in cs:
            n_of[c] = n_of.get(c, 0) + 1
        for i, a in enumerate(cs):
            for b in cs[i + 1:]:
                if b in closure[a] or a in closure[b]:
                    continue
                pair_notes.setdefault((a, b), []).append(path)

    out: list[tuple] = []
    for (a, b), paths in sorted(pair_notes.items()):
        n = len(paths)
        if n < min_samples:
            continue
        expected = n_of[a] * n_of[b] / n_notes
        lift = n / expected if expected else 0.0
        tier = "provable" if lift >= 2.0 else "plausible" if lift >= 1.0 else "below_chance"
        recent = sorted(paths, key=lambda p: (ts_of.get(p, 0.0), p), reverse=True)
        anchor = recent[0]
        samples = "|".join(recent[:3])
        for x, y in ((a, b), (b, a)):
            ev = (f"self=concept:{x};target=concept:{y};n={n};expected={expected:.2f};"
                  f"lift={lift:.2f};tier={tier};notes={n_notes};samples={samples}")
            out.append((anchor, "concept_associated", f"concept:{y}", ev, "conceptual"))

    _write_batches(conn,
        "INSERT OR IGNORE INTO semantic_note_derivations VALUES (?,?,?,?,?)", out)
    return len(out)


def assign_concept_clusters(conn, min_size: int = CLUSTER_MIN_SIZE,
                            min_lift: float | None = None) -> int:
    """`member_of_concept_cluster` / kind='concept_cluster': connected
    components of size >= min_size over concept_associated edges at or above
    min_lift (_concept_cluster_min_lift(), default 2.0). Same deterministic
    components, content-derived ids and tier counts as assign_clusters()."""
    conn.execute("DELETE FROM semantic_note_derivations WHERE kind='concept_cluster'")
    min_lift = _concept_cluster_min_lift() if min_lift is None else min_lift

    adj: dict[str, set[str]] = {}
    lifts: dict[tuple[str, str], float] = {}
    anchors: dict[str, str] = {}
    for r in conn.execute(
            "SELECT path, evidence FROM semantic_note_derivations "
            "WHERE kind='conceptual'").fetchall():
        mm = _CONCEPT_EVIDENCE_RE.match(r["evidence"] or "")
        if not mm:
            continue
        lift = float(mm.group("lift"))
        if lift < min_lift:
            continue
        a, b = mm.group("self"), mm.group("target")
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
        lifts[(a, b) if a < b else (b, a)] = lift
        anchors.setdefault(a, r["path"])

    seen: set[str] = set()
    out: list[tuple] = []
    for start in sorted(adj):
        if start in seen:
            continue
        stack, comp = [start], []
        seen.add(start)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nxt in adj[cur]:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        if len(comp) < min_size:
            continue
        comp.sort()
        members = set(comp)
        internal = sorted(lv for (x, y), lv in lifts.items() if x in members and y in members)
        provable = sum(1 for lv in internal if lv >= 2.0)
        median_lift = internal[len(internal) // 2] if internal else 0.0
        cluster_id = f"concept_cluster:{comp[0]}"
        member_str = ",".join(comp[:12]) + (",..." if len(comp) > 12 else "")
        for c in comp:
            ev = (f"member=concept:{c};cluster={cluster_id};size={len(comp)};"
                  f"internal_edges={len(internal)};median_lift={median_lift:.2f};"
                  f"provable={provable};plausible={len(internal) - provable};"
                  f"min_lift={min_lift:g};members={member_str}")
            out.append((anchors.get(c, cluster_id), "member_of_concept_cluster",
                        cluster_id, ev, "concept_cluster"))

    _write_batches(conn,
        "INSERT OR IGNORE INTO semantic_note_derivations VALUES (?,?,?,?,?)", out)
    return len(out)


def concept_angles(conn, path: str, limit: int = 8) -> dict:
    """The concept side of query_all_angles(): this note's direct domain and
    entity concepts, their strongest above-chance associations (lift desc,
    then N), and the concept clusters they belong to. Read-only."""
    own = sorted({r["concept_id"] for r in conn.execute(
        "SELECT concept_id, facet FROM semantic_note_concepts "
        "WHERE path = ? AND rule != 'broader_closure'", (path,)).fetchall()
        if r["facet"] in CONCEPT_ASSOC_FACETS})
    if not own:
        return {"concepts": [], "associations": [], "clusters": []}
    assoc: dict[tuple[str, str], dict] = {}
    clusters: dict[str, dict] = {}
    for r in conn.execute(
            "SELECT evidence, kind FROM semantic_note_derivations "
            "WHERE kind IN ('conceptual', 'concept_cluster')").fetchall():
        ev = r["evidence"] or ""
        if r["kind"] == "conceptual":
            mm = _CONCEPT_EVIDENCE_RE.match(ev)
            if not mm or mm.group("self") not in own or float(mm.group("lift")) < 1.0:
                continue
            key = tuple(sorted((mm.group("self"), mm.group("target"))))
            assoc.setdefault(key, {
                "self": mm.group("self"), "target": mm.group("target"),
                "n": int(mm.group("n")), "expected": float(mm.group("expected")),
                "lift": float(mm.group("lift")), "tier": mm.group("tier"),
                "notes": int(mm.group("notes"))})
        else:
            parts = dict(p.split("=", 1) for p in ev.split(";") if "=" in p)
            member = parts.get("member", "").removeprefix("concept:")
            if member in own:
                clusters.setdefault(parts["cluster"], {
                    "cluster": parts["cluster"], "size": int(parts["size"]),
                    "median_lift": float(parts["median_lift"]),
                    "provable": int(parts["provable"]), "plausible": int(parts["plausible"]),
                    "members": parts.get("members", ""), "via": []})["via"].append(member)
    ranked = sorted(assoc.values(), key=lambda a: (-a["lift"], -a["n"], a["self"], a["target"]))
    return {"concepts": own, "associations": ranked[:limit],
            "clusters": sorted(clusters.values(), key=lambda c: c["cluster"])}


_CHRONOLOGY_EVIDENCE_RE =re.compile(r"^concept=(?P<concept>.+);seq=(?P<seq>\d+);ts=(?P<ts>.*)$")


def concept_history(concept_id: str, limit: int | None = None,
                    db_path: str | None = None) -> dict:
    """'git blame'-style ordered history for a concept -- every note ever
    filed under it, in real timestamp order, each carrying its own
    sequence number and immediate predecessor (target). Read-only query
    over the SAME semantic_note_derivations table trace_causal_chain()
    walks, filtered to this concept's kind='chronological' rows; pair
    with trace_causal_chain() for "what actually caused what" on any
    note in this list that also has real ## Provenance evidence -- both
    now come from one graph, not two."""
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT path, target, evidence FROM semantic_note_derivations "
            "WHERE relation='preceded_by' AND kind='chronological' "
            "AND evidence LIKE ?",
            (f"concept={concept_id};%",)
        ).fetchall()
        parsed = []
        for row in rows:
            path, predecessor, evidence = row["path"], row["target"], row["evidence"]
            m = _CHRONOLOGY_EVIDENCE_RE.match(evidence)
            if not m or m.group("concept") != concept_id:
                continue
            parsed.append({"path": path, "sequence": int(m.group("seq")),
                          "preceded_by": predecessor, "ts": m.group("ts")})
        parsed.sort(key=lambda h: h["sequence"])
        total = conn.execute(
            "SELECT COUNT(*) AS n FROM semantic_note_concepts WHERE concept_id = ?",
            (concept_id,)).fetchone()["n"]
        if limit:
            parsed = parsed[:limit]
        return {"concept_id": concept_id, "total_occurrences": total, "history": parsed}


_GEOMETRY_EVIDENCE_RE = re.compile(
    r"^self=(?P<self>[^;]+);target=(?P<target>[^;]+);"
    r"distance_km=(?P<distance_km>[^;]*);time_delta_min=(?P<time_delta_min>[^;]+);"
    r"method=haversine;matched=(?P<matched>.+)$"
)

# matched=both is a compound (space AND time) signal, strictly stronger than
# either dimension alone -- ranks first regardless of its own distance value,
# per design doc §3 decision #3 ("both together is the strongest signal").
_GEOMETRY_MATCH_RANK = {"both": 0, "space_only": 1, "time_only": 2}


def query_all_angles(entity: str, db_path: str | None = None) -> dict:
    """Geometric reasoning Phase 1 (docs/GEOMETRIC_REASONING_DESIGN_2026-09-17.md
    §5) -- composite, multi-angular retrieval: every relational `kind` for one
    vault note path, in ONE call, over the SAME semantic_note_derivations
    table trace_causal_chain()/concept_history() already read -- no second
    query surface, same 2026-08-24 "one graph" precedent as everything else
    in this module. This is the literal fix for the operator's stated goal
    (multi-angular, SIMULTANEOUS reasoning): today every reader here,
    including this module's own trace_causal_chain(), still only ever looks
    at one relation/kind slice at a time -- even though the graph has carried
    multiple relational axes (evidenced/chronological/geometric) since Phase
    0. Nothing before this function actually reasons across them together.

    entity -- a vault note path, same convention as trace_causal_chain()'s
    `start` param (not a bare flight/train identifier -- those live INSIDE
    a geometric edge's `evidence` string, keyed to whichever note mentioned
    them; see assign_geometry()'s docstring). Read-only, writes nothing.

    Returns {"entity", "computed_at", "derivation": [...], "chronological":
    [...], "geometric": {"threshold_km", "threshold_min",
    "candidates_evaluated", "matches": [...]}, "causal": [...], "cluster":
    [...]}. `causal` (kind='causal', relation='statistically_associated') and
    `cluster` (kind='cluster', relation='member_of_cluster') are populated by
    Phase 2 assign_causal_associations() and Phase 3 assign_clusters(), both
    live since the 2026-09-22 geometric Phase 2+3 build. This function returns
    their edges from Postgres for the entity (verified 2026-09-27: 1,380 causal
    + 56 cluster edges graph-wide). It returns whatever kind='causal'/'cluster'
    rows exist for the entity, which may legitimately be [] for one with none.
    `derivation` covers kind='evidenced' (a real authored ## Provenance
    line) -- named to match this table's OWN relation-family term, not
    assign_derivations()'s function name, since 'derivation' the noun is
    what a caller actually wants back, not which function wrote it.

    Each geometric match is parsed from its evidence string (self=/target=/
    distance_km=/time_delta_min=/matched=) into real fields rather than
    handing a caller a raw evidence blob to re-parse -- one parse site, not
    one per consumer. `candidates_evaluated` is the real count of every
    OTHER instance-ref assign_geometry() actually pairwise-tested this
    entity's own instance-refs against (semantic_note_instance_refs rows
    excluding this path's own) -- not a placeholder: assign_geometry()'s
    O(n^2) pass really does test every pair, so this is the true candidate
    pool size, most of which fail both dimensions and never become a
    written edge. Distinguishing "evaluated" from "matched" (design doc §6's
    "3 candidates evaluated; 1 within threshold") requires this -- the
    matches list alone can't recover how many were checked and rejected.
    """
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT relation, target, evidence, kind FROM semantic_note_derivations "
            "WHERE path = ? ORDER BY kind, relation, target", (entity,)
        ).fetchall()

        derivation: list[dict] = []
        chronological: list[dict] = []
        causal: list[dict] = []
        cluster: list[dict] = []
        geometric_raw: list[str] = []
        for r in rows:
            relation, target, evidence, kind = r["relation"], r["target"], r["evidence"], r["kind"]
            if kind == "evidenced":
                derivation.append({"relation": relation, "target": target, "evidence": evidence})
            elif kind == "chronological":
                chronological.append({"relation": relation, "target": target, "evidence": evidence})
            elif kind == "geometric":
                geometric_raw.append(evidence)
            elif kind == "causal":
                causal.append({"relation": relation, "target": target, "evidence": evidence})
            elif kind == "cluster":
                cluster.append({"relation": relation, "target": target, "evidence": evidence})

        geo_matches: list[dict] = []
        places: list[dict] = []
        for ev in geometric_raw:
            pm = _PLACE_EVIDENCE_RE.match(ev)
            if pm:
                # 2026-12-17: a place link, not a pair; how many OTHER notes link to the same place is one count.
                d = pm.groupdict()
                others = conn.execute(
                    "SELECT COUNT(DISTINCT path) AS n FROM semantic_note_derivations "
                    "WHERE kind = 'geometric' AND target = ? AND path != ?",
                    (PLACE_PREFIX + d["place"], entity)).fetchone()["n"]
                places.append({"self": d["self"], "place": d["place"],
                               "distance_km": float(d["distance_km"]) if d["distance_km"] else None,
                               "other_notes": int(others)})
                continue
            m = _GEOMETRY_EVIDENCE_RE.match(ev)
            if not m:
                continue  # defensive only -- assign_geometry() always writes this exact shape
            d = m.groupdict()
            geo_matches.append({
                "self": d["self"],
                "target": d["target"],
                "distance_km": float(d["distance_km"]) if d["distance_km"] else None,
                "time_delta_min": float(d["time_delta_min"]),
                "matched": d["matched"],
            })
        # Sort by strength, never narrative importance (design doc §6):
        # both-dimension matches first, then real distance ascending
        # (closer = stronger), time_delta as the final tiebreak.
        geo_matches.sort(key=lambda g: (
            _GEOMETRY_MATCH_RANK.get(g["matched"], 3),
            g["distance_km"] if g["distance_km"] is not None else float("inf"),
            g["time_delta_min"],
        ))

        # ?-placeholder + this table's real name, same as every other query
        # in this module -- _connect()'s Postgres path already runs every
        # statement through db_backend's translate_sql() (?  -> %s, plus
        # SQLite-only syntax elsewhere in this file), so this one query
        # string works unmodified against both backends, exactly like
        # concept_history()'s COUNT(*) query just above.
        #
        # candidates_evaluated = (this entity's own instance-ref count) x
        # (every other note's instance-ref count) -- assign_geometry()'s
        # O(n^2) pass tests EVERY one of this note's own extracted
        # flight/train references against every other note's, not the note
        # as a single unit. A note with only 1 own reference has
        # own_count=own*other==other, same as the naive "just count other
        # rows" version; a digest note with many own references (own_count
        # >1) pairwise-tests each of them, so the real total is strictly
        # larger -- caught live: an early version of this query used
        # other-count alone and produced candidates_evaluated < matches
        # (3,017 candidates vs 21,912 matches) for a busy transport-patterns
        # digest note, which is impossible (matches can't exceed the pool
        # they were drawn from). own_count*other_count is the real product
        # assign_geometry()'s nested loop actually computes for this path.
        own_count = conn.execute(
            "SELECT COUNT(*) AS n FROM semantic_note_instance_refs WHERE path = ?",
            (entity,)
        ).fetchone()["n"]
        other_count = conn.execute(
            "SELECT COUNT(*) AS n FROM semantic_note_instance_refs WHERE path != ?",
            (entity,)
        ).fetchone()["n"]
        candidates_evaluated = own_count * other_count
        conceptual = concept_angles(conn, entity)

        return {
            "entity": entity,
            "computed_at": datetime.now(timezone.utc).isoformat(),
            "derivation": derivation,
            "chronological": chronological,
            "geometric": {
                "threshold_km": _geo_proximity_radius_km(),
                "threshold_min": GEO_TIME_WINDOW_MIN,
                "candidates_evaluated": candidates_evaluated,
                "matches": geo_matches,
                "places": sorted(places, key=lambda x: (x["distance_km"] or 0.0, x["place"], x["self"])),
            },
            "causal": causal,
            "cluster": cluster,
            "conceptual": conceptual,
        }


def format_all_angles_block(result: dict) -> str:
    """Renders query_all_angles()'s geometric-tier output into the ONE
    canonical text block design doc §6 specifies -- byte-identical no
    matter which persona/consumer calls this, computed once here rather
    than re-derived/re-worded per caller. Framing rules applied exactly as
    written there:
      - explicit coverage ("N candidates evaluated, M within threshold")
        even when M=0 -- silence must never be ambiguous between "nothing
        checked" and "checked, found nothing" (this IS an active,
        already-live Phase 0 computation, so a real zero gets stated, not
        omitted)
      - computed-at timestamp, explicit snapshot framing
      - sorted by strength (already done by query_all_angles()), never
        re-sorted here by narrative importance
      - raw identifiers only (self=/target= as extracted, e.g.
        "flight:AAL1284"), no causal-implying adjectives
      - plausible-tier (geometric) disclaimer on every render: co-occurrence
        only, no causal relation computed

    Sections, in this order so a tail trim (ops-brief caps the block) sheds
    the longitudinal sections before the live one:
      GEOMETRY            transit, single-instance, plausible tier
      HISTORICAL PATTERN  transit statistically_associated edges anchored on
                          this note: N, baseline (expected), lift, direction
      CLUSTERS            transit member_of_cluster rows for this note
      CONCEPTS            the note's domain/entity concepts, their strongest
                          above-chance concept associations (N, baseline,
                          lift) and the concept clusters they sit in
    Each longitudinal section states its own coverage, so "none" is never
    ambiguous with "not computed" (completed 2026-10-22; until then this
    rendered GEOMETRY only, which the design's §6 example never intended).
    derivation/chronological stay out: note provenance, reachable via
    trace_causal_chain()/--trace.
    """
    geo = result["geometric"]
    ts_utc = result["computed_at"]
    lines = [
        f"GEOMETRY (computed {ts_utc}, snapshot; "
        f"threshold {geo['threshold_km']:g}km/{geo['threshold_min']:g}min)"
    ]
    matches = geo["matches"]
    for i, g in enumerate(matches, start=1):
        if g["distance_km"] is not None:
            sep = f"separation {g['distance_km']:.1f}km"
        else:
            sep = "separation unresolved (no position on one or both sides)"
        lines.append(
            f"Pair {i} — {g['self']} ↔ {g['target']}: {sep}; "
            f"time-window overlap {g['time_delta_min']:.0f}min."
        )
    for i, pl in enumerate(geo.get("places", []), start=1):
        at = "at" if not pl["distance_km"] else f"{pl['distance_km']:.1f}km from"
        lines.append(f"Place {i} — {pl['self']} {at} {pl['place']}: "
                     f"{pl['other_notes']} other notes reference this place.")
    lines.append(
        f"{geo['candidates_evaluated']} candidates evaluated; {len(matches)} within threshold. "
        "Co-occurrence only, no causal relation computed."
    )

    causal = []
    for c in result.get("causal", []):
        mm = _CAUSAL_EVIDENCE_RE.match(c.get("evidence") or "")
        if mm:
            causal.append(mm.groupdict())
    causal.sort(key=lambda d: (-float(d["lift"]), -int(d["n"]), d["self"], d["target"]))
    lines.append(f"HISTORICAL PATTERN (transit, {CAUSAL_WINDOW_DAYS}-day window, "
                 f"min N={CAUSAL_MIN_SAMPLES})")
    for i, d in enumerate(causal, start=1):
        lag = (f"; {d['direction']} by {d['lead_lag_min']}min"
               if d["direction"] not in ("ambiguous", "") and d["lead_lag_min"] else "")
        lines.append(f"Assoc {i} — {d['self']} ↔ {d['target']}: N={d['n']}, "
                     f"baseline {d['expected']}, lift {d['lift']}{lag}.")
    lines.append(f"{len(causal)} associations anchored on this note. "
                 "Statistical association, not a confirmed causal mechanism.")

    clusters = []
    for c in result.get("cluster", []):
        parts = dict(p.split("=", 1) for p in (c.get("evidence") or "").split(";") if "=" in p)
        if parts.get("cluster"):
            clusters.append(parts)
    lines.append(f"CLUSTERS (transit): {len(clusters)} memberships on this note.")
    for d in clusters:
        lines.append(f"{d['member']} in {d['cluster']}: size {d['size']}, "
                     f"{d['provable']} provable / {d['plausible']} plausible, "
                     f"median lift {d['median_lift']}.")

    con = result.get("conceptual") or {"concepts": [], "associations": [], "clusters": []}
    lines.append(f"CONCEPTS ({len(con['concepts'])} filed: "
                 f"{', '.join(con['concepts']) or 'none'})")
    for i, a in enumerate(con["associations"], start=1):
        lines.append(f"Concept assoc {i} — {a['self']} ↔ {a['target']}: N={a['n']} of "
                     f"{a['notes']} notes, baseline {a['expected']:.2f}, lift {a['lift']:.2f} "
                     f"({a['tier']}).")
    for c in con["clusters"]:
        lines.append(f"{', '.join(sorted(c['via']))} in {c['cluster']}: size {c['size']}, "
                     f"median lift {c['median_lift']:.2f}.")
    lines.append(f"{len(con['associations'])} concept associations at or above chance shown; "
                 f"{len(con['clusters'])} concept clusters. Co-occurrence in notes, not causation.")
    return "\n".join(lines)


def all_angles_section() -> str:
    """One call for a consumer: the canonical block for
    most_recent_geometry_entity(), or "" when there is no such note or the
    semantic layer fails. Informational only, so it never raises into the
    caller (same posture as ops_brief._geometry_section())."""
    try:
        entity = most_recent_geometry_entity()
        return format_all_angles_block(query_all_angles(entity)) if entity else ""
    except Exception as e:
        _log.warning("all-angles section unavailable: %s", type(e).__name__)
        return ""


def most_recent_geometry_entity(db_path: str | None = None) -> str | None:
    """Picks a real, current entity for a persona's data-builder to pass into
    query_all_angles() -- ops-brief (Phase 1's one wired persona) is a daily
    conditions briefing with no single pre-existing "entity of interest" the
    way a per-flight tracking skill has, so this exists to make a defensible,
    real choice rather than the caller hardcoding one: the most recently
    (real-timestamp) touched note that has at least one kind='geometric' edge.

    Real-timestamp, not vault_documents.mtime as a raw string sort --
    mtime is an RFC 2822 string ("Tue, 11 Aug 2026 22:41:59 GMT") that
    cannot sort correctly as text (the day-of-week/month-name prefix breaks
    lexicographic date order), same trap _resolve_note_ts() already exists
    to avoid for assign_chronology() -- reused here rather than
    re-introducing that exact bug in a second location.
    """
    with _connect(db_path) as conn:
        paths = conn.execute(
            "SELECT DISTINCT path FROM semantic_note_derivations WHERE kind='geometric'"
        ).fetchall()
        if not paths:
            return None
        placeholders = ",".join("?" for _ in paths)
        rows = conn.execute(
            f"SELECT path, mtime, indexed_at FROM vault_documents "
            f"WHERE path IN ({placeholders})",
            tuple(r["path"] for r in paths),
        ).fetchall()
        if not rows:
            return None
        best_path, best_dt = None, None
        orig = _original_mtimes(conn)
        for r in rows:
            dt, _ts_str = _resolve_note_ts(r["mtime"], r["indexed_at"], orig.get(r["path"]))
            if best_dt is None or dt > best_dt:
                best_path, best_dt = r["path"], dt
        return best_path


# ── Compile run ledger + `semantic-compiled` sentinel (2026-10-18, relay L1) ──
#
# The compile failed ~17% of runs (lock / statement timeouts) while its unit
# reported success, and nothing said which compiles completed. Contract
# (docs/SECOND_BRAIN_STATUS.md "Compile run ledger and sentinel"):
#   - every run writes one semantic_compile_runs row (pg_schema/0077);
#   - an ok row is written inside the compile's own transaction and takes
#     compile_seq = previous max + 1, so the counter moves only when the whole
#     layer committed;
#   - a failed run gets an ok=false row from a separate connection after the
#     rollback (best effort: if the database itself is the failure, the row
#     may be missing, the exception still propagates);
#   - after the commit only, the sentinel file `semantic-compiled` is replaced
#     (write + rename) under the shared trigger dir, holding compile_seq, the
#     run's seq and the UTC time. Nothing watches it yet (the pamphlet
#     generator and the baseline layer are later relays).
_log = logging.getLogger(__name__)
SECOND_BRAIN_TRIGGER_DIR = "/var/lib/corporatetraveldc/second-brain-triggers"
COMPILED_SENTINEL_NAME = "semantic-compiled"

_SQLITE_RUNS_DDL = """
    CREATE TABLE IF NOT EXISTS semantic_compile_runs (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at TEXT NOT NULL, finished_at TEXT NOT NULL,
        ok INTEGER NOT NULL, error TEXT, derivations INTEGER, concepts INTEGER,
        duration_s REAL, compile_seq INTEGER UNIQUE
    )
"""

_RUNS_INSERT = (
    "INSERT INTO semantic_compile_runs(started_at, finished_at, ok, error, "
    "derivations, concepts, duration_s, compile_seq) VALUES (?,?,?,?,?,?,?,?) "
    "RETURNING seq"
)


def _row_value(row, key: str, idx: int = 0):
    """dict_row (Postgres) or sqlite3.Row/tuple (test double)."""
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return row[idx]


def _record_ok_run(conn, started_at: datetime, finished_at: datetime,
                   duration_s: float, derivations, concepts) -> tuple[int, int]:
    """Inside the compile's transaction. Returns (seq, compile_seq)."""
    if not isinstance(conn, sqlite3.Connection):
        # Serialises two compiles racing for the same next number (the unit
        # is a oneshot, so this only matters for a hand run during a timer run).
        conn.execute("LOCK TABLE semantic_compile_runs IN SHARE ROW EXCLUSIVE MODE")
    row = conn.execute(
        "SELECT COALESCE(MAX(compile_seq), 0) AS n FROM semantic_compile_runs").fetchone()
    compile_seq = int(_row_value(row, "n")) + 1
    row = conn.execute(_RUNS_INSERT, (
        _ts(started_at, conn), _ts(finished_at, conn), True, None,
        _int_or_none(derivations), _int_or_none(concepts), round(duration_s, 3), compile_seq,
    )).fetchone()
    return int(_row_value(row, "seq")), compile_seq


def _record_failed_run(db_path: str | None, started_at: datetime, error: BaseException) -> int | None:
    """After the rollback, on a fresh connection. Best effort; returns seq or None."""
    finished = datetime.now(timezone.utc)
    msg = f"{type(error).__name__}: {error}"[:2000]
    try:
        with _connect(db_path) as conn:
            if isinstance(conn, sqlite3.Connection):
                conn.execute(_SQLITE_RUNS_DDL)
            row = conn.execute(_RUNS_INSERT, (
                _ts(started_at, conn), _ts(finished, conn), False, msg, None, None,
                round((finished - started_at).total_seconds(), 3), None,
            )).fetchone()
            conn.commit()
            return int(_row_value(row, "seq"))
    except Exception as e:  # never mask the compile's own failure
        _log.error(
            "semantic compile: could not record the failed run: %s", type(e).__name__)
        return None


def _ts(dt: datetime, conn):
    return dt.isoformat() if isinstance(conn, sqlite3.Connection) else dt


def _int_or_none(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _write_compiled_sentinel(sentinel_dir: str, payload: dict) -> str:
    os.makedirs(sentinel_dir, exist_ok=True)
    final = os.path.join(sentinel_dir, COMPILED_SENTINEL_NAME)
    tmp = final + ".tmp"
    with open(tmp, "w") as f:
        f.write(json.dumps(payload, sort_keys=True) + "\n")
    os.replace(tmp, final)
    return final


def compile_layer(db_path: str | None = None,
                  ontology_path: str | None = None,
                  sentinel_dir: str | None = None) -> dict:
    """Full recompile. sentinel_dir: where `semantic-compiled` goes after a
    successful commit; default SECOND_BRAIN_TRIGGER_DIR on the production path
    (db_path None), and no sentinel on a test db_path unless one is given."""
    started = datetime.now(timezone.utc)
    t0 = time.monotonic()
    m = load(ontology_path)
    # 2026-12-13: a statement timeout (12-12 00:05Z, 12-13 17:43Z) named no phase -- the phase=... lines are INFO and
    # the unit logs WARNING and up. The failure line now names the phase it died in and how long it had run.
    phase = "connect"
    # 2026-12-14: per-phase durations go to stderr (the unit's journal keeps it; INFO is filtered out), so the next
    # slow or killed run shows where its time went, not only the phase it died in.
    marks = {"t": t0}

    def step(name: str) -> str:
        now_m = time.monotonic()
        print(f"semantic compile: phase={phase} took {now_m - marks['t']:.0f}s; phase={name} started "
              f"at +{now_m - t0:.0f}s", file=sys.stderr, flush=True)
        marks["t"] = now_m
        return name

    try:
        with _connect(db_path) as conn:
            # 2026-09-19: the pre-write cache-warming reads that used to live
            # here (SELECT COUNT(*) FROM vault_notes_fts/vault_documents) were
            # a lock-avoidance mitigation for SQLite's exclusive-lock mode --
            # see _connect()'s HISTORICAL comment above. Postgres's MVCC has
            # no such lock to avoid, so they were removed rather than kept as
            # meaningless overhead.
            phase = step("schema")
            _apply_batch_timeouts(conn)   # D6: before the TRUNCATE takes its locks
            _create_schema(conn)
            _write_model(conn, m)
            phase = step("assign")
            result = assign(conn, m)
            _log.info("semantic compile: phase=derivations started")
            phase = step("derivations")
            result["derivations"] = assign_derivations(conn)
            phase = step("chronology")
            result["chronology_edges"] = assign_chronology(conn)
            _log.info("semantic compile: phase=geometry started")
            phase = step("geometry")
            last_geometry_report.clear()
            result["geometry_edges"] = assign_geometry(conn)
            if last_geometry_report.get("skipped"):
                # 2026-12-27: recorded in semantic_meta beside the counts, so a reader of the layer sees the gap.
                result["geometry_skipped"] = last_geometry_report["reason"]
            # Phase 2 runs AFTER assign_geometry in the same pass, by necessity:
            # it aggregates the proximate_to edges that call just wrote. Running it
            # against a stale graph would measure the previous compile's geometry.
            _log.info("semantic compile: phase=causal started; geometry_edges=%d",
                      result["geometry_edges"])
            phase = step("causal")
            result["causal_edges"] = assign_causal_associations(conn)
            # Phase 3 consumes Phase 2's output, so it runs last in the chain.
            _log.info("semantic compile: phase=clusters started; causal_edges=%d",
                      result["causal_edges"])
            phase = step("clusters")
            result["cluster_edges"] = assign_clusters(conn)
            # Concept level: reads the semantic_note_concepts assign() wrote
            # above; independent of the transit chain.
            phase = step("concept_associations")
            result["concept_association_edges"] = assign_concept_associations(conn, m)
            phase = step("concept_clusters")
            result["concept_cluster_edges"] = assign_concept_clusters(conn)
            phase = step("commit")

            finished = datetime.now(timezone.utc)
            now = finished.isoformat()
            seq, compile_seq = _record_ok_run(
                conn, started, finished, time.monotonic() - t0,
                result.get("derivations"), result.get("assignments"))
            meta = {
                "semantic_layer_version": m.version,
                "compiled_at": now,
                "namespace": m.namespace,
                **{k: str(v) for k, v in m.stats().items()},
                **{k: str(v) for k, v in result.items()},
                "compile_seq": str(compile_seq),
            }
            conn.executemany("INSERT OR REPLACE INTO semantic_meta(key, value) VALUES (?,?)",
                             sorted(meta.items()))
            conn.commit()
    except Exception as e:
        _log.error("semantic compile: failed in phase=%s after %.0fs (%s)",
                   phase, time.monotonic() - t0, type(e).__name__)
        _record_failed_run(db_path, started, e)
        raise
    result["compiled_at"] = now
    result["version"] = m.version
    result["run_seq"] = seq
    result["compile_seq"] = compile_seq
    if sentinel_dir is None and db_path is None:
        sentinel_dir = SECOND_BRAIN_TRIGGER_DIR
    if sentinel_dir:
        # After the commit only. Best effort: the layer is already committed,
        # a sentinel write failure must not turn a good compile into a failure.
        try:
            _write_compiled_sentinel(sentinel_dir, {
                "compile_seq": compile_seq, "seq": seq, "compiled_at": now,
                "geometry_edges": result.get("geometry_edges"),
                "causal_edges": result.get("causal_edges"),
                "cluster_edges": result.get("cluster_edges"),
                "concept_association_edges": result.get("concept_association_edges"),
                "concept_cluster_edges": result.get("concept_cluster_edges"),
            })
        except OSError as e:
            _log.warning(
                "semantic compile: sentinel not written: %s", type(e).__name__)
    return result


def evaluate_metrics(db_path: str | None = None,
                     ontology_path: str | None = None) -> list[dict]:
    """Run every governed metric against the live index.

    A metric that fails is reported with its error rather than crashing the
    run: a broken metric definition is a governance finding, not a reason the
    other nine become unavailable.
    """
    m = load(ontology_path)
    out: list[dict] = []
    with _connect(db_path) as conn:
        for metric in m.metrics():
            entry = {"id": metric.id, "label": metric.pref_label,
                     "unit": metric.unit, "grain": metric.grain}
            try:
                rowsx = conn.execute(metric.sql).fetchall()
                # 2026-09-19: dict_row rows -- list(r) on a dict gives its
                # KEYS, not its values; .values() is the fix. Same for the
                # single-value case below (column name is whatever the
                # metric's own SQL happened to alias it, so take the first
                # value positionally via .values(), not by name).
                if metric.grain == "concept":
                    entry["value"] = [list(r.values()) for r in rowsx]
                else:
                    entry["value"] = next(iter(rowsx[0].values())) if rowsx and rowsx[0] else None
            except (psycopg.Error, sqlite3.Error) as e:
                entry["error"] = str(e)
                # A failed statement aborts the connection's current
                # transaction (autocommit=False, see db_backend.py's pool
                # config) -- without this rollback, every metric AFTER
                # the first broken one would also fail (with
                # InFailedSqlTransaction, not its own real error),
                # defeating this loop's whole "one broken metric doesn't
                # take down the other nine" purpose. Same class of bug as
                # the KeyError cascade found live earlier in this
                # migration -- see db_backend.py's module docstring.
                conn.rollback()
            out.append(entry)
    return out


def semantic_search(query: str, limit: int = 10,
                    db_path: str | None = None,
                    ontology_path: str | None = None,
                    curated_only: bool = True) -> dict:
    """Concept-expanded full-text search over the vault.

    The comparison that justifies the whole layer: run the user's literal term
    through FTS5, then run every surface form of the concept it names, and
    report both counts. `naive_hits` is what the vault could find before;
    `hits` is what it can find now.
    """
    m = load(ontology_path)
    concept = m.resolve(query)
    # Counted in SQL rather than by measuring a fetched page: an earlier
    # revision fetched up to 400 rows and reported len(), which silently
    # capped both figures and understated the very gain this function exists
    # to demonstrate.
    where_curated = ("AND path NOT LIKE '%" + RSS_PREFIX_FRAGMENT + "%'"
                     if curated_only else "")
    with _connect(db_path) as conn:
        # 2026-09-19: FTS5 MATCH -> tsvector/plainto_tsquery. Rather than
        # reusing model.SemanticModel.fts_query() (which formats an FTS5-
        # dialect boolean expression -- quoted phrases joined by " OR ",
        # meaningless to Postgres), this builds the OR-of-forms directly
        # from the same underlying data (model.expand(..., for_search=True))
        # via Postgres's own tsquery OR operator (`||` between two tsquery
        # VALUES, not `|` between lexemes inside one to_tsquery() string --
        # `||` is what correctly ORs several possibly-multi-word phrases,
        # each handled by its own plainto_tsquery() call).
        def _tsquery_expr(forms: list[str]) -> tuple[str, tuple]:
            if not forms:
                return "", ()
            parts = ["plainto_tsquery('english', ?)"] * len(forms)
            return " || ".join(parts), tuple(forms)

        def _count(forms: list[str]) -> int:
            expr, params = _tsquery_expr(forms)
            if not expr:
                return 0
            try:
                return conn.execute(
                    "SELECT COUNT(*) AS n FROM vault_notes_fulltext "
                    f"WHERE search_vector @@ ({expr}) {where_curated}",
                    params).fetchone()["n"]
            except (psycopg.Error, sqlite3.Error):
                # Malformed query text -- report zero rather than crashing
                # the comparison this function exists to make (same
                # defensive intent as the original FTS5-error handling).
                conn.rollback()
                return 0

        forms_expanded = m.expand(query, for_search=True) if concept else [query]
        naive_n = _count([query])
        exp_n = _count(forms_expanded)

        rows: list = []
        expr, params = _tsquery_expr(forms_expanded)
        if expr:
            try:
                rows = conn.execute(
                    "SELECT path, title, "
                    f"ts_headline('english', content, ({expr}), "
                    "'StartSel=**, StopSel=**, MaxFragments=1, MaxWords=18, MinWords=5') AS snippet "
                    "FROM vault_notes_fulltext "
                    f"WHERE search_vector @@ ({expr}) {where_curated} "
                    "ORDER BY ts_rank(search_vector, (" + expr + ")) DESC LIMIT ?",
                    params + params + params + (limit,)).fetchall()
            except (psycopg.Error, sqlite3.Error):
                conn.rollback()
                rows = []

        return {
            "query": query,
            "concept": concept.id if concept else None,
            "concept_label": concept.pref_label if concept else None,
            "facet": concept.facet if concept else None,
            "surface_forms": m.expand(query, for_search=True) if concept else [],
            "naive_hits": naive_n,
            "hits": exp_n,
            "curated_only": curated_only,
            "results": [{"path": r["path"], "title": r["title"], "snippet": r["snippet"]}
                        for r in rows],
        }


def drift_report(db_path: str | None = None,
                 ontology_path: str | None = None) -> dict:
    """Governance check: is the declared vocabulary still true of the live system?

    Three questions, all of which have silently gone wrong here before:
      1. Does the layer still cover everything shared/rss_catalog.py's alias
         clusters cover? It is required to be a strict superset; rss_catalog
         stays the live PWA authority and is never edited from here, so any
         divergence must be reported, not patched.
      2. Which live tags does no concept claim? Each is either a missing
         concept or a writer emitting a typo.
      3. Which curated lexicon entities have no domain?
    """
    m = load(ontology_path)
    report: dict = {"version": m.version, "rss_catalog": {}, "unmapped_tags": [],
                    "entities_without_domain": m.unmapped_entities,
                    "stale_entity_domain_keys": m.stale_entity_domain_keys}

    try:
        from shared.rss_catalog import _CONCEPT_ALIASES, _RSS_CATALOG
    except Exception as e:
        report["rss_catalog"]["error"] = f"could not import shared.rss_catalog: {e}"
        _CONCEPT_ALIASES, _RSS_CATALOG = {}, {}

    missing_categories, missing_aliases = [], []
    for key in _RSS_CATALOG:
        c = m.resolve(key)
        if not c or c.facet != "domain":
            missing_categories.append(key)
    for canonical, aliases in _CONCEPT_ALIASES.items():
        target = m.resolve(canonical)
        for a in sorted(aliases):
            got = m.resolve(a)
            if not got or (target and got.id != target.id
                           and target.id not in m.closure(got.id)):
                missing_aliases.append(
                    {"alias": a, "rss_canonical": canonical,
                     "resolved_to": got.id if got else None})
    report["rss_catalog"] = {
        "categories": len(_RSS_CATALOG),
        "categories_not_covered": missing_categories,
        "aliases_not_covered": missing_aliases,
        "is_superset": not missing_categories and not missing_aliases,
    }

    # Aliases this layer has that rss_catalog does not -- the reverse direction,
    # i.e. improvements this layer makes that rss_catalog would still miss.
    try:
        from shared.rss_catalog import canonical_concept
        gained = []
        for c in m.concepts(facet="domain"):
            for form in c.surface_forms():
                if canonical_concept(form) is None:
                    gained.append(form)
        report["rss_catalog"]["forms_this_layer_adds"] = len(set(gained))
    except Exception:
        pass

    try:
        with _connect(db_path) as conn:
            rowsx = conn.execute(
                "SELECT tag, occurrences FROM semantic_unmapped_tags "
                "ORDER BY occurrences DESC").fetchall()
            report["unmapped_tags"] = [
                {"tag": r["tag"], "occurrences": r["occurrences"]} for r in rowsx
            ]
    except (psycopg.Error, sqlite3.Error):
        report["unmapped_tags"] = [{"error": "not compiled yet -- run --compile"}]
    return report


if __name__ == "__main__":  # pragma: no cover - convenience only
    print(json.dumps(compile_layer(), indent=2))
