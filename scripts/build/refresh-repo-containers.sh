#!/usr/bin/env bash
# scripts/build/refresh-repo-containers.sh -- every container defined in the OTHER local repositories, rebuilt or
# re-pulled on every full rollout (the Debian snapshot repin runs one). Operator 2026-12-15: "a repin checks ALL local
# repos for defined containers and fires a rebuild / refresh of each".
#
# WHY: on 2026-12-04 the website files moved to their own repository and the contact API's rollout row went with them;
# no rollout rebuilt csexec-contact after 11-20 (25 days on 12-15) while the 12-12 repin reported "every image". Rows
# are a list someone has to keep; this discovers instead.
#
#   repositories  every git checkout under $REPOS_DIR (default /opt/corporatetraveldc/private) except this one. A
#                 worktree (its .git is a file, e.g. the October ctdi-dispatch-internal-* worktrees) is never scanned,
#                 so an older copy of a quadlet is never built.
#   containers    every non-retired *.container in a repository, by its Image= line; one entry per image.
#   covered       an image this repository's rollout rows or dormant-image refresh already build or pull is skipped
#                 (the execstandard verifier runs the poller image); Postgres images are the canary's
#                 (scripts/build/repin-pg-canary.sh), never pulled here.
#   local image   built only from a repository whose signed manifest verifies (sign -> build -> restart; an unsigned or
#                 modified tree is a failure, not a guess), from the Containerfile beside the quadlet that names the
#                 image, else Containerfile.<name> in that repository; none or several -> failure. Provenance recorded.
#   remote image  podman pull. A digest-pinned (@sha256) ref cannot move on pull: skopeo reads the tag's current
#                 upstream digest and the run reports "pin is behind" (bumping a pin is a signed change).
#   running unit  restarted after its image changed (built, or pulled to a new id), then waited on until active.
#   2026-12-20    a local image whose Containerfile declares ARG APT_SNAPSHOT is built with THIS repository's current
#                 pin (--build-arg APT_SNAPSHOT=..., read from Containerfile.web). Its own default is only a fallback
#                 for a hand build: without the platform pin a repin rebuilt it from the build cache on an old (and
#                 after ~7 days expired) snapshot (es-newsletter, csexec-contact). A Postgres image must have a row
#                 in scripts/build/repin-pg-canary.sh (by its ContainerName), else the scan fails: no repin would ever
#                 refresh it. A digest-pinned Postgres image is also pin-checked here (the canary tests the pin).
#
# Exit 1 if anything failed to verify, build, pull or restart.  --list prints the plan and changes nothing.
set -uo pipefail
REPO="${REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
REPOS_DIR="${REPOS_DIR:-/opt/corporatetraveldc/private}"
LIST=0; [[ "${1:-}" == --list ]] && LIST=1
BUILD_LOG_DIR=${ROLLOUT_BUILD_LOG_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/corporatetraveldc/rollout-builds}
g() { git -c safe.directory='*' -C "$1" "${@:2}"; }

covered="$( { grep -E '^  "[^"]+"' "$REPO/scripts/serialized-rollout.sh" | cut -d'|' -f3
              find "$REPO/.config/containers/systemd" -name '*.container' -not -path '*retired*' -print0 \
                | xargs -0 grep -hm1 -E '^Image=' | sed 's/^Image=//'; } | sort -u)"
self_real="$(realpath "$REPO")"
# the platform's current Debian snapshot pin (the repin moves it in this repository's Containerfiles first)
APT_PIN="$(sed -n 's/^ARG APT_SNAPSHOT=\([0-9]\{8\}T[0-9]\{6\}Z\)$/\1/p' "$REPO/Containerfile.web" 2>/dev/null | head -n 1)"
CANARY_ROWS="$REPO/scripts/build/repin-pg-canary.sh"

repos=()
for d in "$REPOS_DIR"/*/; do
  d="${d%/}"
  [[ -d "$d/.git" ]] || continue                                      # a worktree has a .git FILE: never scanned
  [[ "$(realpath "$d")" == "$self_real" ]] && continue                # this repository: its own rollout covers it
  repos+=("$d")
done

fail=0; built=0; pulled=0; restarted=0; behind=0
check_pin() {   # a digest-pinned image: is the pin still what its tag serves upstream? (report only)
  # A pin may be the tag's index digest or one platform's manifest inside that index (12-15: four of five pins that a
  # plain digest compare called "behind" were the arm64 entry of the CURRENT index); either one is current.
  local img="$1" ref pin raw
  ref="${img%@sha256:*}"; pin="sha256:${img##*@sha256:}"
  raw="$(skopeo inspect --raw "docker://$ref" 2>/dev/null </dev/null || true)"
  if [[ -z "$raw" ]]; then echo "!! $ref: upstream manifest unreadable; pin not checked"; fail=1
  elif [[ "sha256:$(printf '%s' "$raw" | sha256sum | cut -d' ' -f1)" == "$pin" ]] || grep -qF -- "\"$pin\"" <<<"$raw"; then
    echo "   $ref: pin is current upstream"
  else
    echo "   PIN BEHIND: $ref is pinned to ${pin:7:12}, no longer what the tag serves (a signed pin bump refreshes it)"
    behind=$((behind + 1))
  fi
}
for r in "${repos[@]}"; do
  mapfile -t quads < <(find "$r" -path "$r/.git" -prune -o -name '*.container' -not -path '*retired*' -print | sort)
  (( ${#quads[@]} )) || continue
  echo "== $(basename "$r") ($(g "$r" log -1 --format=%h 2>/dev/null))"
  declare -A seen=()
  for q in "${quads[@]}"; do
    img="$(grep -m1 -E '^Image=' "$q" | sed 's/^Image=//')"
    [[ -n "$img" && -z "${seen[$img]:-}" ]] || continue
    seen[$img]=1
    unit="$(basename "$q" .container).service"
    if [[ "$img" == */postgres:* || "$img" == postgres:* ]]; then
      ctr="$(sed -n 's/^ContainerName=//p' "$q" | head -n 1)"; ctr="${ctr:-systemd-$(basename "$q" .container)}"
      if [[ -f "$CANARY_ROWS" ]] && ! grep -qE "^  \"[a-z0-9_-]+\|${ctr}\|" "$CANARY_ROWS"; then
        echo "!! $img ($ctr): no row in scripts/build/repin-pg-canary.sh, so no repin would refresh it"; fail=1; continue
      fi
      echo "   $img: Postgres, refreshed by the canary"
      if [[ "$img" == *@sha256:* ]] && (( ! LIST )); then check_pin "$img"; fi
      continue
    fi
    if grep -qxF -- "$img" <<<"$covered"; then echo "   $img: covered by this repository's rollout"; continue; fi
    active=0; [[ "$(systemctl --user is-active "$unit" </dev/null 2>/dev/null)" == active ]] && active=1
    changed=0
    if [[ "$img" == localhost/* ]]; then
      name="${img#localhost/}"; name="${name%%:*}"
      # the Containerfile beside ANY quadlet in this repository that names the image (a repo may keep a deployable copy
      # of the quadlet under .config/ and the source copy beside its Containerfile)
      cf=()
      for q2 in "${quads[@]}"; do
        [[ "$(grep -m1 -E '^Image=' "$q2" | sed 's/^Image=//')" == "$img" && -f "$(dirname "$q2")/Containerfile" ]] \
          && cf+=("$(dirname "$q2")/Containerfile")
      done
      mapfile -t cf < <(printf '%s\n' "${cf[@]}" | sed '/^$/d' | sort -u)
      if (( ${#cf[@]} == 0 )); then
        mapfile -t cf < <(find "$r" -path "$r/.git" -prune -o -type f -name "Containerfile.${name}" -not -path '*retired*' -print)
      fi
      if (( ${#cf[@]} != 1 )); then echo "!! $img: ${#cf[@]} matching Containerfiles (${cf[*]:-none}); not built"; fail=1; continue; fi
      bargs=()
      if grep -qE '^ARG APT_SNAPSHOT=' "${cf[0]}"; then
        if [[ -z "$APT_PIN" ]]; then echo "!! $img: no APT_SNAPSHOT pin in $REPO/Containerfile.web; not built on a stale snapshot"; fail=1; continue; fi
        bargs=(--build-arg "APT_SNAPSHOT=$APT_PIN")
      fi
      if (( LIST )); then echo "   build $img  <- ${cf[0]#$r/}${bargs[*]:+  (${bargs[*]})}$( ((active)) && echo "  (restart $unit)")"; continue; fi
      if [[ -x "$r/scripts/verify-manifest.sh" ]]; then
        if ! (cd "$r" && scripts/verify-manifest.sh >/dev/null 2>&1 </dev/null); then
          echo "!! $img: $(basename "$r")'s signed manifest does not verify (git status: $(g "$r" status --porcelain | wc -l) changed); not built from an unsigned tree"
          fail=1; continue
        fi
      else
        echo "!! $img: $(basename "$r") has no scripts/verify-manifest.sh; not built from an unverifiable tree"; fail=1; continue
      fi
      ctx="$(dirname "${cf[0]}")"
      mkdir -p "$BUILD_LOG_DIR"; blog="$BUILD_LOG_DIR/${name}-$(date -u +%Y%m%dT%H%M%SZ).log"
      echo "$(date +%T)  build $img from ${cf[0]#$r/}  (log $blog)"
      if nice -n 15 podman build -f "${cf[0]}" -t "$img" "${bargs[@]}" --label build-date="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
           --label "service=${name}" "$ctx" >"$blog" 2>&1 </dev/null; then
        "$REPO/scripts/build/provenance.py" record --image "$img" --name "$img" --containerfile "${cf[0]}" --context "$ctx" \
          || { echo "!! $img: provenance record failed"; fail=1; continue; }
        built=$((built + 1)); changed=1; echo "$(date +%T)  build ok: $img"
      else
        echo "!! BUILD FAILED for $img (last 15 lines):"; tail -n 15 "$blog" | sed 's/^/    | /'; fail=1; continue
      fi
    else
      if [[ "$img" == *@sha256:* ]]; then
        if (( LIST )); then echo "   pinned $img"; else check_pin "$img"; fi
        continue
      fi
      if (( LIST )); then echo "   pull  $img$( ((active)) && echo "  (restart $unit if it changes)")"; continue; fi
      before=$(podman image inspect --format '{{.Id}}' "$img" 2>/dev/null </dev/null || true)
      if podman pull -q "$img" >/dev/null 2>&1 </dev/null; then
        after=$(podman image inspect --format '{{.Id}}' "$img" 2>/dev/null </dev/null || true)
        pulled=$((pulled + 1))
        if [[ "$before" != "$after" ]]; then changed=1; echo "$(date +%T)  pull: $img UPDATED"; else echo "$(date +%T)  pull: $img current"; fi
      else
        echo "!! PULL FAILED for $img"; fail=1; continue
      fi
    fi
    if (( changed && active )); then
      echo "$(date +%T)  restart $unit"
      systemctl --user restart "$unit" </dev/null || { echo "!! restart of $unit failed"; fail=1; continue; }
      for _ in $(seq 1 12); do [[ "$(systemctl --user is-active "$unit" </dev/null)" == active ]] && break; sleep 5; done
      if [[ "$(systemctl --user is-active "$unit" </dev/null)" == active ]]; then restarted=$((restarted + 1)); echo "$(date +%T)  $unit active"
      else echo "!! $unit is not active 60 s after its restart"; fail=1; fi
    elif (( changed )); then
      echo "   $unit is not running: image refreshed only"
    fi
  done
  unset seen
done
# this repository's own digest-pinned images: the dormant refresh pulls them (a no-op for a pin); say whether the pin
# has fallen behind its tag upstream.
if (( ! LIST )); then
  echo "== $(basename "$REPO"): digest-pinned images"
  while read -r img; do check_pin "$img"; done < <(grep -E '@sha256:' <<<"$covered")
fi
(( LIST )) || echo "other repositories: ${#repos[@]} checked; $built built, $pulled pulled, $restarted restarted, $behind pin(s) behind upstream$([[ $fail == 1 ]] && echo ', FAILURES above')"
exit "$fail"
