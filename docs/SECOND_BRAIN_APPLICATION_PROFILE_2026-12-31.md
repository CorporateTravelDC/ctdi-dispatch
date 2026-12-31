# The application profile, rule lifecycle and competency questions (2026-12-31)

Operator request, 2026-12-31: close the gaps that Jessica Talisman names in The Ontology Show, Ep 2
(https://youtu.be/LOv38GaknYw). This change builds on the one governed scheme of 2026-12-21
(`docs/SECOND_BRAIN_ONTOLOGY_2026-12-21.md`). It is additive. No concept id, prefLabel or front-matter rule changes.

## The four gaps and what closes each one

| Gap (episode time) | Before | Now |
|---|---|---|
| Application profile (32:48-36:00) | No file stated the requirements, the warrants or the vocabularies in use. | `src/second_brain/semantic/profile.json` |
| Competency questions (39:14-40:16) | Tests checked the code, not the questions. | 11 questions in the profile. Each has a retrieval type and an offline check. |
| Shape governance (53:56-56:00) | Rules had no status, owner or review date. | A lifecycle entry for each of the 22 rules and each node shape. Only an active rule can refuse. |
| Open vocabularies (30:41) | The crosswalk linked only our own schemes. | `src/common/external_crosswalk.json`: links to PROV-O, DCMI Type, SKOS and PKO. |

## The profile

`profile.json` follows the DCMI Singapore Framework. It holds:

- **Functional requirements** FR-1 to FR-9. Every rule and every competency question names one. A requirement
  that nothing uses is a problem.
- **Warrants.** The user warrant tells how the scheme helps its users. The literary warrant tells how it fits other
  systems. The organisational warrant tells how it helps the business.
- **Vocabularies.** Each prefix with its namespace and use. Every prefix in `core.ttl` and `shapes.ttl` must be
  declared here with the same namespace.
- **Documents.** The shape and the front-matter map for a contribution and for a note.
- **Crosswalks.** The internal and the external crosswalk files.
- **Lifecycle** of each rule and each node shape: status, since, reviewed, requirement and reason.
- **Competency questions** with retrieval type, layer, requirement, review date and check.

`second_brain.semantic.profile.validate()` holds the profile to the code. The test
`tests/second_brain/test_application_profile_20261231.py` requires an empty list.

## Rule lifecycle

The statuses are `active`, `deprecated` and `retired`.

- `active`: the rule is checked. It refuses a contribution when `CONTRIBUTION_SHAPES_BLOCKING` lists it (the
  default lists every rule).
- `deprecated`: the rule is checked and logged. It never refuses.
- `retired`: the rule stays in the record. It never refuses.

`metadata.blocking_rules()` removes every inactive rule from the blocking set. If the profile cannot be read, no
rule is removed, so every listed rule still blocks. On 2026-12-31 all 22 rules are active, so the live behaviour
does not change.

To change a status, edit the entry, give a reason and the date, and land the change like code.

## Competency questions

Each question names its retrieval type: lookup, subsumption, traversal or inference. The check runs against the
shipped files with no network (FR-7).

| Kind | What it checks |
|---|---|
| `resolve` | the term resolver gives the expected preferred concept |
| `narrower` | the scheme gives the expected narrower concepts |
| `top` | the broader chain ends at the expected top concept |
| `disjoint`, `subclass` | the OWL core axioms, by transitive `rdfs:subClassOf` and `owl:AllDisjointClasses` |
| `external` | the external crosswalk gives the expected standard term |
| `blocking` | the rules that refuse by default are the active contribution rules |
| `offline` | the core has no `owl:imports` |
| `runtime` | listed only. It needs live data (CQ-10, council changes). |

The inference is application logic over the core axioms. No reasoner runs on the box.

## External crosswalk

Each link has a source concept, a SKOS mapping property, a full IRI in a declared namespace and a note. The
loader refuses an unknown concept, an undeclared namespace, a missing note and a duplicate link. The export writes
each link. Term resolution never follows these links.

The OWL core is now 1.1.0. It declares `pko:ProcedureExecution` (PKO 2.0.0, Cefriel, CC BY 4.0) and states
`sb:Relay rdfs:subClassOf pko:ProcedureExecution`. A relay run is the execution of a reviewed procedure.

## Glossary

Ten terms in the governance scope: controlled vocabulary, taxonomy, thesaurus, ontology, knowledge graph (alias
context graph), context layer, application profile (alias MaP), competency question, scheme warrant and rule
lifecycle. "Context graph" now resolves to the knowledge graph concept.

## Review

`python3 -m second_brain.semantic --profile-report` prints the problems, the inactive rules, the stale reviews
(older than 92 days) and the result of each competency question. It exits 1 on a problem or a failed question.
Review the profile each quarter, with the files that `docs/SECOND_BRAIN_ONTOLOGY_2026-12-21.md` names.
