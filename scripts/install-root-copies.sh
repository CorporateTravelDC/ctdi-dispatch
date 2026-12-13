#!/usr/bin/env bash
# scripts/install-root-copies.sh -- install the scripts that ROOT executes into
# a root-owned directory, so root never runs a file from the operator-writable
# checkout (2026-10-04 adversarial duel, safety finding C1).
#
# Order after every sign:  sign-manifest.sh -> commit -> sudo install-root-copies.sh
#                          -> sudo systemctl daemon-reload
#
# What it does, as root:
#   1. verifies the signed manifest of the checkout FIRST; refuses on any failure
#   2. copies the root-run closure into /usr/local/libexec/ctdc/ (root:root 0755,
#      files 0755/0644), atomically per file
#   3. records the installed sha256 of every file in .ctdc-installed, and checks
#      each against the manifest's entry for its source path
#   4. installs the system units from the tree with ExecStart pointing at the
#      installed copies (unit files root:root 0644 in /etc/systemd/system)
#
# Root-run closure (keep in sync when a root unit gains a dependency):
#   scripts/team-liveness.sh        <- corporatetraveldc-team-liveness.service (+ .path)
#     src/common/__init__.py, src/common/board_sign.py  (kill-order signature check)
#     src/common/access_override.py, src/common/presence.py  (2026-12-13: override orders, operator presence)
#     (scripts/board-signer-ctl.sh is NOT copied: it runs as the operator via
#      runuser, i.e. with operator privilege, from the checkout)
#   scripts/watchdog.sh             <- corporatetraveldc-watchdog.service (User=root)
#   scripts/renew-tailscale-cert.sh <- corporatetraveldc-tailscale-cert-renew.service
#   scripts/skill-grants.sh + scripts/lib/skill_grants.py <- corporatetraveldc-skill-grants.service
#     (reads skills/ from the checkout only AFTER verify-manifest passes, and
#      checks every copied file against the manifest; it copies, never executes)
#
#   scripts/installed-check.sh + cf-honeypot-ban.sh + cf-honeypot-notes.sh +
#   lockdown.sh + restore-network.sh <- fail2ban action.d (root), which this
#     also installs with jail.d into /etc/fail2ban (2026-10-04: the actions ran
#     the checkout's verify-manifest.sh and scripts as root)
#
#   scripts/tailscale-cert-refresh-nts.sh <- corporatetraveldc-nts-cert-refresh.service (2026-10-05,
#     was an operator user unit whose deploy needed interactive sudo)
#
#   scripts/ctdc-claude-no-agent-hook.py + config/claude-code/managed-settings.json
#     <- Claude Code's managed policy (2026-10-25, operator): /etc/claude-code/managed-settings.json
#     (root 0644, overrides every user/project setting) wires the root-owned hook that blocks
#     Claude and every subagent from the SSH/GPG agents, key material, signing, commit and push;
#     plus the empty read-only GNUPGHOME it points at. scripts/claude-policy-check.sh verifies it.
#     scripts/ctdc-skill-freshness-hook.py (2026-11-29, operator): SessionStart on compact/resume names
#     every installed skill that changed since the session began, so an older in-context copy is never followed.
#
#   scripts/agent-segmentation/srv-access.sh <- run by the operator with sudo (2026-10-26): the only
#     way an account other than the owner and the operator gets into a private /srv/ctdc-* folder
#     (operator or convened-council directive, logged to /var/log/ctdc-srv-access.log)
#
#   scripts/ctdc-oob.sh + scripts/lib/ctdc_oob.py <- lockdown.sh / restore-network.sh / the boot guard and
#     corporatetraveldc-oob-budget(.service,.timer) + corporatetraveldc-oob-breakglass(.service,.path)
#     (2026-11-18, operator): the lockdown out-of-band channel, configured by config/network/oob.json
#     (private) -> /etc/ctdc-oob/oob.json and its pins -> /etc/ctdc-oob/pinned-fingerprints; docs/LOCKDOWN_OOB.md
#
#   scripts/ctdc-reboot.sh + scripts/ctdc-boot-guard.sh <- corporatetraveldc-boot-guard(.service,-alert.service)
#     (2026-11-18, operator): commanded reboots vs uncommanded ones; the uncommanded-reboot hold and the
#     persistent lockdown marker in /var/lib/ctdc-lockdown gate config/polkit/49-ctdc-net-failover.rules
#
#   --check   report what would be installed and whether installed copies are current
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST=/usr/local/libexec/ctdc
CHECK=0; [[ "${1:-}" == --check ]] && CHECK=1

SCRIPTS=(scripts/team-liveness.sh scripts/watchdog.sh scripts/renew-tailscale-cert.sh scripts/stall-monitor.py scripts/watchdog-tune.sh scripts/skill-grants.sh scripts/lib/skill_grants.py
         scripts/tailscale-cert-refresh-nts.sh
         scripts/wifi-sdio-recover.py scripts/agent-pamphlet-install.py
         scripts/installed-check.sh scripts/cf-honeypot-ban.sh scripts/cf-honeypot-notes.sh scripts/lockdown.sh scripts/restore-network.sh
         scripts/approved-exec.py scripts/approved-exec.conf
         scripts/backup/agent-home-snapshot.sh
         scripts/agent-remote-control-boot.py
         scripts/leak-guard/transcript_leak_scan.py scripts/leak-guard/privacy_lists.py scripts/leak-guard/agent-leak-scan.sh
         scripts/ctdc-claude-no-agent-hook.py scripts/ctdc-claude-no-registration-hook.py scripts/ctdc-skill-freshness-hook.py
         scripts/agent-segmentation/srv-access.sh
         scripts/ctdc-reboot.sh scripts/ctdc-boot-guard.sh
         scripts/ctdc-oob.sh scripts/lib/ctdc_oob.py)   # 2026-11-18: lockdown OOB channel (docs/LOCKDOWN_OOB.md)   # 2026-11-18: commanded-reboot helper + boot guard (failover polkit holds)   # 2026-10-26: grants into private /srv folders (operator or council directive only)   # 2026-10-25: Claude Code managed-policy hook (no agents/keys/sign/push)   # 2026-10-23: privacy_lists.py, imported by the scanner (industry-aware lists)   # 2026-10-20: the root unit's wrapper (redact + scan, LADD piped from the DB, --require-ladd)   # 2026-10-12: hourly root redact+scan of every agent account's transcripts   # 2026-10-11: root snapshot of every agent home for the nightly backup   # 2026-10-07: root executor for signed sudo approvals
# fail2ban runs its actions as root: action.d/jail.d are installed verbatim
# (they already name the libexec copies) into /etc/fail2ban, root 0644.
F2B=(fail2ban/action.d/cloudflare-token-corporatetraveldc.conf fail2ban/action.d/corporatetraveldc-lockdown.conf
     fail2ban/jail.d/nginx-honeypot-corporatetraveldc.conf fail2ban/jail.d/nginx-limit-req-corporatetraveldc.conf
     fail2ban/filter.d/nginx-honeypot.conf)
PYLIB=(src/common/__init__.py src/common/board_sign.py
       src/common/access_override.py src/common/presence.py)   # 2026-12-13: presence lock / account block + presence from proof
ROOTCFG=(config/network/zz-ctdc-connectivity.conf config/network/wifi-sdio-recovery.conf
         config/polkit/49-ctdc-net-failover.rules config/network/gai.conf)   # 2026-11-17: failover polkit rule; IPv6-first gai.conf
# 2026-11-18: the lockdown OOB config and its pins are deployment-private (never on the public mirror,
# whose operators write their own from config/network/oob.example.json): installed when the tree has them.
for f in config/network/oob.json config/network/oob-pinned-fingerprints; do [[ -f "${REPO}/${f}" ]] && ROOTCFG+=("$f"); done
# 2026-10-25: Claude Code managed policy (root-owned; Claude cannot edit it) and the empty,
# read-only GNUPGHOME it hands every Claude process.
CLAUDE_POLICY_SRC=config/claude-code/managed-settings.json
CLAUDE_POLICY_DEST=/etc/claude-code/managed-settings.json
CLAUDE_EMPTY_GNUPG=/usr/local/share/ctdc/claude-empty-gnupg
UNITS=(
  "systemd/system/corporatetraveldc-wifi-sdio-recovery.service"
  "systemd/system/corporatetraveldc-wifi-sdio-recovery.timer"
  "systemd/system/corporatetraveldc-agent-pamphlet-install.service"
  "systemd/system/corporatetraveldc-agent-pamphlet-install.path"
  "systemd/system/corporatetraveldc-agent-pamphlet-install.timer"
  "systemd/system/corporatetraveldc-team-liveness.service"
  "systemd/system/corporatetraveldc-team-liveness.timer"
  "systemd/system/corporatetraveldc-team-liveness-orders.path"
  "systemd/corporatetraveldc-watchdog.service"
  "systemd/corporatetraveldc-watchdog.timer"
  "systemd/corporatetraveldc-tailscale-cert-renew.service"
  "systemd/corporatetraveldc-tailscale-cert-renew.timer"
  "systemd/system/corporatetraveldc-stall-monitor.service"
  "systemd/system/corporatetraveldc-watchdog-tune.service"
  "systemd/system/corporatetraveldc-watchdog-tune.timer"
  "systemd/system/corporatetraveldc-skill-grants.service"
  "systemd/system/corporatetraveldc-skill-grants.timer"
  "systemd/system/corporatetraveldc-llama-council.service"
  "systemd/system/corporatetraveldc-llama-council.timer"
  "systemd/system/corporatetraveldc-nts-cert-refresh.service"
  "systemd/system/corporatetraveldc-nts-cert-refresh.timer"
  "systemd/system/corporatetraveldc-agent-home-snapshot.service"
  "systemd/system/corporatetraveldc-agent-home-snapshot.timer"
  "systemd/system/corporatetraveldc-agent-leak-scan.service"
  "systemd/system/corporatetraveldc-agent-leak-scan.timer"
  "systemd/system/corporatetraveldc-agent-remote-control-boot.service"
  "systemd/system/corporatetraveldc-agent-remote-control-boot.timer"
  "systemd/system/corporatetraveldc-boot-guard.service"
  "systemd/system/corporatetraveldc-boot-guard-alert.service"
  "systemd/system/corporatetraveldc-oob-budget.service"
  "systemd/system/corporatetraveldc-oob-budget.timer"
  "systemd/system/corporatetraveldc-oob-breakglass.service"
  "systemd/system/corporatetraveldc-oob-breakglass.path"
)

manifest_hash() { awk -v p="$1" '$2==p || $2=="*"p {print $1; exit}' "${REPO}/MANIFEST.sha256"; }
dest_of() { case "$1" in config/network/zz-ctdc-connectivity.conf) echo /etc/NetworkManager/conf.d/zz-ctdc-connectivity.conf ;; config/network/wifi-sdio-recovery.conf) echo /etc/ctdc-wifi-sdio-recovery.conf ;; config/polkit/49-ctdc-net-failover.rules) echo /etc/polkit-1/rules.d/49-ctdc-net-failover.rules ;; config/network/gai.conf) echo /etc/gai.conf ;; config/network/oob.json) echo /etc/ctdc-oob/oob.json ;; config/network/oob-pinned-fingerprints) echo /etc/ctdc-oob/pinned-fingerprints ;; scripts/*) echo "${DEST}/$(basename "$1")" ;; src/*) echo "${DEST}/lib/${1#src/}" ;; esac; }

if (( CHECK )); then
  for f in "${SCRIPTS[@]}" "${PYLIB[@]}" "${ROOTCFG[@]}"; do
    d=$(dest_of "$f"); want=$(manifest_hash "$f")
    have=$( [[ -f "$d" ]] && sha256sum "$d" | cut -d' ' -f1 || echo missing)
    printf '%-40s %s\n' "$f" "$( [[ "$have" == "$want" ]] && echo current || echo "STALE (installed ${have:0:12}, signed ${want:0:12})")"
  done
  for f in "${F2B[@]}"; do
    cmp -s "${REPO}/${f}" "/etc/${f}" && s=current || s="DIFFERS from /etc/${f}"
    printf '%-40s %s\n' "$(basename "$f")" "$s"
  done
  cmp -s "${REPO}/${CLAUDE_POLICY_SRC}" "${CLAUDE_POLICY_DEST}" && s=current || s="DIFFERS from ${CLAUDE_POLICY_DEST}"
  printf '%-40s %s\n' "managed-settings.json" "$s"
  for u in "${UNITS[@]}"; do
    n=$(basename "$u"); grep -q "${DEST}/" "/etc/systemd/system/${n}" 2>/dev/null && s=installed-path || s="not using ${DEST}"
    [[ "$n" == *.service ]] && printf '%-40s %s\n' "$n" "$s"
  done
  exit 0
fi

(( EUID == 0 )) || { echo "install-root-copies: run with sudo" >&2; exit 77; }

# 1. the checkout must verify against the operator's signed manifest
if ! runuser -u "$(stat -c %U "${REPO}")" -- "${REPO}/scripts/verify-manifest.sh" >/dev/null 2>&1; then
  echo "install-root-copies: verify-manifest FAILED -- refusing to install anything" >&2; exit 3
fi

# 2+3. copy each file, then confirm its installed hash equals the signed one
install -d -m 0755 -o root -g root "${DEST}" "${DEST}/lib" "${DEST}/lib/common"
# 2026-11-18: lockdown OOB (scripts/ctdc-oob.sh): root-only config; state traversable but not listable;
# the break-glass drop folder is write-only for the operator group (sticky), results readable.
install -d -m 0755 -o root -g root /etc/ctdc-oob
install -d -m 0711 -o root -g root /var/lib/ctdc-oob
install -d -m 1730 -o root -g corporatetraveldc /var/lib/ctdc-oob/inbox
install -d -m 0755 -o root -g root /var/lib/ctdc-oob/outbox
rec=$(mktemp); trap 'rm -f "$rec"' EXIT
for f in "${SCRIPTS[@]}" "${PYLIB[@]}" "${ROOTCFG[@]}"; do
  want=$(manifest_hash "$f"); [[ -n "$want" ]] || { echo "install-root-copies: ${f} is not in the manifest -- refusing" >&2; exit 4; }
  d=$(dest_of "$f"); mode=0644; [[ "$f" == scripts/*.sh || "$f" == scripts/*.py ]] && mode=0755
  install -m "$mode" -o root -g root "${REPO}/${f}" "${d}.new"
  have=$(sha256sum "${d}.new" | cut -d' ' -f1)
  [[ "$have" == "$want" ]] || { rm -f "${d}.new"; echo "install-root-copies: ${f} changed between verify and copy -- refusing" >&2; exit 5; }
  mv -f "${d}.new" "$d"; printf '%s  %s\n' "$have" "$f" >>"$rec"
done
install -m 0644 -o root -g root "$rec" "${DEST}/.ctdc-installed"

# The local-service location policy is operator configuration, like the registry.
# Seed its signed default only once; never erase later explicit service entries.
policy_src=config/agent-pamphlet-local-services.conf
policy_dest=/etc/ctdc-pamphlet-local-services.conf
if [[ ! -e "$policy_dest" && ! -L "$policy_dest" ]]; then
  want=$(manifest_hash "$policy_src")
  [[ -n "$want" ]] || { echo "local-service policy default missing from signed manifest" >&2; exit 4; }
  install -m 0644 -o root -g root "${REPO}/${policy_src}" "${policy_dest}.new"
  have=$(sha256sum "${policy_dest}.new" | cut -d' ' -f1)
  [[ "$have" == "$want" ]] || { echo "local-service policy source changed while copying" >&2; exit 5; }
  ln "${policy_dest}.new" "$policy_dest"
  rm -f "${policy_dest}.new"
fi

# 4. units: ExecStart rewritten from the checkout path to the installed copy
for u in "${UNITS[@]}"; do
  n=$(basename "$u"); tmp=$(mktemp)
  sed -E "s#/opt/corporatetraveldc/private/ctdi-dispatch-internal/scripts/(team-liveness|watchdog|renew-tailscale-cert|skill-grants|tailscale-cert-refresh-nts)\.sh#${DEST}/\1.sh#g" "${REPO}/${u}" >"$tmp"
  install -m 0644 -o root -g root "$tmp" "/etc/systemd/system/${n}"; rm -f "$tmp"
done
# 5. fail2ban config (each file hash-checked against the manifest like the scripts)
f2b_changed=0
for f in "${F2B[@]}"; do
  want=$(manifest_hash "$f"); [[ -n "$want" ]] || { echo "install-root-copies: ${f} is not in the manifest -- refusing" >&2; exit 4; }
  d="/etc/${f}"; install -m 0644 -o root -g root "${REPO}/${f}" "${d}.new"
  have=$(sha256sum "${d}.new" | cut -d' ' -f1)
  [[ "$have" == "$want" ]] || { rm -f "${d}.new"; echo "install-root-copies: ${f} changed between verify and copy -- refusing" >&2; exit 5; }
  cmp -s "${d}.new" "$d" || f2b_changed=1
  mv -f "${d}.new" "$d"; restorecon "$d" 2>/dev/null || true
done
if (( f2b_changed )); then
  if fail2ban-client -t >/dev/null 2>&1; then systemctl reload-or-restart fail2ban && echo "fail2ban config updated + reloaded"
  else echo "install-root-copies: fail2ban-client -t FAILED on the new config -- fail2ban NOT reloaded; fix before the next restart" >&2; fi
fi
# 6. Claude Code managed policy (hash-checked against the manifest like the scripts)
want=$(manifest_hash "${CLAUDE_POLICY_SRC}"); [[ -n "$want" ]] || { echo "install-root-copies: ${CLAUDE_POLICY_SRC} is not in the manifest -- refusing" >&2; exit 4; }
install -d -m 0755 -o root -g root /etc/claude-code /usr/local/share/ctdc
install -d -m 0555 -o root -g root "${CLAUDE_EMPTY_GNUPG}"
install -m 0644 -o root -g root "${REPO}/${CLAUDE_POLICY_SRC}" "${CLAUDE_POLICY_DEST}.new"
have=$(sha256sum "${CLAUDE_POLICY_DEST}.new" | cut -d' ' -f1)
[[ "$have" == "$want" ]] || { rm -f "${CLAUDE_POLICY_DEST}.new"; echo "install-root-copies: ${CLAUDE_POLICY_SRC} changed between verify and copy -- refusing" >&2; exit 5; }
mv -f "${CLAUDE_POLICY_DEST}.new" "${CLAUDE_POLICY_DEST}"; restorecon "${CLAUDE_POLICY_DEST}" 2>/dev/null || true
echo "Claude Code managed policy installed (${CLAUDE_POLICY_DEST}); new Claude sessions pick it up at start"
echo "installed $(wc -l <"${DEST}/.ctdc-installed") file(s) to ${DEST}; units updated -- now: sudo systemctl daemon-reload"
