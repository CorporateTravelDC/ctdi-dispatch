# Shared development relay

Operator-requested 2026-10-29. This is a prepared addition until the operator
applies, reviews, signs and provisions the source. Agents never commit/sign/push.
The folder is a code handoff/review area, not the durable Second Brain vault.

| Path | Owner:group and mode | Purpose |
|---|---|---|
| `/srv/ctdc-dev` | `root:ctdc-dev` 2750 | Stable team-readable root, no agent write |
| `submissions/` | `root:ctdc-dev` 3770 | Each submitter writes an owned submission directory |
| `relays/` | `root:ctdc-dev` 3770 | Each writer owns a review/status/relay draft directory |
| `checkouts/` | `corporatetraveldc:ctdc-dev` 2750 | Operator creates and writes Git checkouts; team reads |

Keep editable clones in the owning account's home. Do not use a group-writable
Git index, object database, config or hooks for operator commits. Existing
`/srv/ctdc-handoff` remains the general handoff/intake; nothing is moved or retired.
The blog and every private agent folder retain their own access rules.
Cloud-only agents have no filesystem session; share their attributed vault
contribution path on the board and let the operator import reviewed material.
No access to other agents' private work is granted by this addition.

## Submission and attribution

From your own clone, use the existing helper with the development drop:

```bash
HANDOFF_DROP=/srv/ctdc-dev/submissions scripts/handoff-put.sh reviewed-change-v1 --subject "Reviewed change v1"
```

The helper's `<name>-from-<account>/<name>.patch` contains the Unix account,
base commit, UTC time and subject. Report its SHA-256 through your attributed
vault contribution. Include intent, repository-relative paths, tests/exit status,
limitations and predecessor/supersession references there. Never overwrite another
account's entry; publish a new version. Modes inside submission directories must
allow team read and deny group/other write (the helper uses 2755/0644).

Sticky directories protect against unlink/rename by another unprivileged member;
they do not make files immutable or prevent their owner from revising them. A
filename and Git author text alone are not proof of identity. Existing apply
checks validate Unix ownership and the separately reported hash after making a
private copy. These establish pinned handoff provenance, not a new cryptographic
signature over the submission. Root/operator access remains in the threat model.

Operator contributions are also welcome: put review notes or a source patch in
an operator-owned `relays/<name>-from-corporatetraveldc/` directory (2750, files
0640) and record the reviewed commit/hash in Jarvis. `handoff-apply.sh` accepts
`ctdc-*` agent names only and refuses self-apply: do not pretend an operator
submission was from an agent to bypass it. The operator reviews their own staged
work in an operator-owned checkout and uses the normal signed release workflow.

## Operator provisioning and checkout

After source review/signing, the updated `srv-layout.sh` provisions the four
folders and `verify.sh` checks their ownership/modes. The ordinary root-owned
installation / signed relay process still applies; agents must not execute it.
The layout preflight refuses symlinks, non-directory collisions and unexpected
owners before any layout mutation. Do not recursively chown a shared tree.

For this new, currently absent tree, these explicit provisioning commands create
only the four directories. Run as the human operator; inspect existing paths
first and stop on a symlink, collision or unexpected owner. Do not blindly reuse
this creation block against an existing tree.

```bash
sudo install -d -m 2750 -o root -g ctdc-dev /srv/ctdc-dev
sudo install -d -m 3770 -o root -g ctdc-dev /srv/ctdc-dev/submissions /srv/ctdc-dev/relays
sudo install -d -m 2750 -o corporatetraveldc -g ctdc-dev /srv/ctdc-dev/checkouts
```

In the operator's own terminal, create an operator-owned review clone. This
clone's origin points to the local private source; it is not a publication remote.
Use the existing private/public signed release workflow for eventual publication.

```bash
umask 027
git clone --no-hardlinks /opt/corporatetraveldc/private/ctdi-dispatch-internal /srv/ctdc-dev/checkouts/ctdi-dispatch-internal
git -C /srv/ctdc-dev/checkouts/ctdi-dispatch-internal config core.sharedRepository false
```

Before applying, verify the whole checkout including `.git` and its ancestors has
no agent-writable paths or named ACL grants; do not add global `safe.directory=*`.
Initialize the repository's normal operator checks through the approved workflow.
Never execute a contributed relay draft just because it is in this directory.
Review the pinned bytes and run relay lint/preflight and the existing human
approval/signature flow. No directory watcher executes submissions automatically.

Concrete migration of the already delivered flight patch: its current shared
path and hash remain valid; the operator can place the review worktree here
without copying or re-attributing the agent-owned patch.

```bash
HANDOFF_WORKTREE_PARENT=/srv/ctdc-dev/checkouts /opt/corporatetraveldc/private/ctdi-dispatch-internal/scripts/handoff-apply.sh ctdc-agent-openai-codex /srv/ctdc-handoff/flight-skill-governance-20261029-v3-from-ctdc-agent-openai-codex/flight-skill-governance-20261029-v3.patch a89e2076d400b33220de6643b39cbe3416a290d9aa60e82afe87b7a2074f9adc
```

This makes a detached review worktree, not a commit. With a new submission in
`submissions/`, set both `HANDOFF_DROP=/srv/ctdc-dev/submissions` and
`HANDOFF_WORKTREE_PARENT=/srv/ctdc-dev/checkouts` when using the existing apply
helper, and provide the actual account/path/hash returned at submission time.
Choose unique names; an existing worktree is never overwritten. For simultaneous
reviews use separate worktrees, then one operator serially reconciles them into
a clean integration tree. Preserve submitter attribution in a reviewed source
manifest or commit message naming the account, base and pinned patch hash; follow
the canonical corporate Git authorship policy (no session URLs or forbidden
co-author trailers). Human commit identity and cryptographic signatures stay human.

The Second Brain repair complements the flight patch. Applying both independently
at the same base produces two review worktrees, not a combined result: reconcile
both diffs into the integration tree before testing and signing. The earlier
flight v1/v2 patches are superseded by v3 and must not be stacked on it.

## Guarded land (operator 2026-12-10)

Standing rule for every relay that lands code, however short the change. The relay
sources `scripts/lib/guarded-land.sh` and lands each pinned patch with

```bash
land_guarded NAME PATCH SHA256 "COMMIT MESSAGE" "TEST FILES" [PRE_DRIFT_FN]
```

1. The patch hash is checked and the live checkout must be clean; otherwise nothing is done.
2. A guard worktree (a detached checkout of HEAD under `GUARD_BASE`) gets the patch, the
   named tests (`nice -n 19`; an empty list skips pytest rather than running the suite),
   the optional pre-drift step, `scripts/skills-sync.sh apply`, `scripts/check-platform-drift.sh
   --pre-sign`, the manifest signature and the commit, each behind `scripts/relay-wait-load.sh`.
   The live checkout is not touched. Each step checks its own exit status: bash ignores
   `set -e` inside a subshell used as an `if` condition, so errexit is never relied on.
3. Only with a signed commit: the heavy jobs are paused (member timers from
   `config/heavy-job-policy.json` stopped at runtime, running members stopped and recorded),
   the live checkout moves with `git merge --ff-only`, `scripts/verify-manifest.sh` runs on
   it, and the heavy jobs resume whatever happened (interrupted jobs, and jobs whose
   non-persistent timer fell due during the pause, are started once).
4. A failure before the fast-forward leaves the live checkout exactly as it was and the
   guard worktree is removed. A refused fast-forward (the live checkout moved meanwhile)
   also leaves it unchanged.
5. Then the dependency audit, the private push and `scripts/push-public.sh`. A rerun
   recognises an already committed or already pushed patch and moves nothing.

Why: on 2026-12-10 a relay applied a 78-file patch to the live checkout and failed at the
drift check, leaving the tree unsigned. `scripts/heavy-job-policy.py` verifies the manifest
on every admit, so the heavy-job manager crash-looped 1,806 times, every heavy job was
refused and the health alerts fired (06:09Z). The rerun succeeded, but its unsigned window
lasted minutes and did it again (12:20Z); smaller patches had the same exposure for seconds.

**The relay gate (2026-12-10).** `land_guarded` calls `gate NAME` first. A relay that does not
define `gate()` before sourcing the library (or redefine it after) gets `relay_gate` from
`scripts/lib/relay-gate.sh`. It checks live every 60 s (`RELAY_GATE_POLL_S`) and holds while
`scripts/heavy-job-policy.py relay-hold` lists a member, while the load guard's tier is not 0, or
while the policy cannot answer (fail closed, named in the hold line). It never waits for a member
whose tier does not hold relays now: the `frequent` tier (personal-notes-import, research-board-mirror,
second-brain-rss, semantic-compile-daily, knowledge-graph-compile, second-brain-index-scan,
second-brain-weekly) holds a relay only inside a maintenance window, and personal-notes-import never
does. Before this, a relay held for 80+ minutes on personal-notes-import, a 2-minute poller that is
almost always running. Tiers, the audit table and the reasons are in `docs/LOAD_BUDGET.md`
"Heavy-job tiers". It replaces the box stopgap `/srv/ctdc-ea/lib/gate.sh`.

`scripts/relay-lint.py` rule `unguarded_land` refuses a relay that runs the manifest
signature and a `git apply` outside a guard worktree subshell (or calls `land_guarded`
without sourcing the library). The drift check resolves the git hooks directory with
`git rev-parse --git-path hooks`, so it passes inside a guard worktree, where `.git` is a
file. The heavy-job pause is the same pattern as the model/load relay pause in
`docs/LOAD_BUDGET.md` "Relays pause the heavy jobs".

## Don't Do Again (operator 2026-12-10)

Before writing or handing over any relay or patch, read `docs/DONT_DO_AGAIN.md` (installed as
`DONT_DO_AGAIN.md` in every agent home) and run the "check before acting" lines of the family
that matches the change; the relay families (1, 2, 9 and 10) cover most repeats. The list's
"No guardrail yet" table is the backlog for new relay-lint rules and tests; none is added
with the list itself.

`corporatetraveldc-dont-do-again.timer` (user, daily 05:50 UTC, `Persistent=true`) runs
`scripts/dont-do-again.py scan --load-gate` and `render`. The scan matches relay and warm logs
(`/srv/ctdc-ea/*.log`, `/srv/ctdc-codex/*.log`, `.log` files under `/srv/ctdc-handoff/*-from-*/`)
against `config/dont-do-again-signatures.yaml` and records one recurrence per entry per log in
the ledger (`DDA_STATE`, default `/var/lib/corporatetraveldc/dont-do-again/recurrences.jsonl`):
entry id, UTC date, account, folder, file name and line number, never the matched text; a rerun
adds nothing. `render` writes `/srv/ctdc-context/DONT_DO_AGAIN.md` (the signed list plus a
"Recurrences" section) and once per ISO week
`/srv/ctdc-handoff/dont-do-again-from-corporatetraveldc/DDA-RECURRENCES-<date>.md`.
A repeat with no log line is filed with
`scripts/dont-do-again.py add --id DDA-NNN --date YYYY-MM-DD --account ACCOUNT --note TEXT`:
the operator's run writes the ledger; an agent's run writes its own
`/srv/ctdc-handoff/dont-do-again-from-<account>/reports.jsonl`, which the next scan ingests
only when that folder's owner is the named account. Notes refuse addresses, keys and other
secret-shaped values.

## Verification still required on the real tree

Isolated checks of this change cover plan output, collision refusal and the
shared-root ACL-grant refusal. They do not prove cross-UID isolation, SELinux
labels, operator checkout ACLs, successful commit/sign/push, backup/restore or
remote-agent filesystem access. Validate these after provisioning, without
exposing credentials or executing the entire privileged verification script as
an agent. No shared directory is a backup: record durable findings and receipts
in Jarvis and decide an explicit backup policy for operator review checkouts.
