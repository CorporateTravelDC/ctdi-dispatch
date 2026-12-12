#!/usr/bin/env bash
# scripts/build/refresh-dormant-images.sh -- rebuild / re-pull every container image the serialized rollout does not
# already cover: disabled, on-demand and isolated stacks (office skeletons, EMCOMM radio). IMAGES ONLY.
#
# Operator hard rule (2026-12-12): every Debian snapshot repin rebuilds every container image, internally built and
# externally sourced, disabled ones included, so no image is more than ~1 week behind on its dependencies.
# Called by scripts/serialized-rollout.sh at the end of every FULL rollout (the repin relay runs one).
#
# Never starts, stops, restarts or enables a unit: those stacks stay isolated from the stack scripts on purpose
# (tests/scripts/test_office_skeletons.py, tests/scripts/test_emcomm_radio.py). Coverage is discovered, not listed:
#   local  -- every non-retired quadlet Image=localhost/<name>:<tag> no rollout row builds; built from the
#             Containerfile whose suffix matches <name> without its ctdc-/corporatetraveldc- prefix
#             (Containerfile.<x> or Containerfile.<group>-<x>); none or several -> failure, never a guess.
#   remote -- every non-retired quadlet Image= from a registry no rollout row pulls; `podman pull`. A digest-pinned
#             (@sha256) ref cannot change on pull; it moves only when its pin is bumped (reported as such).
# Exit 1 if anything failed to build or pull.  --list prints the plan and changes nothing.
set -uo pipefail
REPO="${REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
cd "$REPO" || exit 1
LIST=0; [[ "${1:-}" == --list ]] && LIST=1
QDIR=.config/containers/systemd
BUILD_LOG_DIR=${ROLLOUT_BUILD_LOG_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/corporatetraveldc/rollout-builds}
covered="$(grep -E '^  "[^"]+"' scripts/serialized-rollout.sh | cut -d'|' -f3 | sort -u)"
mapfile -t imgs < <(find "$QDIR" -name '*.container' -not -path '*retired*' -print0 | xargs -0 grep -hm1 -E '^Image=' \
                    | sed 's/^Image=//' | sort -u)
D=$(date -u +%Y-%m-%dT%H:%M:%SZ); fail=0; built=0; pulled=0
plat="linux/$(podman info --format '{{.Host.Arch}}' 2>/dev/null || uname -m)"
for img in "${imgs[@]}"; do
  grep -qxF -- "$img" <<<"$covered" && continue
  if [[ "$img" == localhost/* ]]; then
    name="${img#localhost/}"; name="${name%%:*}"; short="${name#corporatetraveldc-}"; short="${short#ctdc-}"
    mapfile -t cf < <(find . -path ./node_modules -prune -o -type f \( -name "Containerfile.${short}" -o -name "Containerfile.*-${short}" \) \
                      -not -path '*retired*' -print | sed 's#^\./##')
    if (( ${#cf[@]} != 1 )); then echo "!! $img: ${#cf[@]} matching Containerfiles (${cf[*]:-none}); not built"; fail=1; continue; fi
    if (( LIST )); then echo "build $img  <- ${cf[0]}"; continue; fi
    mkdir -p "$BUILD_LOG_DIR"; blog="$BUILD_LOG_DIR/${name}-$(date -u +%Y%m%dT%H%M%SZ).log"
    echo "$(date +%T)  build $img from ${cf[0]}  (log $blog)"
    if nice -n 15 podman build --platform "$plat" -f "${cf[0]}" -t "$img" --label build-date="$D" \
         --label "service=${short}" . >"$blog" 2>&1 </dev/null; then
      "$REPO/scripts/build/provenance.py" record --image "$img" --name "$img" --containerfile "${cf[0]}" --context . \
        || { echo "!! $img: provenance record failed"; fail=1; continue; }
      built=$((built + 1)); echo "$(date +%T)  build ok: $img"
    else
      echo "!! BUILD FAILED for $img (last 15 lines):"; tail -n 15 "$blog" | sed 's/^/    | /'; fail=1
    fi
  else
    pin=""; [[ "$img" == *@sha256:* ]] && pin=" (digest-pinned: unchanged until its pin is bumped)"
    if (( LIST )); then echo "pull  $img$pin"; continue; fi
    before=$(podman image inspect --format '{{.Id}}' "$img" 2>/dev/null || true)
    if podman pull -q "$img" >/dev/null 2>&1 </dev/null; then
      after=$(podman image inspect --format '{{.Id}}' "$img" 2>/dev/null || true)
      pulled=$((pulled + 1))
      if [[ -n "$before" && "$before" != "$after" ]]; then echo "$(date +%T)  pull: $img UPDATED"; else echo "$(date +%T)  pull: $img current$pin"; fi
    else
      echo "!! PULL FAILED for $img"; fail=1
    fi
  fi
done
(( LIST )) || echo "dormant images: $built built, $pulled pulled$([[ $fail == 1 ]] && echo ', FAILURES above')"
exit "$fail"
