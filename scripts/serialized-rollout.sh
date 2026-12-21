#!/bin/bash
# serialized-rollout.sh -- EVERY container, one at a time (operator directive
# 2026-09-06: "Build + restart one at a time and annotate the spike on
# launch ... EVERY container even externals (including a update check on
# those)"). First live run 2026-09-06 15:41-16:30 EDT: 31/31 active, peak
# load 9.61 for the entire stack (the same stack restarted flat that
# morning peaked 40.28 and tripped LOCKDOWN). This discipline is to become
# the boot (stack-boot-ctl.sh) and LOCKDOWN-recovery bring-up -- work-order
# item 1. ASCII only.
#
# Usage: bash scripts/serialized-rollout.sh 2>&1 | tee ~/rollout-$(date +%H%M).log
#   RESTART_EXTERNALS=0  restart third-party containers only if their image changed
#
# One at a time: local images rebuilt from their repo,
# external images pulled (update check -- prints whether the digest
# changed), then the unit restarted, load sampled every 10 s through the
# launch window, spike annotated. Nothing starts until the previous
# window closes. Third-party containers are restarted only if their image
# changed OR RESTART_EXTERNALS=1 (default: 1 -- "every container").
set -u
RESTART_EXTERNALS=${RESTART_EXTERNALS:-1}
# 2026-10-04 (stack-refresh standing practice): comma-separated units to
# skip entirely this run, e.g. SKIP_UNITS=nextcloud-app when the wrapper
# detected a Nextcloud MAJOR-version jump upstream (09-03 incident).
SKIP_UNITS=${SKIP_UNITS:-}
# 2026-10-04 duel H2: when stack-refresh.sh hands off it has ALREADY pulled,
# built, gated and promoted the images. FROM_REFRESH=1 = restart only: no
# build, no pull, no tag -- so the deployed image IS the gated image and the
# :previous rollback tag stack-refresh set is not overwritten.
FROM_REFRESH=${FROM_REFRESH:-0}
# 2026-10-12: one heavy job at a time -- a rollout waits for a running backup / restore test (and
# vice versa) instead of stacking load on it; inside stack-refresh's turn it does not re-take it.
source "$(dirname "${BASH_SOURCE[0]}")/lib/heavy_lock.sh"
heavy_lock_acquire "full-load rollout" 7200 || { echo "rollout: heavy-work turn still taken after 2 h -- not starting" >&2; exit 1; }
# Postgres rows (corporatetraveldc-pgsql, nextcloud-db) change only through
# scripts/safe-pg-image-update.sh's canary path; they are skipped entirely
# unless the operator says the canary has been done (duel H2: today's manual
# rollouts pulled postgres:16-alpine at 14:29/14:31 and restarted both DBs).
PG_CANARY_DONE=${PG_CANARY_DONE:-0}
# Wall-clock deadline (epoch) from stack-refresh: rows not reached by then are
# HELD FOR REVIEW, NO RESTART and written to ROLLOUT_HELD_FILE ("unit reason").
ROLLOUT_DEADLINE=${ROLLOUT_DEADLINE:-0}
ROLLOUT_HELD_FILE=${ROLLOUT_HELD_FILE:-}
BUILT_IDS=/var/lib/corporatetraveldc/reports/stack-refresh-built-ids.json
# 2026-10-22 (operator): build output used to go to /dev/null, so a failed build (2026-10-21: an
# expired apt snapshot pin) left nothing to read. Every local build now keeps its log here.
BUILD_LOG_DIR=${ROLLOUT_BUILD_LOG_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/corporatetraveldc/rollout-builds}
# 2026-10-04 09:35 ET: this script rebuilds local images FROM THE WORKING TREE
# with no gate of its own. A sanity run overlapped two agents editing src/ and
# only timing kept a half-edited db.py out of the ingest image. Refuse a dirty
# tree unless the operator says so (ALLOW_DIRTY=1) -- images must come from a
# signed tree (see feedback: sign before build).
if [[ "${ALLOW_DIRTY:-0}" != 1 ]] && [[ -n "$(git -C "$(dirname "${BASH_SOURCE[0]}")/.." status --porcelain 2>/dev/null)" ]]; then
  echo "serialized-rollout: working tree is DIRTY -- refusing to build images from unsigned files (ALLOW_DIRTY=1 to override)" >&2
  exit 3
fi
# 2026-11-18 (operator): an expired Debian snapshot pin stopped the rollout at ingest-notam with every
# later unit not restarted. Refuse to start building when the pin has expired or expires within 2 h;
# apt-snapshot-guard prints the relay it has prepared. Network trouble only warns (exit 0).
if [[ "${FROM_REFRESH}" != 1 && "${ALLOW_EXPIRED_SNAPSHOT:-0}" != 1 ]]; then
  python3 "$(dirname "${BASH_SOURCE[0]}")/build/apt-snapshot-guard.py" --check-rollout </dev/null
  if [[ $? -eq 2 ]]; then exit 4; fi
fi
REPO=/opt/corporatetraveldc/private/ctdi-dispatch-internal
# 2026-12-02 (operator): the website is its own repo and builds its own contact-API image; no row here.
D=$(date -u +%Y-%m-%dT%H:%M:%SZ)
# 2026-10-08 (review 06): build for the host's own platform (see stack-refresh.sh).
BUILD_PLATFORM="linux/$(podman info --format '{{.Host.Arch}}')"
load() { cut -d' ' -f1 /proc/loadavg; }
source "$(dirname "${BASH_SOURCE[0]}")/lib/load_gate.sh"
load_gate_init
guard() { journalctl --user -u corporatetraveldc-thermal-ingest-guard -n 8 --no-pager -o cat 2>/dev/null | grep -oE 'load1=[0-9.]+ tier=[0-9]' | tail -1; }
digest() { podman image inspect --format '{{.Digest}}' "$1" 2>/dev/null; }
imgid_full() { podman image inspect --format '{{.Id}}' "$1" 2>/dev/null; }
held() {  # held <unit> <reason>
  echo "################ $1  HELD FOR REVIEW, NO RESTART ($2) ################"; echo
  [[ -n "$ROLLOUT_HELD_FILE" ]] && printf '%s %s\n' "$1" "$2" >>"$ROLLOUT_HELD_FILE"
}
past_deadline() { (( ROLLOUT_DEADLINE > 0 && $(date +%s) >= ROLLOUT_DEADLINE )); }
record_built() {  # record_built <image> <full-id> -- run-manifest the stack-refresh audit trusts
  mkdir -p "$(dirname "$BUILT_IDS")"
  python3 - "$BUILT_IDS" "$1" "$2" <<'PYEOF'
import json, sys, time
path, image, iid = sys.argv[1:4]
try: d = json.load(open(path))
except Exception: d = []
d.append({"id": iid, "image": image, "ts": int(time.time()), "by": "serialized-rollout"})
json.dump(d[-200:], open(path, "w"), indent=1)
PYEOF
}
SUMMARY=()

# unit | kind | image | build-dir | containerfile | window-seconds
# kind: local (build) / ext (pull) / build (build only, no unit to restart)
# 2026-10-22 (operator): kind "build" is for an image with no long-running unit (docgen is a
# one-shot tooling image run on demand by second_brain.doc_generation, no quadlet). It is
# rebuilt (log + provenance receipt) like a local row and then skipped: there is nothing to
# restart. Its first field is "image:<name>", not a unit name, so stack-refresh.sh's unit
# greps (rollout_rows matches only local|ext; the weekly all_units grep wants [a-z0-9-]+|)
# never treat it as a unit to restart, hold or post-check.
ROLLOUT=(
  # --- SWIM ingest feeds, lightest first (ingest-feed-ctl.sh LIGHT_ORDER), core last
  "corporatetraveldc-ingest-notam|local|localhost/corporatetraveldc-ingest:latest|$REPO|Containerfile.ingest|60"
  "corporatetraveldc-ingest-itws|local|localhost/corporatetraveldc-ingest:latest|$REPO|Containerfile.ingest|60"
  "corporatetraveldc-ingest-tbfm|local|localhost/corporatetraveldc-ingest:latest|$REPO|Containerfile.ingest|60"
  "corporatetraveldc-ingest-tfms|local|localhost/corporatetraveldc-ingest:latest|$REPO|Containerfile.ingest|60"
  "corporatetraveldc-ingest-stdds|local|localhost/corporatetraveldc-ingest:latest|$REPO|Containerfile.ingest|60"
  "corporatetraveldc-ingest-fdps|local|localhost/corporatetraveldc-ingest:latest|$REPO|Containerfile.ingest|90"
  # 2026-11-18: TFDM (TTP); inactive (exited 0, "not configured") until its credentials exist
  "corporatetraveldc-ingest-tfdm|local|localhost/corporatetraveldc-ingest:latest|$REPO|Containerfile.ingest|60"
  "corporatetraveldc-ingest-core|local|localhost/corporatetraveldc-ingest:latest|$REPO|Containerfile.ingest|90"
  # --- app tier
  "corporatetraveldc-poller|local|localhost/corporatetraveldc-poller:latest|$REPO|Containerfile.poller|180"
  # 2026-10-04: runs the poller image but was never in this list -- the first
  # stack-refresh audit caught it two poller rebuilds stale.
  "corporatetraveldc-execstandard-verifier|local|localhost/corporatetraveldc-poller:latest|/opt/corporatetraveldc/private/ctdi-dispatch-internal|Containerfile.poller|60"
  "corporatetraveldc-pusher|local|localhost/corporatetraveldc-pusher:latest|$REPO|Containerfile.pusher|60"
  "corporatetraveldc-web|local|localhost/corporatetraveldc-web:latest|$REPO|Containerfile.web|90"
  "corporatetraveldc-runner|local|localhost/corporatetraveldc-runner:latest|$REPO|Containerfile.runner|90"
  # 2026-12-10: runner-demo, demo-api and demo (recorder) retired with the standing demo stack
  # (operator: demo off by default; specs in .config/containers/systemd/retired-20261210/).
  "amtrak-tracker|local|localhost/corporatetraveldc-amtrak-tracker:latest|$REPO|Containerfile.amtrak-tracker|60"
  "corporatetraveldc-acars-watcher|local|localhost/corporatetraveldc-acars-watcher:latest|$REPO/src/acars_watcher|Containerfile|60"
  # 2026-12-21 (operator: every image on Debian 13 trixie): RSS-Bridge is built here from its pinned upstream commit
  # (the upstream image runs bookworm); it was an ext row pulling docker.io/rssbridge/rss-bridge:latest.
  "rss-bridge|local|localhost/corporatetraveldc-rss-bridge:latest|$REPO|Containerfile.rss-bridge|30"
  # --- build-only images (no unit)
  "image:corporatetraveldc-docgen|build|localhost/corporatetraveldc-docgen:latest|$REPO|Containerfile.docgen|0"
  # --- externals: pull = update check
  "corporatetraveldc-pgsql|ext|docker.io/library/postgres:16-alpine|||60"
  # 2026-12-10: corporatetraveldc-pgsql-demo (the public-demo instance, 2026-10-16) retired with the
  # standing demo stack; a one-off demo stands it up by hand (scripts/retired-20261210/README.md).
  "nextcloud-db|ext|docker.io/library/postgres:16-alpine|||60"
  "nextcloud-app|ext|docker.io/library/nextcloud:stable-apache|||120"
  "ntfy|ext|docker.io/binwiederhier/ntfy:v2.25.0|||30"
  "openwebui|ext|ghcr.io/open-webui/open-webui:main|||120"
  "corporatetraveldc-protonbridge|ext|docker.io/schklom/protonmail-bridge:latest-arm64|||60"
  "corporatetraveldc-ultrafeeder|ext|ghcr.io/sdr-enthusiasts/docker-adsb-ultrafeeder:latest|||90"
  "corporatetraveldc-piaware|ext|ghcr.io/sdr-enthusiasts/docker-piaware:latest|||60"
  "corporatetraveldc-fr24feed|ext|ghcr.io/sdr-enthusiasts/docker-flightradar24:latest|||60"
  "corporatetraveldc-planefinder|ext|ghcr.io/sdr-enthusiasts/docker-planefinder:latest|||60"
  "corporatetraveldc-opensky|ext|ghcr.io/sdr-enthusiasts/docker-opensky-network:latest|||30"
  "corporatetraveldc-airnavradar|ext|ghcr.io/sdr-enthusiasts/docker-airnavradar:latest|||60"
  "corporatetraveldc-dumpvdl2|ext|ghcr.io/sdr-enthusiasts/docker-dumpvdl2:latest|||60"
  "corporatetraveldc-acarsrouter|ext|ghcr.io/sdr-enthusiasts/acars_router:latest|||60"
  "corporatetraveldc-acarshub|ext|ghcr.io/sdr-enthusiasts/docker-acarshub:latest|||90"
  # 2026-10-04: the two password-gated static demo sites (tracked this morning; the
  # first restart-everything run left them behind because they were not listed)
)

built_dirs=""   # build each local image once (7 ingest instances share one)
for row in "${ROLLOUT[@]}"; do
  IFS='|' read -r unit kind image bdir cfile win <<<"$row"
  if [[ ",$SKIP_UNITS," == *",$unit,"* ]]; then echo "################ $unit  HELD FOR REVIEW, NO RESTART (SKIP_UNITS) ################"; echo; continue; fi
  if [[ $image == docker.io/library/postgres:* && $PG_CANARY_DONE != 1 ]]; then
    echo "################ $unit  SKIPPED: postgres changes only via safe-pg-image-update.sh (PG_CANARY_DONE=1 to include) ################"; echo; continue
  fi
  if past_deadline; then held "$unit" "deadline"; continue; fi
  echo "################ $unit  ($kind: $image) ################"
  base=$(load); echo "$(date +%T)  baseline load $base  ($(guard))"
  changed=yes
  if [[ $FROM_REFRESH == 1 && $kind == build ]]; then
    echo "$(date +%T)  FROM_REFRESH: build-only row, no unit to restart -- nothing to do"; echo; continue
  elif [[ $FROM_REFRESH == 1 ]]; then
    echo "$(date +%T)  FROM_REFRESH: restart only (image already pulled/built, gated and promoted by stack-refresh)"
  elif [[ $kind == local || $kind == build ]]; then
    key="$bdir/$cfile"
    if [[ " $built_dirs " == *" $key "* ]]; then
      echo "$(date +%T)  image already rebuilt this run"
    elif [[ ! -f $bdir/$cfile ]]; then
      echo "$(date +%T)  NO BUILD CONTEXT at $bdir/$cfile -- restart only"
    else
      echo "$(date +%T)  build $image from $bdir/$cfile"
      # 2026-10-03 operator rule: keep a ready-to-go rollback for 24h
      # (scheduled-podman-prune honours the window). duel H2: :previous is
      # re-pointed only on a REAL change, at the OLD image id, after the build.
      old_id=$(imgid_full "$image")
      mkdir -p "$BUILD_LOG_DIR"
      blog="$BUILD_LOG_DIR/$(basename "${image%:*}")-$(date -u +%Y%m%dT%H%M%SZ).log"
      echo "$(date +%T)  build log $blog"
      if ( cd "$bdir" && podman build --platform "$BUILD_PLATFORM" -f "$cfile" -t "$image" --label build-date=$D --label "service=$(basename "${image%:*}" | sed 's/^corporatetraveldc-//')" . >"$blog" 2>&1 </dev/null ); then
        new_id=$(imgid_full "$image")
        if [[ -n "$old_id" && "$old_id" != "$new_id" ]]; then podman tag "$old_id" "${image%:*}:previous" 2>/dev/null || true; fi
        record_built "$image" "$new_id"
        # 2026-10-07 (review 05): SBOM + provenance receipt for what was just built.
        if ! "$REPO/scripts/build/provenance.py" record --image "$image" --name "$image" --containerfile "$bdir/$cfile" --context "$bdir"; then
          echo "$(date +%T)  PROVENANCE RECORD FAILED for $image -- stopping here"; exit 1
        fi
        built_dirs="$built_dirs $key"; echo "$(date +%T)  build ok, load $(load)"
      else
        # 2026-10-22 (operator): never swallowed -- show the log, mark the row held (written to
        # ROLLOUT_HELD_FILE too), and stop: nothing is restarted on the old image after this.
        echo "$(date +%T)  BUILD FAILED for $image -- log $blog (last 20 lines):"
        tail -n 20 "$blog" | sed 's/^/    | /'
        held "$unit" "build-failed"
        echo "$(date +%T)  stopping the rollout here: $unit and every later row NOT restarted"; exit 1
      fi
    fi
    if [[ $kind == build ]]; then
      echo "$(date +%T)  build-only row: image rebuilt, no unit to restart"; SUMMARY+=("$unit: image rebuilt (build-only, no unit)"); echo; continue
    fi
  else
    before=$(digest "$image"); before_id=$(imgid_full "$image")
    echo "$(date +%T)  pull $image (update check)"
    podman pull -q "$image" >/dev/null 2>&1 || echo "$(date +%T)  pull FAILED (offline/registry?) -- keeping local image"
    after=$(digest "$image")
    if [[ $before == "$after" ]]; then changed=no; echo "$(date +%T)  image unchanged ($after)"
    else
      echo "$(date +%T)  IMAGE UPDATED: ${before:7:12} -> ${after:7:12}"
      # duel H2: :previous only on a real change, pointed at the OLD image id
      [[ -n "$before_id" ]] && podman tag "$before_id" "${image%:*}:previous" 2>/dev/null || true
    fi
    # 2026-10-04: a container still running an OLDER image than the tag (a
    # previous pull that never got its restart) counts as changed too.
    running_id=$(podman inspect "$unit" --format '{{.Image}}' 2>/dev/null | cut -c1-12); [[ -z "$running_id" ]] && running_id=$(podman inspect "systemd-$unit" --format '{{.Image}}' 2>/dev/null | cut -c1-12)
    tag_id=$(podman image inspect "$image" --format '{{.Id}}' 2>/dev/null | cut -c1-12)
    if [[ $changed == no && -n "$running_id" && -n "$tag_id" && "$running_id" != "$tag_id" ]]; then changed=yes; echo "$(date +%T)  running ${running_id} != tag ${tag_id} -- restart pending from an earlier pull"; fi
    if [[ $changed == no && $RESTART_EXTERNALS != 1 ]]; then echo "$(date +%T)  skip restart (unchanged)"; echo; continue; fi
  fi
  # 2026-10-07 (review 05) deploy binding: the image this unit is about to start must be
  # the one provenance was recorded for. FAILED (the tag now points at an image with no
  # receipt although the name has receipts) holds the unit; a name never recorded
  # (pre-provenance) is reported UNVERIFIED and proceeds.
  if [[ $kind == local ]] && ! "$REPO/scripts/build/provenance.py" check-deploy --image "$image"; then
    held "$unit" "provenance-mismatch"; continue
  fi
  # never start the next unit on top of a spike we are still riding (but the
  # deadline wins: a unit not started by then is held, not started late)
  # 2026-10-13: relative to the start load and bounded (scripts/lib/load_gate.sh); was a fixed
  # `load >= 15` loop with no limit that held an unchanged image 45 min at resting load.
  gate_rc=0; load_gate_wait || gate_rc=$?
  if (( gate_rc == 2 )); then held "$unit" "deadline-while-holding-for-load"; continue; fi
  # 2026-10-06: never restart a unit onto an image that does not exist -- a
  # restart cannot be undone and the unit comes back failed (the 18:47Z outage).
  if ! podman image exists "$image"; then
    echo "$(date +%T)  IMAGE MISSING ($image) -- NOT restarting $unit, stopping the rollout"
    held "$unit" "image-missing"; exit 1
  fi
  echo "$(date +%T)  restart $unit.service"
  t0=$(date +%s)
  systemctl --user restart "$unit.service"
  peak=0; peak_at=0
  for ((s=0; s<win; s+=10)); do
    sleep 10
    l=$(load); st=$(systemctl --user is-active "$unit.service")
    printf '%s  +%3ds  load %-6s %s\n' "$(date +%T)" $((s+10)) "$l" "$st"
    if awk "BEGIN{exit !($l > $peak)}"; then peak=$l; peak_at=$((s+10)); fi
  done
  st=$(systemctl --user is-active "$unit.service")
  line="$unit: baseline $base -> peak $peak at +${peak_at}s -> end $(load)  [$st] $( [[ $kind == ext ]] && echo "image:$changed" )"
  echo "$(date +%T)  >>> $line  ($(guard))"; SUMMARY+=("$line")
  if [[ $unit == corporatetraveldc-poller ]]; then
    echo "--- poller start-up lines:"
    journalctl --user -u corporatetraveldc-poller.service --since "@$t0" --no-pager -o cat | grep -iE 'hold-?off|stagger|not_before|coalesc|llama|Traceback|Error' | head -10
  fi
  echo
done

# 2026-12-12 (operator hard rule): a FULL rollout (the Debian snapshot repin runs one) also rebuilds and re-pulls every
# image no row above covers -- disabled, on-demand and isolated stacks -- images only, no unit touched.
if [[ -z "$SKIP_UNITS" && $FROM_REFRESH != 1 ]]; then
  echo "################ images outside the rollout rows (disabled / on-demand / isolated) ################"
  if ! "$REPO/scripts/build/refresh-dormant-images.sh"; then
    SUMMARY+=("images outside the rollout rows: FAILED (see above)")
    echo "################ summary ################"; printf '%s\n' "${SUMMARY[@]}"; exit 1
  fi
  SUMMARY+=("images outside the rollout rows: rebuilt and re-pulled")
  # 2026-12-15 (operator): every container defined in the OTHER local repositories too (discovered, never listed);
  # a running one is restarted on its new image. Postgres is the repin's canary step, not this one.
  echo "################ containers defined in the other local repositories ################"
  if "$REPO/scripts/build/refresh-repo-containers.sh"; then
    SUMMARY+=("other repositories' containers: rebuilt, re-pulled, restarted where running")
  else
    SUMMARY+=("other repositories' containers: FAILED (see above)")
    echo "################ summary ################"; printf '%s\n' "${SUMMARY[@]}"; exit 1
  fi
fi

echo "################ summary ################"
printf '%s\n' "${SUMMARY[@]}"
echo
systemctl --user list-units 'corporatetraveldc-*.service' 'nextcloud-*.service' 'ntfy.service' 'rss-bridge.service' 'openwebui.service' 'amtrak-tracker.service' 'csexec-contact.service' --state=failed --no-legend
curl -s -o /dev/null -w 'anon research %{http_code}\n' 'http://127.0.0.1:8000/api/v1/board?thread=research'
# 2026-09-20: was a bare `sudo grep` -- prompted for a password every run
# (no matching NOPASSWD grant) and silently degraded to an unauthenticated
# request instead of actually testing keyed auth. Reading a secret is more
# sensitive than the ollama.service/dnf grants this gate already covers,
# so it goes through the same request-and-approve flow rather than a
# static passwordless sudoers line -- see scripts/sudo-approval-gate.sh.
# FROM_REFRESH (unattended stack-refresh) never raises an approval request
# Both delivery channels are part of a successful deployment, including unattended refresh.
if ! "$REPO/scripts/agent-pamphlet-refresh.sh"; then
  echo "pamphlet delivery failed; deployment acceptance incomplete" >&2
  exit 1
fi
if [[ $FROM_REFRESH == 1 ]]; then echo "$(date +%T)  final load $(load)  ($(guard))"; exit 0; fi
# 2026-10-05: no approval at all -- this script runs as the operator, who OWNS
# dispatch-secrets.env (0600), so `sudo` was never needed; the gate turned a
# health check into a 10-minute phone prompt that expires whenever the
# operator is mobile (07:35 today: expired, keyed check read 403). Read it
# directly, never echo it, hand it to curl on a private fd.
BOARD_KEY_VAL=$(grep -m1 '^BOARD_KEY=' /etc/corporatetraveldc/dispatch-secrets.env 2>/dev/null | cut -d= -f2- || true)
curl -s -o /dev/null -w 'keyed research %{http_code}\n' -H @<(printf 'X-Board-Key: %s\n' "${BOARD_KEY_VAL}") 'http://127.0.0.1:8000/api/v1/board?thread=research'
journalctl --user -u corporatetraveldc-thermal-ingest-guard --since "@$(( $(date +%s) - 3600 ))" --no-pager -o cat | grep -E 'DORMANT|LOCKDOWN|shed:|SHED' | tail -3
echo "$(date +%T)  final load $(load)  ($(guard))"
