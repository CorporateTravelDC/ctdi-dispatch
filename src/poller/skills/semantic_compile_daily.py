"""
semantic_compile_daily -- daily re-run of second_brain.semantic.compile_layer()
so the second-brain semantic layer stays live instead of going stale.

Real gap this closes, found 2026-08-23: the semantic layer (src/second_brain/
semantic/) was compiled exactly once, by hand, the day it was built
(2026-08-18) and never again -- confirmed via semantic_meta.compiled_at and
the compiled artifacts' mtimes all frozen at 2026-08-18, and
semantic_note_concepts/semantic_note_derivations having zero coverage for
anything written since. Nothing called compile_layer() automatically; it was
a standalone CLI step (`python3 -m second_brain.semantic --compile`) that
only ever ran the one time. This skill is that missing schedule -- same
"a mechanism existed but nothing scheduled it" shape as
entity_tracking_digest's founding gap, different subsystem.

Deliberately NOT an Ollama call, same reasoning as entity_tracking_digest:
compile_layer() is a deterministic, rule-based recomputation over the vault
index (no LLM, no embeddings -- see compile.py's own module docstring), and
every existing digest already competes for the single Ollama slot.
compile_layer() itself documents running "well under a second on the real
5,700-document index".

Also runs assign_derivations() (added 2026-08-23 alongside the `derivation`
ontology facet) as part of the same compile -- see ontology.json's changelog
and CLAUDE.md's second-brain section for what that captures (note-to-note
leans_on/derives_from/reutilizes edges, parsed from a note's own
`## Provenance` section) and why it's a separate table from
semantic_note_concepts.

Schedule: daily (corporatetraveldc-semantic-compile-daily.timer), fixed
calendar grid at 03:47 ET -- off every other timer's :00/:10/:12/:15/:30/:45
marks, same OnCalendar-not-OnUnitActiveSec bunching lesson recorded on
trains-yachts-daily-watch.timer and entity_tracking_digest.timer.

No cursor, no "since last run" windowing -- compile_layer() is a pure
function of (ontology.json, lexicon.py, current index contents) and always
does a full DROP/CREATE of every semantic_* table (see compile.py's own
docstring for why that's deliberate, not a missed optimization). There is
nothing to skip; every run either succeeds or reports why it didn't.

2026-12-21 (one governed scheme, pipeline stages 2-6): after a good compile the
run also (1) writes the exports to the shared volume (second_brain.semantic.
export.write_all: the merged SKOS Turtle, the JSON, the context pack, core.ttl
and shapes.ttl -- the live copies had been frozen at v1.2.0 since 2026-10-22,
because nothing scheduled the export), and (2) runs the council pilot
(second_brain.semantic.pilot, read-only against the vault index). Each step has
its own flag and its own try: a failure is logged at ERROR with the exception
type and counted in the result, and it never turns a good compile into a
failed unit. Flags: SEMANTIC_EXPORT_DAILY (default 1), SEMANTIC_PILOT
(default 1), SEMANTIC_PILOT_COUNCILS (comma list of council ids; empty = every
council folder under Series/contributions/).

SR-1: log_usage() in a finally block, model="none" (no LLM call made).
SR-2: not applicable -- no content-bearing input to hash; behavior is
"recompute the whole layer from current state", same as entity_tracking_digest.
"""
import logging
import os

from common.sr1_log import log_usage

log = logging.getLogger(__name__)

SKILL_NAME = "semantic-compile-daily"


def run() -> dict:
    status = "ok"
    result: dict = {}
    try:
        from second_brain.semantic.compile import compile_layer

        result = compile_layer()
        result.update(after_compile())
        log.info(
            "semantic_compile_daily: v%s, %d concept assignments, "
            "%d derivation edges, %d unmapped tags",
            result.get("version"), result.get("assignments", 0),
            result.get("derivations", 0), result.get("unmapped_tags", 0),
        )
        return {"status": "ok", **result}
    except Exception as e:
        status = "error"
        log.error("semantic_compile_daily: failed: %s", e)
        return {"status": "error", "reason": str(e)}
    finally:
        log_usage(SKILL_NAME, "none", 0, 0, status=status, gate_result="new")


def _flag(name: str, default: str = "1") -> bool:
    return os.environ.get(name, default).strip().lower() not in ("0", "false", "no", "off", "")


def after_compile() -> dict:
    """The export and the council pilot, each behind its flag, each failure contained and counted."""
    out: dict = {"after_compile_errors": 0}
    if _flag("SEMANTIC_EXPORT_DAILY"):
        try:
            from second_brain.semantic import export as _export
            try:
                from second_brain.semantic.compile import evaluate_metrics
                facts = {m["id"]: m.get("value") for m in evaluate_metrics()}
            except Exception:  # noqa: BLE001 -- the pack renders without corpus facts
                facts = None
            paths = _export.write_all(corpus_facts=facts)
            out["export"] = {"scheme": paths.get("scheme_stats"), "context_pack_chars": paths.get("context_pack_chars")}
            log.info("semantic_compile_daily: export written (%s concepts)",
                     (paths.get("scheme_stats") or {}).get("concepts"))
        except Exception as e:  # noqa: BLE001
            out["after_compile_errors"] += 1
            out["export"] = {"error": type(e).__name__}
            log.error("semantic_compile_daily: export failed: %s", type(e).__name__)
    if _flag("SEMANTIC_PILOT"):
        try:
            from second_brain.semantic.pilot import run_pilot
            wanted = {c.strip() for c in os.environ.get("SEMANTIC_PILOT_COUNCILS", "").split(",") if c.strip()}
            summary = run_pilot(wanted or None)
            out["pilot"] = {k: summary.get(k) for k in ("contributions", "findings", "checks", "sources",
                                                        "derivations", "triples", "shape_violations", "read")}
            log.info("semantic_compile_daily: council pilot: %s", out["pilot"])
        except Exception as e:  # noqa: BLE001
            out["after_compile_errors"] += 1
            out["pilot"] = {"error": type(e).__name__}
            log.error("semantic_compile_daily: council pilot failed: %s", type(e).__name__)
    return out


def main() -> int:
    """2026-10-18 (relay L1, leanout F3/F5): exit non-zero on any compile
    error. run() used to be printed and the process exited 0 whatever it
    returned, so a lock/statement-timeout failure (~17% of runs since 10-04)
    left the unit at Result=success and OnFailure=/ops-health never saw it.
    The error dict is still printed to the journal; the exit code is now the
    unit's verdict. The run ledger row (semantic_compile_runs, ok=false) is
    written by compile_layer() itself."""
    import json as _json
    result = run()
    print(_json.dumps(result, indent=2, default=str))
    return 0 if result.get("status") == "ok" else 1


if __name__ == "__main__":
    import sys as _sys
    _sys.exit(main())
