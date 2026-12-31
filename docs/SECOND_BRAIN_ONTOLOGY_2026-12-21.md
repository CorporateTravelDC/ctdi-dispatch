# One governed scheme and the Ontology Pipeline (2026-12-21)

Operator decision, 2026-12-21: the second brain is part of the platform and has no separate use today. So the
platform has ONE governed scheme. The platform glossary and the second-brain semantic layer are one vocabulary in
the `sb:` namespace (`https://example.com/ns/second-brain/`). Pipeline stages 2 to 6 of Jessica
Talisman's Ontology Pipeline are built on top of it, in one change.

Reference: Jessica Talisman, "Ontology", an excerpt of the book *Ontology Pipeline*. The stages are controlled
vocabulary, metadata schema, taxonomy, thesaurus, ontology and knowledge graph. The work is iterative and is never
"set and forget". Reuse W3C standards. Label, justify and document every custom element.

## Where each stage stands

| Stage | State | Where |
|---|---|---|
| 1. Controlled vocabulary | Built. One scheme. | `docs/glossary.yaml`, `src/second_brain/semantic/ontology.json`, `src/common/scheme_crosswalk.json`, loader `second_brain.semantic.scheme` |
| 2. Metadata schema | Built. Every rule blocks by default (2026-12-21). | `second_brain.semantic.metadata`, `src/second_brain/semantic/shapes.ttl` |
| 3. Taxonomy | Built. | `skos:broader`, `skos:narrower`, `skos:hasTopConcept` in the export. Glossary scopes are `skos:Collection` members. |
| 4. Thesaurus | Built. | altLabels, definitions, scope notes, the crosswalk mapping links |
| 5. Ontology | Core only. | `src/second_brain/semantic/core.ttl` (OWL), used by the council pilot |
| 6. Knowledge graph | Partly typed. | `knowledge_graph/build_graph.py` predicates and typed edges, `pilot/councils.ttl` |

Honest label: `ontology.json` is a governed SKOS thesaurus with provenance facets (stage 4). It is not an ontology
by Talisman's test, and the docs do not call it one. The ontology is `core.ttl`. This avoids "fauxtology".

## Stage 1: one scheme, merged by the loader

Each term is authored in one place only:

- `docs/glossary.yaml`: the acronyms (200) and the platform terms (75). `scripts/render-glossary.py --write` now also
  writes `src/common/glossary_scheme.json` from it. `--check` fails when that file is stale.
- `src/second_brain/semantic/ontology.json`: the seven facets, the agents, the metrics and the assignment rules.
- `src/common/scheme_crosswalk.json`: the authored mapping links between the two.

`second_brain.semantic.scheme.load_scheme()` reads the three files and gives one scheme. It has one
`skos:ConceptScheme` for each facet, plus `sb:scheme-platform` and `sb:scheme-acronyms`.

Why this design, and not "glossary.yaml becomes a generated view":

1. `glossary.yaml` is the reviewed source of `GLOSSARY.md`, the persona rules block and every pamphlet. Its tests lock
   that output. This design changes none of those bytes. The only new generated file is the JSON.
2. The second-brain compile still reads `ontology.json` only. No note gets a new concept assignment from this change.
3. The runner and poller images copy `src/`, never `docs/`. The JSON sits in `src/common/`, so it is in the signed
   manifest and in every image, and no YAML parser runs at run time.

Rules for duplicates:

- A concept id is unique across every scheme. Glossary ids are `platform-<slug>` and `acronym-<slug>`.
- An `exactMatch` inside one scheme folds the concept into its target. Example: `Jarvis` and its aliases become
  altLabels of `second brain`. So the merged scheme has 74 platform concepts for 75 platform terms.
- An `exactMatch` across schemes links two concepts, one in each scheme. Term resolution follows the link to the
  target. Example: the vault entity `entity_swim` points to the glossary acronym `SWIM`.
- Every label that a glossary concept shares with a second-brain concept needs one crosswalk link. The scheme test
  fails on a shared label with no link. On 2026-12-21 there were 33 shared labels. All are linked: 23 `exactMatch`,
  2 `closeMatch`, 4 `broadMatch`, 4 `relatedMatch`, 1 `related` inside the platform scheme.

Governance: `ontology.json` is now 1.4.0, with a changelog entry. The change is additive. No concept id, prefLabel or
facet changed.

## Stage 2: metadata schema on standards

Contribution front matter maps to Dublin Core Terms and PROV-O:

| Front-matter key | Property | Value |
|---|---|---|
| `account` | `dct:creator`, `prov:wasAttributedTo` | `sb:account-<account>`. An agent account is a `prov:SoftwareAgent`, any other a `prov:Person`. |
| `task` | `dct:isPartOf`, and `sb:partOfCouncil` for a council task | `sb:task-<task>`, `sb:council-<id>` |
| `title` | `dct:title` | one string, at most 200 characters, never empty. A missing or blank title becomes `draft.<task>.<UTC stamp>`. |
| `title_generated` | not exported | `true` when the platform wrote the placeholder title |
| `content_sha256` | `dct:identifier` | `sha256:<64 hex>` |
| `submitted_at` | `dct:created`, `prov:generatedAtTime` | `xsd:dateTime` in UTC with Z |
| `status` | `bibo:status` | the bibo draft status. Agents never publish. |
| `request_signature` | not exported | a session trace, not metadata about the work |
| the vault path | `dct:bibliographicCitation` | where the file is |
| `source`, `subject`, `supersedes`, `is_replaced_by`, `derived_from` (optional) | `dct:source`, `dct:subject`, `sb:supersedes`, `dct:isReplacedBy`, `prov:wasDerivedFrom` | accepted by the shapes; no writer sets them today |

`shapes.ttl` is the specification: `sb:ContributionShape` and `sb:NoteShape` in SHACL. The runtime check is
`metadata.validate_front_matter()`, a hand-written twin of the shapes. A test reads `shapes.ttl` and requires that
the two agree on every property path and count.

At contribute time the signed route (`POST /api/v1/workspace/contribute`) and the agent-gateway tool
`workspace_contribute` both call `governance.prepare_contribution`. Every violation is logged (rule ids and
messages, never values), counted and written to the shadow log. A violation of a blocking rule refuses the write
with 422, and the message names the rule ids. Since 2026-12-21 every rule blocks by default (next section).

### Titles and the default (operator 2026-12-21)

The whole-vault backtest found all 22 rules CLEAN. The operator then made every rule block by default, and made a
title mandatory for every contribution.

- Every contribution has a title. A caller sends a real one. When the title is missing or blank, the platform
  writes the placeholder `draft.<task>.<UTC stamp>`, for example `draft.substack-notes.20261221T183000Z`. The stamp
  is the `submitted_at` time. With no task, the placeholder is `draft.untitled.<UTC stamp>`.
- The front matter of a placeholder contribution has `title_generated: true`. Find these files and rename them
  later. The shapes do not refuse unknown fields, so this field passes every rule. It is not exported to RDF.
- A real title is never replaced. `scripts/workspace-contribute.sh` without `--title` prints a one-line note and
  sends no title. The gateway tool keeps `title` optional, and its description names the placeholder.
- `CONTRIBUTION_SHAPES_BLOCKING` unset or empty means `all`. Of the 22 rules, 19 are contribution rules and the
  contribute check runs those 19. The 3 note rules apply only to notes.
- Emergency roll-back: set `CONTRIBUTION_SHAPES_BLOCKING=0` (or `none`) in the web environment to block nothing,
  or a comma list of rule ids to block only those rules. The web process reads the value at each request. The
  shadow log keeps its lines in every mode.
- If a rule blocks, read the 422, fix the front matter and send it again. Never strip the check.

### Backtest, shadow log and progressive blocking (2026-12-21b)

Each rule has an id, `<shape>.<field>.<check>` (for example `contribution.title.min`). The checks are `min`,
`max`, `pattern`, `length`, `hash`, `datetime`, `date` and `draft` (`metadata.RULES`, 22 rules).

- `CONTRIBUTION_SHAPES_BLOCKING` accepts `all` (or `1`, the old form), or a comma list of rule ids. Only a
  violation of a listed rule refuses the write. The other rules stay log-only. Unset or empty means `all` (since
  2026-12-21). `0` or `none` blocks nothing. An unknown id is ignored and logged. The web process reads the value
  at each request.
- The shadow log: each checked contribution adds one line to
  `/var/lib/corporatetraveldc/semantic/shapes-shadow/<UTC day>.jsonl`. The line holds the time, the failed rule
  ids and the rule ids that refused the write. It never holds a value, a title or a path.
- `python3 -m second_brain.semantic --shapes-backtest [--since YYYY-MM-DD] [--out DIR] [--no-fetch]` checks every
  contribution and note in the vault. It reads the vault index with one SELECT. It reads a file over WebDAV
  (GET only) when the index has no text for it. It writes `shapes-backtest.json` and `shapes-backtest.md` to
  `/var/lib/corporatetraveldc/semantic/shapes-backtest/`.
- `python3 -m second_brain.semantic --shapes-shadow-report [--days N]` prints the daily violations for each rule,
  the READY list and the exact `CONTRIBUTION_SHAPES_BLOCKING` value.

The verdict of a rule in the backtest:

| Verdict | When | What to do |
|---|---|---|
| CLEAN | no item fails the rule | it can block at once |
| NOISY | every failure is LEGACY (see below) | keep it log-only until the shadow report shows it READY |
| REAL | one or more failures are defects | review the defects before it blocks |

A failure is LEGACY when the first matching line applies, else it is a defect:

1. A required field is missing, and the item has no front matter at all (the route always writes front matter).
2. A required field is missing, and the item is dated before 2026-10-05 (all contribution fields arrived then).
3. The title is empty. Before 2026-12-21 the route allowed an empty title (its default was `""`). It now writes a
   placeholder title.
4. A date check fails on a recognised older format: date only, no seconds, no zone, an offset, a space
   separator, a slash date or an epoch number.

A contribution rule is READY when the shadow log has N consecutive evidence days (default 3) with 0 violations
of the rule, and the backtest marks it CLEAN or NOISY. An evidence day is a UTC day with one or more checked
contributions. A day with no contribution neither counts nor breaks the run.

Rollout: run the backtest. Block the CLEAN rules. Keep a 3-day shadow for the others. Block each rule when it is
READY.

## Stages 3 and 4: taxonomy and thesaurus in the export

`export.to_turtle(m, scheme)` adds to the facet Turtle:

- the platform and acronym concepts, with prefLabel, altLabels (aliases and the acronym expansion), definition,
  scope note, `dct:source` and `dct:bibliographicCitation`;
- `skos:narrower` for every `skos:broader`, and `skos:hasTopConcept` / `skos:topConceptOf` for every scheme;
- one `skos:Collection` for each glossary scope (aviation, platform, agents and the others);
- the crosswalk links as `skos:exactMatch`, `closeMatch`, `broadMatch`, `relatedMatch` and `related`;
- the check-status scheme;
- the front-matter mapping, as one `rdf:Property` for each key with `rdfs:subPropertyOf` the standard properties.

Without the `scheme` argument the output is byte-for-byte the old output. `write_all()` passes the scheme and also
copies `core.ttl` and `shapes.ttl` to `/var/lib/corporatetraveldc/semantic/`.

## Stage 5: the OWL core

`core.ttl` holds the ontological commitment as the ontology description. It reuses PROV-O, Dublin Core Terms and
SKOS, and declares the external terms it uses, so no tool fetches anything from outside the box.

Classes: `sb:Council`, `sb:Check` and `sb:Relay` (each a `prov:Activity`); `sb:Contribution`, `sb:Finding`,
`sb:Source`, `sb:Decision` and `sb:Publication` (each a `prov:Entity`). Accounts are `prov:SoftwareAgent` or
`prov:Person`.

Disjoint: Council, Check and Relay. Contribution, Decision and Publication (agents draft, they never publish).
Finding and Source are not disjoint, because a later run can check a finding against an earlier contribution.

Properties: `sb:checkedAgainst` (Finding to Source), `sb:checkOf` (Check to Finding), `sb:checkStatus` (Check to a
concept of `sb:scheme-check-status`), `sb:reportedIn` (Check to Contribution), `sb:statedIn` (Finding to
Contribution), `sb:partOfCouncil` (Contribution to Council), `sb:supersedes` (equivalent to `dct:replaces`),
`sb:decidedBy` (Decision to Agent), `sb:findingKey`. Each one has a label, a comment and an `sb:justification`.

The check-status scheme is authored in `ontology.json` (`check_status`): STILL TRUE, CHANGED, PARTLY CHANGED (narrower
than CHANGED) and COULD NOT RE-CHECK.

No reasoner runs on the box. The core test checks that every `sb:` term is declared, that every domain and range is a
declared class, and that every custom element has its three annotations.

## Stage 5 to 6: the council pilot

`second_brain.semantic.pilot` reads the vault index (one SELECT, read-only) for the files under
`Series/contributions/council-*/` and writes `/var/lib/corporatetraveldc/semantic/pilot/councils.ttl` and
`councils-summary.json`. The rules are in the module docstring. In short:

- A finding is one row of a markdown table that has a status column. Its key is the section code (A1, B1, C1) or the
  heading slug, plus the row number or the first cell.
- A check is a finding whose status cell carries a mark. Two different marks in one cell give PARTLY CHANGED.
- A source is each URL in a source, evidence or authority column.
- A contribution `prov:wasDerivedFrom` another contribution of the same council when it names that file's UTC stamp.

`common.council_changes` answers "what changed between run A and run B" from the triples, in pure Python. CLI:
`python3 -m second_brain.semantic --council-changes <id>`. The daily compile runs the pilot for every council folder
(`SEMANTIC_PILOT_COUNCILS` limits it, `SEMANTIC_PILOT=0` turns it off).

Measured on 2026-12-21 against one real 12-20 contribution (scratch copy, not the live run): 83 findings, 82 checks,
74 sources, 1,336 triples. `rapper` and the platform reader agree on the triple count.

## Stage 6: typed knowledge graph

Every graph edge now carries `predicate` beside its old `type` and `weight`: `dct:references` (wikilink),
`sb:member_of_hub` (a wikilink to an entity hub), `skos:broader`, `skos:related`, `sb:inDomain`, `dct:subject`.
New typed edges (origin `typed`) come from the evidenced derivation rows (`prov:wasDerivedFrom`, `sb:leans_on`,
`sb:reutilizes`), the council pilot (named inputs) and front-matter `supersedes` or `replaces` lines.

They are added after the layout, so no node moves. Their layer starts off in the viewer. `meta.predicates` counts
each predicate and `meta.predicate_prefixes` names the namespaces. `sb:member_of_hub` uses the IRI of the linkage
concept of the same name as a property (OWL 2 punning).

The graph output stays off the public mirror (`scripts/scrub-public-tree.py` drops the tracked graph files). The pilot
file is on the data volume, never in the repository.

## The ontology reasons, the model words it

`common.term_resolver.resolve_terms()` is the one function that maps the words of a question to preferred concepts.
Short all-capital forms match with the same capitals only, so "et" is not Eastern Time.

- `export.to_context_pack(question=...)` puts a "Terms in the question" block in the header of the context pack.
- The runner Ask bar puts at most `ASK_TERM_LINES` (3) glossary lines into the model context.
- The Ask bar answers "what changed in council X" with fact lines from the pilot triples, before the model speaks.

`ASK_ONTOLOGY=0` turns both Ask additions off. The default is on, because the Ask tests stay green with it on.

## Load

Measured on the box on 2026-12-21 at a 1-minute load of 22 to 24, in a scratch venv that no image uses:

| Step | Import | Work | Peak memory |
|---|---|---|---|
| rdflib 7.6.0, parse the merged export (4,396 triples) | 0.66 s | 0.31 s | 37 MB |
| pyshacl 0.40.2 with rdflib, validate the pilot data | 0.63 s | 0.28 s load and validate | 45 MB |
| `common.turtle_lite` and `metadata`, parse the merged export | 0.09 s | 0.10 s | 23 MB |
| `metadata.validate_front_matter`, 1,000 contributions | (above) | 0.009 s | (above) |

pyshacl and the hand-written check agreed on six synthetic cases (one valid, five invalid). Neither rdflib nor pyshacl
is added to any image: the reader and the check are stdlib only. The relay post-check also runs the host's `rapper`
on every Turtle file.

## Governance: not set and forget

- 2026-12-31: the application profile (`src/second_brain/semantic/profile.json`) adds the requirements, warrants,
  rule lifecycle, competency questions and the external crosswalk. See `docs/SECOND_BRAIN_APPLICATION_PROFILE_2026-12-31.md`.
  `python3 -m second_brain.semantic --profile-report` is the quarterly review list.

- Review `ontology.json`, `scheme_crosswalk.json`, `core.ttl` and `shapes.ttl` each quarter.
- A new glossary term that shares a label with a facet concept fails the scheme test until it has a crosswalk link.
- A new custom element in `core.ttl` fails the core test until it has a label, a comment and a justification.
- Changes are additive. A changed prefLabel or a removed concept needs a minor version and a changelog entry.

## Flags

| Flag | Where | Default | Effect |
|---|---|---|---|
| `CONTRIBUTION_SHAPES_BLOCKING` | web | unset = `all` | `all` (or `1`) or a comma list of rule ids: a violation of a listed rule refuses the contribution (422). `0` or `none` blocks nothing (emergency roll-back). |
| `SHAPES_SHADOW_DIR` | web, semantic CLI | `/var/lib/corporatetraveldc/semantic/shapes-shadow` | the shadow log directory |
| `SHAPES_BACKTEST_DIR` | semantic CLI | `/var/lib/corporatetraveldc/semantic/shapes-backtest` | the backtest report directory |
| `SEMANTIC_EXPORT_DAILY` | semantic compile | 1 | write the merged export after each compile |
| `SEMANTIC_PILOT` | semantic compile | 1 | run the council pilot after each compile |
| `SEMANTIC_PILOT_COUNCILS` | semantic compile | empty (every council) | comma list of council ids |
| `ASK_ONTOLOGY` | runner | 1 | glossary lines and council changes in Ask |
| `ASK_TERM_LINES` | runner | 3 | most glossary lines in one Ask prompt |
