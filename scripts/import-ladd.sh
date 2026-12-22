#!/usr/bin/env bash
# scripts/import-ladd.sh -- THE LADD filter import (2026-11-04, operator; one script since 2026-12-01, was ladd-import.sh
# plus the standing relay's home-directory steps). Short form on the box: bash /srv/ctdc-ea/rl
# docs/LADD_CUI_HANDLING.md. Run as the operator; the import itself runs in the poller container.
#
#   scripts/import-ladd.sh [--supersede SEQ,SEQ] [--reason TEXT] [--same-week fail|protect]
#   scripts/import-ladd.sh --validate [SEQ]   no files: re-check the master against import SEQ's look-aside version
#
# Intake, either way:
#   - in ~/ as LADD_* (modified in the last 2 days): step 0 moves them into the RAM intake, verifies the copies,
#     shreds the disk copies, and at the end ledgers them (`ladd-source-deleted`, home directory) and runs fstrim;
#   - or straight into $LADD_INTAKE (default /run/user/$UID/ladd-intake, tmpfs = RAM), e.g.
#   scp LADD_Industry_*.txt LADD_remove_*.txt corporatetraveldc@<box>:/run/user/1000/ladd-intake/
# Industry/Source filters: names containing "Industry" or "Source"; remove lists: names containing "remove".
#
# What it does, counts and hashes only (never a value from the files):
#  1. Encrypts every intake file at once with a fresh per-run AES-256 key held only in this process
#     (never written anywhere); the plaintext leaves RAM. From here on only ciphertext exists outside
#     the import process.
#  2. Streams the decrypted files into the poller container's /dev/shm (tmpfs; the container's /tmp is
#     disk-backed overlay storage) and imports them (stamp-only comparison first, then the import: ADD only, removals per the removal files; never a replace).
#     2026-12-03 (operator): removed, then listed in a LATER week = listed again (faa_ladd_relists); it must hold for
#     two import weeks, else it stays protected as "cautionary". A removal and a listing in the SAME week stops the
#     import before anything is written (exit 3; --same-week protect keeps them protected instead), as does one file
#     used as both filter and remove file, or under two dates. On that refusal the files go back into the RAM intake
#     (decrypted from this run's ciphertext), so the rerun needs no new copy.
#  3. LOOK-ASIDE check (scripts/ladd_lookaside.py; operator 2026-12-01): ONE master, never rebuilt. This import's
#     look-aside version is kept as keyed hashes only (master before, file, removals, master after) and checked
#     through the real lookup path, db.faa_is_ladd(): (1) everything on the master before still shows protected,
#     every addition shows protected, every removal no longer does; (2) the master after = before + additions -
#     removals by hash, every entry protected, every removal removed. Fail = stop; the intake is still
#     crypto-erased (the key dies with the run), so re-supply the files from the original copy.
#     Hash key: ~/.config/ctdc/ladd-lookaside.key (0600, made on first use, passed to the container by name only).
#     Losing it only means the next import starts a new baseline (the master itself is untouched).
#  4. Crypto-erase (NIST SP 800-88 Rev.1 cryptographic erase): the key is destroyed, the ciphertext and
#     the container copies removed, the intake folder checked empty. Ledger entry `ladd-source-deleted`.
#  5. Optional supersede: a `ladd-supersede` entry names the earlier seqs this run replaces and why
#     (the earlier entries stay; nothing is ever deleted from the ledger).
set -euo pipefail
REPO_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
CTR="${LADD_CONTAINER:-systemd-corporatetraveldc-poller}"
INTAKE="${LADD_INTAKE:-/run/user/$(id -u)/ladd-intake}"
SUPERSEDE=""; REASON=""; VALIDATE=""; SAME_WEEK=fail
while [[ $# -gt 0 ]]; do
  case "$1" in
    --supersede) SUPERSEDE="${2:?}"; shift 2 ;;
    --reason) REASON="${2:?}"; shift 2 ;;
    --same-week) SAME_WEEK="${2:?}"; shift 2; [[ "$SAME_WEEK" == fail || "$SAME_WEEK" == protect ]] || { echo "--same-week fail|protect" >&2; exit 64; } ;;
    --validate) VALIDATE=latest; shift; [[ "${1:-}" =~ ^[0-9]+$ ]] && { VALIDATE="$1"; shift; } ;;
    *) echo "usage: $0 [--supersede SEQ,SEQ] [--reason TEXT] [--same-week fail|protect] | --validate [SEQ]" >&2; exit 64 ;;
  esac
done
[[ -n "$SUPERSEDE" && -z "$REASON" ]] && { echo "--supersede needs --reason" >&2; exit 64; }
# the look-aside hash key: the operator's own, 0600, made once; exported by name, never printed
LA_KEY_FILE="${LADD_LOOKASIDE_KEY_FILE:-$HOME/.config/ctdc/ladd-lookaside.key}"
if [[ ! -s "$LA_KEY_FILE" ]]; then
  install -d -m 0700 "$(dirname "$LA_KEY_FILE")"
  (umask 077; openssl rand -hex 32 > "$LA_KEY_FILE")
  echo "look-aside hash key created (first use): $LA_KEY_FILE"
fi
LADD_LOOKASIDE_KEY="$(cat "$LA_KEY_FILE")"; export LADD_LOOKASIDE_KEY
if [[ -n "$VALIDATE" ]]; then
  V="/dev/shm/ladd-validate-$$"
  trap 'podman exec "$CTR" rm -rf "$V" </dev/null >/dev/null 2>&1 || true' EXIT
  podman exec "$CTR" sh -c "umask 077; mkdir -p '$V'" </dev/null
  podman cp "$REPO_DIR/scripts/ladd_lookaside.py" "$CTR:$V/ladd_lookaside.py" </dev/null
  VARGS=(validate); [[ "$VALIDATE" != latest ]] && VARGS+=(--seq "$VALIDATE")
  podman exec -w /app -e PYTHONPATH=/app/src -e LADD_LOOKASIDE_KEY "$CTR" python3 "$V/ladd_lookaside.py" "${VARGS[@]}" </dev/null
  exit $?
fi
LOG="/srv/ctdc-ea/ladd-import-$(date -u +%Y%m%dT%H%MZ).log"
[[ -d /srv/ctdc-ea && -w /srv/ctdc-ea ]] && exec > >(tee -a "$LOG") 2>&1
[[ "$(findmnt -n -o FSTYPE --target "$(dirname "$INTAKE")" 2>/dev/null)" == tmpfs ]] || { echo "intake $INTAKE is not on tmpfs" >&2; exit 1; }
install -d -m 0700 "$INTAKE"

# 0. Files dropped in ~/ (the phone's usual path): into the RAM intake, then the disk copies shredded
HOME_HASHES=""
mapfile -t HOMESRC < <(find "$HOME" -maxdepth 1 -type f -name 'LADD_*' -newermt '-2 days' | sort)
if (( ${#HOMESRC[@]} )); then
  echo "== 0. ~/ copies -> RAM intake (${#HOMESRC[@]} file(s))"
  printf '   %s\n' "${HOMESRC[@]##*/}"
  shopt -s nocasematch
  [[ "${HOMESRC[*]}" == *industry* || "${HOMESRC[*]}" == *source* ]] || { echo "!! no Industry/Source filter file among them; nothing moved" >&2; exit 1; }
  shopt -u nocasematch
  echo "   sudo once (fstrim at the end)"; sudo -v </dev/tty
  for f in "${HOMESRC[@]}"; do
    HOME_HASHES+="$(sha256sum "$f" | cut -d' ' -f1) $(stat -c %s "$f") ${f##*/}"$'\n'
    cp --preserve=mode "$f" "$INTAKE/"
    cmp -s "$f" "$INTAKE/${f##*/}" || { echo "!! copy mismatch for ${f##*/}; disk copy left in place" >&2; exit 1; }
  done
  for f in "${HOMESRC[@]}"; do shred -u "$f"; test ! -e "$f"; done
  echo "   disk copies removed; intake holds $(ls -A "$INTAKE" | wc -l) file(s)"
fi
shopt -s nullglob
FILES=("$INTAKE"/*.txt)
(( ${#FILES[@]} )) || { echo "no .txt files in $INTAKE" >&2; exit 1; }

# 2026-12-03: wait (never exit) while the poller container is down -- a load shed or a restart. Before the encrypt
# step the files simply stay in the RAM intake; after it, they stay encrypted there until the run completes.
ctr_up() { [[ "$(podman inspect -f '{{.State.Running}}' "$CTR" </dev/null 2>/dev/null)" == true ]]; }
wait_ctr() {
  local n=0 max="${LADD_CTR_WAIT_S:-14400}"
  until ctr_up; do
    (( n % 600 == 0 )) && echo "   $CTR is not running (load shed or restart); waiting, files kept ($(date -u +%H:%MZ))"
    sleep 30; n=$((n + 30))
    (( n < max )) || { echo "!! $CTR did not come back within $((max / 3600)) h; stopping" >&2; exit 1; }
  done
}
wait_ctr

echo "== 1. Encrypt the intake with a per-run key (held in this process only)"
KEY="$(openssl rand -hex 32)"; export LADD_RUN_KEY="$KEY"
ENC="$INTAKE/.enc"; install -d -m 0700 "$ENC"
declare -a ROLE NAME
i=0
for f in "${FILES[@]}"; do
  b="$(basename "$f")"
  case "$b" in *[Rr]emove*) r=remove ;; *Industry*|*Source*) r=filter ;; *) echo "cannot tell the role of $b" >&2; exit 1 ;; esac
  openssl enc -aes-256-ctr -pbkdf2 -iter 200000 -salt -pass env:LADD_RUN_KEY -in "$f" -out "$ENC/$i.bin"
  rm -f "$f"
  ROLE[$i]="$r"; NAME[$i]="$b"
  printf '  %s  role=%s  (%s bytes ciphertext)\n' "$b" "$r" "$(stat -c %s "$ENC/$i.bin")"
  i=$((i + 1))
done
N=$i

T="/dev/shm/ladd-$(date -u +%Y%m%dT%H%M%SZ)"
cleanup() {
  podman exec "$CTR" rm -rf "$T" </dev/null >/dev/null 2>&1 || true
  unset LADD_RUN_KEY KEY
  rm -rf "$ENC"
}
trap cleanup EXIT
# 2026-12-03 (operator): a load shed must PAUSE the import, never end it. The 12-02 23:37Z run waited out the load,
# the load guard shed the poller meanwhile, and the next container call failed -- so the run exited and the intake was
# crypto-erased with nothing imported. Now every container step waits for the container, restages the RAM copy from
# the ciphertext (the container's /dev/shm is lost on a restart), and runs again: every step is idempotent (stamp-only,
# add-only import, read-only check), and the pre-import snapshot is kept encrypted beside the ciphertext so a retry
# never re-takes it after the import has begun.
stage() {
  podman exec "$CTR" sh -c "umask 077; mkdir -p '$T'" </dev/null
  podman cp "$REPO_DIR/scripts/import-ladd-filter.py" "$CTR:$T/import-ladd-filter.py" </dev/null
  podman cp "$REPO_DIR/scripts/ladd_lookaside.py" "$CTR:$T/ladd_lookaside.py" </dev/null
  ARGS=(--same-week "$SAME_WEEK"); local tsv=""
  for ((k = 0; k < N; k++)); do
    dst="$T/${ROLE[$k]}-$k.txt"
    openssl enc -d -aes-256-ctr -pbkdf2 -iter 200000 -pass env:LADD_RUN_KEY -in "$ENC/$k.bin" \
      | podman exec -i "$CTR" sh -c "umask 077; cat > '$dst'"
    if [[ "${ROLE[$k]}" == remove ]]; then ARGS+=(--remove "$dst"); else ARGS+=("$dst"); fi
    # container file name -> the FAA file's date (from its name) and the FAA file name: the relist rule compares weeks
    tsv+="${ROLE[$k]}-$k.txt"$'\t'"$(grep -oE '20[0-9]{6}' <<< "${NAME[$k]}" | head -1 || true)"$'\t'"${NAME[$k]}"$'\n'
  done
  printf '%s' "$tsv" | podman exec -i "$CTR" sh -c "umask 077; cat > '$T/files.tsv'"
  if [[ -s "$ENC/before.bin" ]]; then
    openssl enc -d -aes-256-ctr -pbkdf2 -iter 200000 -pass env:LADD_RUN_KEY -in "$ENC/before.bin" \
      | podman exec -i "$CTR" sh -c "umask 077; cat > '$T/before.lst'"
  fi
}
staged() { podman exec "$CTR" test -s "$T/import-ladd-filter.py" </dev/null >/dev/null 2>&1; }
step() {   # run one container step; if the container went away, wait for it, restage, and run the step again
  local tries=0 rc
  while :; do
    wait_ctr
    staged || stage
    "$@" && return 0
    rc=$?
    if ctr_up && staged; then return "$rc"; fi      # a real failure, not a vanished container
    tries=$((tries + 1)); (( tries <= 6 )) || return "$rc"
    echo "   the container went away during this step; it runs again once the container is back ($(date -u +%H:%MZ))"
  done
}
s_stamp() { podman exec -w /app -e PYTHONPATH=/app/src "$CTR" python3 "$T/import-ladd-filter.py" --stamp-only "${ARGS[@]}" </dev/null; }
s_snapshot() {   # the list as it stands before this import (RAM only), kept encrypted in the intake for a retry
  [[ -s "$ENC/before.bin" ]] && { echo "  list before this import: snapshot already taken (restored from the encrypted copy)"; return 0; }
  podman exec -i -w /app -e PYTHONPATH=/app/src -e LADD_T="$T" "$CTR" python3 - <<'PY'
import os
from common import db
with db.conn() as c:
    rows = sorted(r["n_number"] for r in c.execute("SELECT n_number FROM faa_ladd_aircraft").fetchall())
open(os.path.join(os.environ["LADD_T"], "before.lst"), "w").write("\n".join(rows) + "\n")
print(f"  list before this import: {len(rows)} entries (snapshot in RAM for the check)")
PY
  podman exec "$CTR" cat "$T/before.lst" </dev/null \
    | openssl enc -aes-256-ctr -pbkdf2 -iter 200000 -salt -pass env:LADD_RUN_KEY -out "$ENC/before.bin.part"
  mv "$ENC/before.bin.part" "$ENC/before.bin"
}
s_import() { podman exec -w /app -e PYTHONPATH=/app/src "$CTR" python3 "$T/import-ladd-filter.py" "${ARGS[@]}" </dev/null; }
s_check() { podman exec -w /app -e PYTHONPATH=/app/src -e LADD_T="$T" -e LADD_LOOKASIDE_KEY "$CTR" python3 "$T/ladd_lookaside.py" check </dev/null; }

unstage_to_intake() {   # a preflight refusal (exit 3, nothing written): the files go back into the RAM intake
  local k
  for ((k = 0; k < N; k++)); do
    (umask 077; openssl enc -d -aes-256-ctr -pbkdf2 -iter 200000 -pass env:LADD_RUN_KEY -in "$ENC/$k.bin" -out "$INTAKE/${NAME[$k]}")
  done
  echo "   the ${N} file(s) are back in $INTAKE (RAM); nothing was imported. Fix the cause above, then run it again"
  if [[ -n "$HOME_HASHES" ]]; then echo "   (the ~/ disk copies were already shredded; the rerun reads the RAM intake)"; fi
  return 0
}

echo "== 2. Stamp-only comparison, then the import (add only; removals per the removal files; never a replace)"
echo "   same-week removal + listing: ${SAME_WEEK}"
"$REPO_DIR/scripts/relay-wait-load.sh"
set +e; step s_stamp; rc=$?; set -e
if (( rc == 3 )); then unstage_to_intake; exit 3; fi
(( rc == 0 )) || exit "$rc"
step s_snapshot
set +e; step s_import; rc=$?; set -e
if (( rc == 3 )); then unstage_to_intake; exit 3; fi
(( rc == 0 )) || exit "$rc"

echo "== 3. Look-aside check by hash: before still protected, additions protected, removals not; then the final list"
step s_check \
  || { echo "LOOK-ASIDE CHECK FAILED -- the run stops; the key dies with it (the intake is crypto-erased either way): re-supply the files from the original copy"; exit 1; }
unset LADD_LOOKASIDE_KEY

echo "== 4. Crypto-erase: destroy the key, remove the ciphertext and the container copies"
podman exec "$CTR" rm -rf "$T" </dev/null
unset LADD_RUN_KEY KEY
rm -rf "$ENC"
podman exec "$CTR" test ! -e "$T" </dev/null
leftover=("$INTAKE"/*); (( ${#leftover[@]} == 0 )) || { echo "intake not empty after the erase" >&2; exit 1; }
LEDGER_NOTE="${SUPERSEDE:+supersedes:$SUPERSEDE}" LEDGER_REASON="$REASON" \
podman exec -i -w /app -e PYTHONPATH=/app/src -e LEDGER_NOTE -e LEDGER_REASON "$CTR" python3 - <<'PY'
import json, os
from common import import_ledger
imp = [e for e in import_ledger.entries() if e.get("kind") == "ladd-import"][-1]
body = json.loads(imp["body"]) if isinstance(imp["body"], str) else imp["body"]
sources = [{k: s[k] for k in ("name", "bytes", "sha256", "role") if k in s} for s in body.get("sources", [])]
d = import_ledger.stamp("ladd-source-deleted", sources, {
    "files_deleted": len(sources), "absent_after_delete": True, "import_seq": imp["seq"],
    "method": "crypto-erase (NIST SP 800-88 Rev.1): per-run AES-256 key destroyed; plaintext only in tmpfs; ciphertext and container /dev/shm copies removed"})
print(f"ledger: ladd-source-deleted seq {d['seq']} for import seq {imp['seq']}, {len(sources)} file(s) by sha256")
sup = os.environ.get("LEDGER_NOTE", "")
if sup.startswith("supersedes:"):
    seqs = [int(x) for x in sup.split(":", 1)[1].split(",") if x.strip()]
    s = import_ledger.stamp("ladd-supersede", [], {"superseded_seqs": seqs, "superseded_by": imp["seq"],
                                                    "deletion_seq": d["seq"]}, note=os.environ.get("LEDGER_REASON") or None)
    print(f"ledger: ladd-supersede seq {s['seq']}: seqs {seqs} superseded by import seq {imp['seq']} (they stay in the chain)")
ok, _ = import_ledger.verify()
print("import ledger chain:", "intact" if ok else "BROKEN")
PY
if [[ -n "$HOME_HASHES" ]]; then
  echo "== 5. Ledger: the ~/ disk copies, then fstrim"
  out="$(DISK_HASHES="$HOME_HASHES" podman exec -i -w /app -e PYTHONPATH=/app/src -e DISK_HASHES "$CTR" python3 - <<'PY'
import os
from common import import_ledger
rows = [l.split(None, 2) for l in os.environ.get("DISK_HASHES", "").splitlines() if l.strip()]
imp = [e for e in import_ledger.entries() if e.get("kind") == "ladd-import"]
seq = imp[-1]["seq"] if imp else None
srcs = [{"name": n, "bytes": int(b), "sha256": h} for h, b, n in rows]
e = import_ledger.stamp("ladd-source-deleted", srcs, {
    "files_deleted": len(srcs), "absent_after_delete": True, "import_seq": seq,
    "location": "operator home directory (btrfs on NVMe)",
    "method": "copied to the tmpfs intake, verified byte-equal, then shred -u on btrfs (best-effort; copy-on-write) followed by fstrim"})
print(f"ledger: ladd-source-deleted seq {e['seq']} for {len(srcs)} home-directory copy(ies), import seq {seq}")
PY
)"
  echo "   $out"
  [[ "$out" == "ledger: ladd-source-deleted seq "* ]] || { echo "!! the ledger entry for the ~/ copies was NOT written (they are already shredded)" >&2; exit 1; }
  "$REPO_DIR/scripts/relay-wait-load.sh"
  sudo fstrim -av </dev/null || true
fi
# 2026-12-22: a run that gets here clears the intake watcher's hold (scripts/ladd-intake-watch.sh), whoever started it
rm -f "${LADD_INTAKE_HOLD:-$HOME/.local/state/ctdc/ladd-intake.hold}"
echo "-- LADD_* left in ~: $(find "$HOME" -maxdepth 1 -name 'LADD_*' | wc -l); intake: $(ls -A "$INTAKE" 2>/dev/null | wc -l) file(s)"
echo "import-ladd.sh complete -- delete the phone copies yourself"
