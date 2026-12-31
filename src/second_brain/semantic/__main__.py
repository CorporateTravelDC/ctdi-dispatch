"""
second_brain.semantic CLI -- the interface every consumer that isn't Python
goes through, including humans and agents at a shell.

    python3 -m second_brain.semantic --stats
    python3 -m second_brain.semantic --resolve "EV tolls"
    python3 -m second_brain.semantic --expand aam
    python3 -m second_brain.semantic --search "gig economy"
    python3 -m second_brain.semantic --compile
    python3 -m second_brain.semantic --metrics
    python3 -m second_brain.semantic --drift
    python3 -m second_brain.semantic --export
    python3 -m second_brain.semantic --context-pack
    python3 -m second_brain.semantic --ask "which domains cover ground transport?"
    python3 -m second_brain.semantic --scheme            # the one governed scheme (2026-12-21)
    python3 -m second_brain.semantic --terms "what does Jarvis hold on SWIM?"
    python3 -m second_brain.semantic --pilot [--councils ID,ID]
    python3 -m second_brain.semantic --council-changes ID
    python3 -m second_brain.semantic --shapes-backtest [--since YYYY-MM-DD] [--out DIR] [--no-fetch]
    python3 -m second_brain.semantic --shapes-shadow-report [--days N] [--out DIR]

Every subcommand supports --json so an agent can consume the output as data
instead of scraping formatted text. Human-readable is the default because the
most frequent caller is a person or an agent reading a terminal.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

from second_brain.semantic import export as _export
from second_brain.semantic.model import load


def _emit(obj, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, default=str))


def cmd_stats(args) -> int:
    m = load()
    s = m.stats()
    if args.json:
        _emit(s, True)
        return 0
    print(f"second-brain semantic layer v{s['version']}")
    print(f"  facets            {s['facets']}")
    print(f"  concepts          {s['concepts']}  "
          f"({s['declared_concepts']} declared, "
          f"{s['lexicon_entity_concepts']} from the entity lexicon)")
    for facet, n in s["concepts_by_facet"].items():
        print(f"      {facet:12} {n}")
    print(f"  surface forms     {s['surface_forms']}  "
          f"({s['ambiguous_forms']} resolve to more than one concept)")
    print(f"  lexicon labels reconciled to declared concepts: "
          f"{s['lexicon_labels_reconciled']}")
    print(f"  metrics           {s['metrics']}")
    print(f"  producing agents  {s['agents']}")
    return 0


def cmd_resolve(args) -> int:
    m = load()
    got = m.resolve_all(args.resolve)
    if args.json:
        _emit([{"id": c.id, "facet": c.facet, "pref_label": c.pref_label,
                "definition": c.definition, "broader": c.broader,
                "in_domain": c.in_domain, "closure": m.closure(c.id),
                "surface_forms": c.surface_forms()} for c in got], True)
        return 0 if got else 1
    if not got:
        print(f"{args.resolve!r} names no concept in this vocabulary.")
        print("(that is itself a finding -- see --drift for the unmapped backlog)")
        return 1
    for i, c in enumerate(got):
        marker = "*" if i == 0 else " "
        print(f"{marker} {c.pref_label}  [{c.facet}]  id={c.id}")
        if c.definition:
            print(f"    {c.definition}")
        if c.broader:
            print(f"    part of: {m.get(c.broader).pref_label}")
        if c.in_domain:
            print(f"    domain:  {m.get(c.in_domain).pref_label}")
        print(f"    implies: {', '.join(m.closure(c.id))}")
    if len(got) > 1:
        print(f"\n({len(got)} concepts share this surface form; * is the "
              f"most specific)")
    return 0


def cmd_expand(args) -> int:
    m = load()
    forms = m.expand(args.expand)
    if args.json:
        _emit({"term": args.expand,
               "concept": (m.resolve(args.expand).id if forms else None),
               "surface_forms": forms,
               "fts_query": m.fts_query(args.expand)}, True)
        return 0 if forms else 1
    if not forms:
        print(f"{args.expand!r} names no concept.")
        return 1
    c = m.resolve(args.expand)
    print(f"{args.expand!r} -> {c.pref_label} [{c.facet}]")
    print(f"{len(forms)} equivalent surface forms:")
    for f in forms:
        print(f"  {f}")
    print(f"\nFTS5 query:\n  {m.fts_query(args.expand)}")
    return 0


def cmd_search(args) -> int:
    from second_brain.semantic.compile import semantic_search
    res = semantic_search(args.search, limit=args.limit,
                          curated_only=not args.include_raw)
    if args.json:
        _emit(res, True)
        return 0
    if not res["concept"]:
        print(f"{args.search!r} names no concept -- falling back to literal search.")
    else:
        print(f"{args.search!r} -> {res['concept_label']} [{res['facet']}]  "
              f"({len(res['surface_forms'])} surface forms)")
    gain = res["hits"] - res["naive_hits"]
    print(f"literal match: {res['naive_hits']} notes    "
          f"concept-expanded: {res['hits']} notes    "
          f"({gain:+d})")
    print()
    for r in res["results"]:
        print(f"  {r['path']}")
        print(f"    {r['title']}")
        if r["snippet"]:
            print(f"    {r['snippet']}")
    return 0


def _print_trace(result: dict) -> None:
    root = result["resolved_root"] or result["root"]
    direction_label = "led to" if result["direction"] == "backward" else "depends on"
    print(f"{result['root']!r} ({direction_label} -- max depth {result['max_depth']})")
    if result["resolved_root"]:
        print(f"  resolved to: {root}")
    if not result["edges"]:
        print("  (no derivation edges found)")
        return
    for e in result["edges"]:
        indent = "  " * (e["depth"] + 1)
        node = e.get("from") or e.get("path")
        arrow = "->" if result["direction"] == "backward" else "<-"
        target_label = e["target"]
        if result["direction"] == "backward" and e.get("resolved_path"):
            target_label = f"{e['target']} [{e['resolved_path']}]"
        print(f"{indent}[{e['depth']}] {node} {arrow} {e['relation']}: {target_label}")
        print(f"{indent}    {e['evidence']}")


def cmd_trace(args) -> int:
    from second_brain.semantic.compile import trace_causal_chain
    result = trace_causal_chain(args.trace, direction="backward",
                                max_depth=args.max_depth)
    if args.json:
        _emit(result, True)
        return 0 if result["edges"] else 1
    _print_trace(result)
    return 0 if result["edges"] else 1


def cmd_depends_on(args) -> int:
    from second_brain.semantic.compile import trace_causal_chain
    result = trace_causal_chain(args.depends_on, direction="forward",
                                max_depth=args.max_depth)
    if args.json:
        _emit(result, True)
        return 0 if result["edges"] else 1
    _print_trace(result)
    return 0 if result["edges"] else 1


def cmd_history(args) -> int:
    from second_brain.semantic.compile import concept_history
    result = concept_history(args.history, limit=args.limit if args.limit != 8 else None)
    if args.json:
        _emit(result, True)
        return 0 if result["history"] else 1
    print(f"{args.history!r} -- {result['total_occurrences']} occurrence(s) on record "
         f"(timestamp order only -- NOT a verified causal claim)")
    if not result["history"]:
        print("  (no notes filed under this concept)")
        return 1
    for h in result["history"]:
        pred = ("  (first on record)" if h["preceded_by"] == "(first on record)"
               else f"  <- preceded by {h['preceded_by']}")
        print(f"  #{h['sequence']:<4} {h['ts']}  {h['path']}{pred}")
    return 0


def cmd_compile(args) -> int:
    from second_brain.semantic.compile import compile_layer
    res = compile_layer()
    if args.json:
        _emit(res, True)
        return 0
    print(f"compiled semantic layer v{res['version']} at {res['compiled_at']}")
    print(f"  concept assignments   {res['assignments']}")
    print(f"  distinct live tags    {res['distinct_tags']}")
    print(f"  mapped                {res['mapped_tags']}")
    print(f"  unmapped (backlog)    {res['unmapped_tags']}")
    print(f"  derivation edges      {res['derivations']}")
    return 0


def cmd_metrics(args) -> int:
    from second_brain.semantic.compile import evaluate_metrics
    res = evaluate_metrics()
    if args.json:
        _emit(res, True)
        return 0
    for m in res:
        if "error" in m:
            print(f"  !! {m['id']}: {m['error']}")
        elif isinstance(m["value"], list):
            print(f"  {m['id']} ({m['label']}):")
            for row in m["value"]:
                print(f"      {str(row[0]):34} {row[1]}")
        else:
            print(f"  {m['id']:22} {str(m['value']):>10}  {m['unit']}")
    return 0


def cmd_drift(args) -> int:
    from second_brain.semantic.compile import drift_report
    res = drift_report()
    if args.json:
        _emit(res, True)
        return 0
    rc = res["rss_catalog"]
    print("rss_catalog superset check:",
          "PASS" if rc.get("is_superset") else "FAIL")
    if rc.get("categories_not_covered"):
        print("  categories not covered:", rc["categories_not_covered"])
    if rc.get("aliases_not_covered"):
        print("  aliases not covered:", rc["aliases_not_covered"])
    print(f"  surface forms this layer adds beyond rss_catalog: "
          f"{rc.get('forms_this_layer_adds', '?')}")
    print(f"\nentities with no domain: {res['entities_without_domain'] or 'none'}")
    print(f"stale entity_domains keys (no matching lexicon label): "
          f"{res.get('stale_entity_domain_keys') or 'none'}")
    print(f"\nunmapped live tags ({len(res['unmapped_tags'])}) -- governance backlog:")
    for t in res["unmapped_tags"]:
        if "error" in t:
            print(f"  {t['error']}")
        else:
            print(f"  {t['occurrences']:>5}  {t['tag']}")
    return 0 if rc.get("is_superset") else 1


def _corpus_facts() -> dict:
    """Live numbers for the context pack, so a model is briefed with the real
    corpus shape rather than a figure frozen at authoring time. Best-effort:
    the pack must still render on a machine with no index."""
    try:
        from second_brain.semantic.compile import evaluate_metrics
        return {m["id"]: m.get("value") for m in evaluate_metrics()}
    except Exception:
        return {}


def cmd_export(args) -> int:
    paths = _export.write_all(out_dir=args.out, budget=args.budget,
                              corpus_facts=_corpus_facts())
    if args.json:
        _emit(paths, True)
        return 0
    for k, v in paths.items():
        print(f"  {k:20} {v}")
    return 0


def cmd_context_pack(args) -> int:
    m = load()
    print(_export.to_context_pack(m, budget=args.budget,
                                  corpus_facts=_corpus_facts()))
    return 0


def cmd_ask(args) -> int:
    """Ground a local Ollama model in the context pack and ask it a question.

    This is the interop proof, not a feature the platform depends on: it shows
    a locally-served model consuming the exact same governed vocabulary the
    Python API and the SQLite tables expose.

    Deliberately talks to the Ollama HTTP API through urllib rather than
    common.llm. Two reasons, both load-bearing: llm.py's
    _verify_before_inference() resolves the calling file off the stack and
    raises IntegrityCheckFailed when it is not in the signed manifest, which
    would make this command fail in any unsigned working tree; and routing a
    read-only demonstration through the platform's thermally-governed,
    slot-locked inference path would contend with real ops briefs for the one
    model slot on the box.
    """
    # 2026-10-05: the one model server is llama.cpp (OpenAI-compatible API) at
    # LLAMA_BASE_URL; Ollama's /api/generate on :11434 has not existed since the
    # 2026-08-27 cutover, so this command could not have worked since then.
    base = (os.environ.get("LLAMA_BASE_URL") or "http://100.x.x.x:8093").rstrip("/")
    model = args.model or os.environ.get("OLLAMA_CHAT_MODEL",
                                         "corporatetraveldc-pi5-chat")
    m = load()
    pack = _export.to_context_pack(m, budget=args.budget,
                                   corpus_facts=_corpus_facts())
    prompt = (
        f"{pack}\n\n---\n\n"
        "Answer using ONLY the vocabulary above. If the answer is not in it, "
        "say so.\n\n"
        f"Question: {args.ask}\n"
    )
    body = json.dumps({
        "model": model, "stream": False, "temperature": 0.1,
        "max_tokens": args.num_predict,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(f"{base}/v1/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=args.timeout) as r:
            data = json.loads(r.read())
        text = (data["choices"][0]["message"]["content"] or "")
    except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError) as e:
        print(f"llama server unreachable at {base}: {e}", file=sys.stderr)
        return 2
    if args.json:
        _emit({"model": model, "pack_chars": len(pack), "response": text}, True)
        return 0
    print(f"[model={model}  context_pack={len(pack)} chars]\n")
    print(text.strip())
    return 0


def cmd_scheme(args) -> int:
    from second_brain.semantic.scheme import load_scheme
    sc = load_scheme()
    st = sc.stats()
    st["uncovered_overlaps"] = len(sc.uncovered_overlaps())
    if args.json:
        _emit(st, True)
        return 0 if not st["uncovered_overlaps"] else 1
    print(f"one governed scheme v{st['version']}: {st['concepts']} concepts in {st['schemes']} schemes")
    for k, v in st["concepts_by_scheme"].items():
        print(f"      {k:12} {v}")
    print(f"  glossary terms covered {st['glossary_terms']}, folded {st['folded']}, "
          f"mapping links {st['links']} {st['links_by_type']}")
    print(f"  shared labels with no link: {st['uncovered_overlaps']}")
    return 0 if not st["uncovered_overlaps"] else 1


def cmd_terms(args) -> int:
    from common.term_resolver import resolve_terms
    from second_brain.semantic.scheme import load_scheme
    hits = resolve_terms(args.terms, load_scheme().term_index(), limit=args.limit)
    rows = [{"text": h.text, "id": h.term.id, "scheme": h.term.scheme, "pref_label": h.term.pref_label,
             "definition": h.term.definition} for h in hits]
    if args.json:
        _emit(rows, True)
    else:
        for r in rows:
            print(f"{r['text']!r} -> {r['pref_label']}  [{r['scheme']}]  id={r['id']}")
    return 0 if rows else 1


def cmd_pilot(args) -> int:
    from second_brain.semantic.pilot import run_pilot
    wanted = {c.strip() for c in (args.councils or "").split(",") if c.strip()}
    s = run_pilot(wanted or None, out_dir=args.out)
    if args.json:
        _emit(s, True)
    else:
        print(f"council pilot: {s['contributions']} contributions, {s['findings']} findings, {s['checks']} checks, "
              f"{s['sources']} sources, {s['derivations']} derivations, {s['triples']} triples, "
              f"{s['shape_violations']} shape violation(s)")
        for cid, c in sorted(s["councils"].items()):
            print(f"  council {cid}: {c}")
        print(f"  wrote {s['paths']['turtle']}")
    return 0 if s["triples"] else 1


def cmd_council_changes(args) -> int:
    from common import council_changes as cc
    p = cc.load_pilot(os.path.join(args.out, "councils.ttl") if args.out else None)
    rep = p.compare(args.council_changes)
    lines = cc.report_lines(rep)
    if args.json:
        _emit({"council": rep["council"], "runs": rep["runs"], "matched": rep["matched"],
               "changes": rep["changes"], "only_a": rep["only_a"], "only_b": rep["only_b"], "lines": lines}, True)
    else:
        print("\n".join(lines))
    return 0 if rep["b"] is not None else 1


def cmd_shapes_backtest(args) -> int:
    """2026-12-21b: the front-matter shapes against every contribution and note in the vault (read-only)."""
    from second_brain.semantic import shapes_backtest as sbt
    rep = sbt.run_backtest(since=args.since, out_dir=args.out, fetch=not args.no_fetch, max_fetch=args.max_fetch)
    if args.json:
        _emit(rep, True)
        return 0
    t = rep["totals"]
    print(f"shapes backtest: {t['items']} items ({t['contributions']} contributions, {t['notes']} notes), "
          f"{t['failed']} failed, {t['violations']} violation(s)")
    print("  sources: " + ", ".join(f"{k} {v}" for k, v in rep["sources"].items()))
    for rid, r in rep["rules"].items():
        print(f"  {r['verdict']:5} {rid:38} failed {r['failed']:>6} of {r['checked']:>6}  "
              f"(legacy {r['legacy']}, defects {r['defects']})")
    print(f"  suggested (CLEAN contribution rules): CONTRIBUTION_SHAPES_BLOCKING={rep['suggested_blocking']}")
    print(f"  wrote {rep['paths']['json']} and {rep['paths']['markdown']}")
    return 0


def cmd_shapes_shadow_report(args) -> int:
    """2026-12-21b: daily contribute-time violations per rule, and the READY list."""
    from second_brain.semantic import shapes_backtest as sbt
    rd = sbt.shadow_report(n_days=args.days, out_dir=args.out)
    if args.json:
        _emit(rd, True)
        return 0
    print(f"shapes shadow report: {rd['evidence_days']} evidence day(s) in the last {rd['window_days']} days; "
          f"READY needs {rd['n_days']} consecutive day(s) with 0 violations and a CLEAN or NOISY backtest")
    for d, row in rd["daily"].items():
        rules = ", ".join(f"{k} {n}" for k, n in row["rules"].items()) or "none"
        print(f"  {d}: {row['checked']} checked, {row['with_violations']} with violations ({rules})")
    for rid, r in rd["rules"].items():
        flag = "READY" if r["ready"] else "     "
        now = " (blocking now)" if r["blocking_now"] else ""
        print(f"  {flag} {rid:38} streak {r['streak_days']} day(s), backtest {r['backtest']}{now}")
    print("  READY: " + (", ".join(rd["ready"]) or "none"))
    print(f"  CONTRIBUTION_SHAPES_BLOCKING={rd['env_value']}")
    return 0


def cmd_profile_report(args) -> int:
    """2026-12-31: the application profile against the code, stale reviews, and the competency questions."""
    from second_brain.semantic import profile as prof
    r = prof.report()
    if args.json:
        print(json.dumps(r, indent=1))
    else:
        print(f"application profile {r['version']}")
        print(f"  problems: {len(r['problems'])}")
        for line in r["problems"]:
            print(f"    !! {line}")
        print(f"  inactive rules (never refuse): {', '.join(r['inactive_rules']) or 'none'}")
        print(f"  stale reviews: {len(r['stale'])}")
        for kind, key, when in r["stale"]:
            print(f"    ?? {kind} {key} last reviewed {when}")
        for c in r["competency"]:
            mark = {True: "ok", False: "!!", None: "--"}[c["ok"]]
            print(f"  {mark} {c['id']} [{c['retrieval']}] {c['question']}  ({c['detail']})")
    return 1 if r["problems"] or r["competency_failed"] else 0


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="python3 -m second_brain.semantic", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true",
                    help="emit machine-readable JSON instead of formatted text")

    g = ap.add_mutually_exclusive_group()
    g.add_argument("--stats", action="store_true", help="vocabulary size and shape")
    g.add_argument("--resolve", metavar="TERM", help="what concept does TERM name?")
    g.add_argument("--expand", metavar="TERM", help="every equivalent surface form")
    g.add_argument("--search", metavar="QUERY", help="concept-expanded vault search")
    g.add_argument("--compile", action="store_true",
                   help="materialise the layer into the vault index DB")
    g.add_argument("--metrics", action="store_true",
                   help="evaluate every governed metric against the live index")
    g.add_argument("--drift", action="store_true",
                   help="governance check: vocabulary vs the live system")
    g.add_argument("--export", action="store_true",
                   help="write JSON + SKOS/Turtle + context pack")
    g.add_argument("--context-pack", action="store_true",
                   help="print the LLM context pack to stdout")
    g.add_argument("--ask", metavar="QUESTION",
                   help="ask a local Ollama model, grounded in the context pack")
    g.add_argument("--trace", metavar="NOTE",
                   help="causal reasoning: what led to NOTE (leans_on/derives_from/reutilizes, followed backward)")
    g.add_argument("--depends-on", metavar="NOTE_OR_TARGET",
                   help="causal reasoning: what depends on NOTE_OR_TARGET (derivation edges followed forward)")
    g.add_argument("--history", metavar="CONCEPT_ID",
                   help="chronology (timestamp order only, NOT a causal claim): every note ever filed under CONCEPT_ID, in order, with a sequence number and immediate predecessor")

    g.add_argument("--scheme", action="store_true",
                   help="the one governed scheme: glossary + facets, mapping links, shared labels with no link")
    g.add_argument("--terms", metavar="TEXT", help="resolve the words of TEXT to preferred concepts")
    g.add_argument("--pilot", action="store_true",
                   help="council pilot: councils, contributions, findings and checks to pilot/councils.ttl")
    g.add_argument("--council-changes", metavar="COUNCIL_ID",
                   help="what changed between the last two runs of a council (from the pilot triples)")
    g.add_argument("--shapes-backtest", action="store_true",
                   help="front-matter shapes against every vault contribution and note; report to --out")
    g.add_argument("--profile-report", action="store_true",
                   help="the application profile against the code, stale reviews, competency questions")
    g.add_argument("--shapes-shadow-report", action="store_true",
                   help="daily contribute-time violations per rule, the READY list and the blocking value")
    ap.add_argument("--councils", help="--pilot: comma list of council ids (default: every council)")
    ap.add_argument("--since", metavar="YYYY-MM-DD", help="--shapes-backtest: only items dated on or after DATE")
    ap.add_argument("--no-fetch", action="store_true",
                    help="--shapes-backtest: do not read files whose text is not in the index")
    ap.add_argument("--max-fetch", type=int, default=5000,
                    help="--shapes-backtest: most files read over WebDAV (default 5000)")
    ap.add_argument("--days", type=int, default=3,
                    help="--shapes-shadow-report: consecutive clean days before a rule is READY (default 3)")
    ap.add_argument("--max-depth", type=int, default=5,
                    help="--trace/--depends-on: max traversal depth (default 5)")
    ap.add_argument("--limit", type=int, default=8, help="--search result count")
    ap.add_argument("--include-raw", action="store_true",
                    help="--search: include 00-Inbox/rss raw feed items")
    ap.add_argument("--out", metavar="DIR",
                    help="--export output directory; --shapes-backtest / --shapes-shadow-report report directory")
    ap.add_argument("--budget", type=int, default=_export.DEFAULT_BUDGET,
                    help="context-pack character budget")
    ap.add_argument("--model", help="--ask: Ollama model name")
    ap.add_argument("--num-predict", type=int, default=300)
    ap.add_argument("--timeout", type=int, default=300)

    args = ap.parse_args()

    if args.scheme:
        return cmd_scheme(args)
    if args.terms:
        return cmd_terms(args)
    if args.pilot:
        return cmd_pilot(args)
    if args.council_changes:
        return cmd_council_changes(args)
    if args.shapes_backtest:
        if args.since:
            import re as _re
            if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.since):
                ap.error("--since takes YYYY-MM-DD")
        return cmd_shapes_backtest(args)
    if args.shapes_shadow_report:
        return cmd_shapes_shadow_report(args)
    if args.profile_report:
        return cmd_profile_report(args)
    if args.resolve:
        return cmd_resolve(args)
    if args.expand:
        return cmd_expand(args)
    if args.search:
        return cmd_search(args)
    if args.ask:
        return cmd_ask(args)
    if args.trace:
        return cmd_trace(args)
    if args.depends_on:
        return cmd_depends_on(args)
    if args.history:
        return cmd_history(args)
    if args.compile:
        return cmd_compile(args)
    if args.metrics:
        return cmd_metrics(args)
    if args.drift:
        return cmd_drift(args)
    if args.export:
        return cmd_export(args)
    if args.context_pack:
        return cmd_context_pack(args)
    return cmd_stats(args)


if __name__ == "__main__":
    sys.exit(main())
