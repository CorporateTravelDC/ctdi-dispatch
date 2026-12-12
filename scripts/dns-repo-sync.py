#!/usr/bin/env python3
"""scripts/dns-repo-sync.py -- carbon-copy CTDI's DNS stack into pihole-unbound-selinux-internal (operator 2026-12-04;
built 2026-12-11).

Why: someone who wants only the DNS stack (Pi-hole profiles, the DNS lock, the local root zone, the latency guard,
the leak and anomaly watches, the trust-anchor refresh) uses the DNS repo alone. CTDI keeps everything as it is:
this is a copy, never a move. The copy is made by this script, so the two never drift silently.

    dns-repo-sync.py write --dest DNS_REPO [--source-rev REV]   copy every mapped file, apply the substitutions,
                                                                write SYNCED.json (source rev + sha256 per file)
    dns-repo-sync.py check --dest DNS_REPO                       exit 1 if any mapped file in DNS_REPO differs from
                                                                what `write` would produce now, or if a forbidden
                                                                deployment value shows up in the output (drift check)

Deployment values never leave CTDI: SUBS swaps the few this deployment carries (its checkout path, its tailnet
addresses, a Wi-Fi profile name) for neutral ones, and FORBIDDEN refuses the copy if anything deployment-shaped is
left. Tests that check CTDI-only files (failover watchdog, Wi-Fi recovery) are dropped from the copy by name.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# CTDI path -> DNS repo path. Same relative path unless noted.
FILES = [
    
    ".config/systemd/user/corporatetraveldc-dns-restart.service",
    ".config/systemd/user/corporatetraveldc-dns-restart.timer",
    "config/dns-latency/60-dns-slice.conf", "config/dns-latency/apply.sh",
    "config/dns-latency/ctdc-dnslat-guard.service", "config/dns-latency/dns.slice",
    "config/dns-latency/dns_latency_guard.py", "config/dns-latency/dnslat.conf.example",
    "config/dns-leak-watch/README.md", "config/dns-leak-watch/apply.sh",
    "config/dns-leak-watch/ctdc-dnsleak-fw.service", "config/dns-leak-watch/ctdc-dnsleak-resolvers.service",
    "config/dns-leak-watch/ctdc-dnsleak-resolvers.timer", "config/dns-leak-watch/ctdc-dnsleak-watch.service",
    "config/dns-leak-watch/ctdc-dnsleak-watch.timer", "config/dns-leak-watch/devices/ctdc-release",
    "config/dns-leak-watch/dns-lockdown-check.sh", "config/dns-leak-watch/dns_leak_watch.py",
    "config/dns-leak-watch/dnsleak.conf.example",
    "config/dns-lock/60-tailscale-magicdns.conf.in", "config/dns-lock/README.md", "config/dns-lock/apply.sh",
    "config/dns-lock/corporatetraveldc-dnslock-refresh.service",
    "config/dns-lock/corporatetraveldc-dnslock-refresh.timer", "config/dns-lock/corporatetraveldc-dnslock.service",
    "config/dns-lock/ctdc-dnslock.nft", "config/dns-lock/doh_ip6_known.txt", "config/dns-lock/doh_list.py",
    "config/dns-lock/tailnet_suffix.py",
    "config/dns-root/55-ctdc-resolver.conf", "config/dns-root/README.md", "config/dns-root/apply.sh",
    "config/dns-root/ctdc-root-zone.py", "config/dns-root/ctdc-root-zone.service",
    "config/dns-root/ctdc-root-zone.timer",
    "config/exit-node/aggressive/encrypted-dns-ip.nft",
    "config/pihole/profiles/aggressive-encrypted-dns/README.md",
    "config/pihole/profiles/aggressive-encrypted-dns/apply.sh",
    "config/pihole/profiles/app-allow/apply.sh",
    "config/pihole/profiles/merged-blocklists/README.md", "config/pihole/profiles/merged-blocklists/apply.sh",
    "config/pihole/profiles/merged-blocklists/blocklist_merge.py",
    "config/pihole/profiles/merged-blocklists/ctdc-blmerge-build.service",
    "config/pihole/profiles/merged-blocklists/ctdc-blmerge-build.timer",
    "config/pihole/profiles/merged-blocklists/ctdc-blmerge-check.service",
    "config/pihole/profiles/merged-blocklists/ctdc-blmerge-check.timer",
    "config/pihole/profiles/merged-blocklists/merge.conf.example",
    "docs/DNS_LATENCY.md", "docs/DNS_LEAK_WATCH.md",
    "networkmanager/dispatcher.d/99-unbound-anchor",
    "scripts/scheduled-dns-restart.sh", "scripts/unbound-anchor-update",
    "systemd/unbound-anchor-refresh.service", "systemd/unbound-anchor.service.d/reload.conf",
    "tests/scripts/test_dns_latency_guard.py",
    "tests/scripts/test_dns_leak_watch.py", "tests/scripts/test_dns_lock.py",
    "tests/scripts/test_dns_lock_encrypted.py", "tests/scripts/test_dns_root.py",
    "tests/scripts/test_pihole_aggressive_profile.py", "tests/scripts/test_blocklist_merge.py",
]
# Left out on purpose:
#   - scripts/cf-dns-record.sh (Cloudflare records + CTDI's manifest gate);
#   - unbound/unbound-tailscale-forward.conf (forwards all of ts.net.; superseded by config/dns-lock's narrowed template);
#   - operator 2026-12-11, binding: the DNS repo carries MECHANICS only, never this deployment's domain lists. So
#     scripts/dns-anomaly-watch.py (+ its units and tests: its endpoint lists are this deployment's), the app-allow
#     profile's <app>.allow files, README and tests (they name one real app) are NOT copied. The DNS repo has its own
#     config-driven equivalents (scripts/dns-endpoint-watch.py, config/pihole/profiles/app-allow/example.allow) with
#     empty structures loaded from a config file and examples that use reserved example names only.


def dest_of(src: str) -> str:
    if src.startswith(".config/systemd/user/"):
        return "systemd/user/" + src.rsplit("/", 1)[1]        # the DNS repo keeps unit files under systemd/
    return src


# Deployment values -> neutral ones (synthetic values from CTDI's docs/SYNTHETIC_FIXTURES.md).
SUBS = [
    ("/opt/corporatetraveldc/private/ctdi-dispatch-internal", "/opt/pihole-unbound-selinux"),
    ("100.x.x.x", "100.64.0.11"),
    ("100.x.x.x", "100.64.0.1"),
    ("jorransgateway 1", "Home Wi-Fi"),
    ("the driver phone", "a phone on the network"),
    ("/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/production.slice/corporatetraveldc-llama.service",
     "/sys/fs/cgroup/system.slice/heavy-job.service"),
]

# Per-file substitutions: deployment choices in otherwise generic files become neutral defaults. A substitution that
# no longer matches its source refuses the copy (the source changed: review the substitution).
FILE_SUBS = {
    "config/pihole/profiles/app-allow/apply.sh": [
        ("(operator: move WhatsApp from the blocklist to an allowlist)", "(an app moved from the blocklist to an allowlist)")],
    "config/pihole/profiles/merged-blocklists/blocklist_merge.py": [
        ('DEFAULT_OFF = ("whatsapp",)                          # 2026-11-30: allowed instead (config/pihole/profiles/app-allow)',
         'DEFAULT_OFF = ()                                     # lists left out by default (e.g. one an app-allow profile replaces)')],
    "config/pihole/profiles/merged-blocklists/merge.conf.example": [
        ("whatsapp is left out (operator 2026-11-30): WhatsApp is allowed\n# instead, by config/pihole/profiles/app-allow (whatsapp.allow), which also covers its names on the facebook list.",
         "Leave out any list whose app you\n# allow instead with config/pihole/profiles/app-allow (an <app>.allow file); the allow rules also cover its names on other lists.")],
    "config/dns-latency/dns_latency_guard.py": [("example.com,google.com,cloudflare.com", "example.com,example.net,example.org")],
    "config/dns-latency/dnslat.conf.example": [("example.com,google.com,cloudflare.com", "example.com,example.net,example.org")],
    "config/dns-leak-watch/dns_leak_watch.py": [
        ("controlplane.tailscale.com login.tailscale.com accounts.google.com accounts.youtube.com ssl.gstatic.com www.gstatic.com fonts.gstatic.com fonts.googleapis.com apis.google.com",
         "controlplane.tailscale.com login.tailscale.com"),
        ("# 2026-12-06 (operator signs in to Tailscale with Google): the default includes the hosts a browser uses for Google\n"
         "# sign-in (accounts, the youtube cookie check, gstatic/fonts assets, apis). Google rotates addresses; the daily\n"
         "# resolver refresh follows them, and `systemctl start ctdc-dnsleak-resolvers.service` refreshes on demand.",
         "# If you sign in to Tailscale through an identity provider, add the hosts its sign-in page uses. Providers rotate\n"
         "# addresses; the daily resolver refresh follows them, and `systemctl start ctdc-dnsleak-resolvers.service` refreshes on demand.")],
    "config/dns-leak-watch/dnsleak.conf.example": [
        ("controlplane.tailscale.com login.tailscale.com accounts.google.com accounts.youtube.com ssl.gstatic.com www.gstatic.com fonts.gstatic.com fonts.googleapis.com apis.google.com",
         "controlplane.tailscale.com login.tailscale.com"),
        ("# 2026-12-06: Tailscale's two hosts plus Google sign-in (the", "# Tailscale's two hosts; add your identity provider's sign-in hosts (the")],
    "docs/DNS_LEAK_WATCH.md": [
        (", plus the Google sign-in hosts `accounts.google.com`, `accounts.youtube.com`, `ssl.gstatic.com`, `www.gstatic.com`, `fonts.gstatic.com`, `fonts.googleapis.com` and `apis.google.com`)",
         "; add the sign-in hosts of the identity provider you use)")],
    "tests/scripts/test_dns_leak_watch.py": [
        ("    # 2026-12-06: Tailscale's two hosts first, then Google sign-in (the operator's identity provider)\n"
         "    assert c[\"TS_LOGIN_HOSTS\"][:2] == [\"controlplane.tailscale.com\", \"login.tailscale.com\"]\n"
         "    assert \"accounts.google.com\" in c[\"TS_LOGIN_HOSTS\"] and len(c[\"TS_LOGIN_HOSTS\"]) <= 16",
         "    # Tailscale's two hosts; an identity provider's sign-in hosts are added by whoever installs it\n"
         "    assert c[\"TS_LOGIN_HOSTS\"][:2] == [\"controlplane.tailscale.com\", \"login.tailscale.com\"]\n"
         "    assert len(c[\"TS_LOGIN_HOSTS\"]) <= 16")],
}

# Anything deployment-shaped left after SUBS refuses the copy.
FORBIDDEN = [
    (re.compile(r"\b100\.94\.\d{1,3}\.\d{1,3}\b"), "this deployment's tailnet address range"),
    (re.compile(r"\btail[0-9a-f]{6}\.ts\.net\b"), "a real-shaped tailnet suffix"),
    (re.compile(r"/home/corporatetraveldc\b|/opt/corporatetraveldc/private\b"), "a CTDI/operator path"),
    (re.compile(r"jorrans", re.I), "a Wi-Fi profile name"),
    (re.compile(r"corporatetraveldc-(pixel|asus|lenovo)\w*", re.I), "a device name"),
    (re.compile(r"\btskey-[A-Za-z0-9-]+|-----BEGIN [A-Z ]*PRIVATE KEY-----"), "key material"),
]

# Gig-platform vendor names never reach the DNS repo's copied files (operator 2026-12-11: its code is mechanics only;
# vendor names live only in its opt-in lists/gig-apps/ subtree, which this sync never writes). Stored as SHA-256 of
# the lower-case word, the same set as the DNS repo's scripts/forbidden_names.py, so this file names none of them.
VENDOR_SHA256 = frozenset({
    "74c860f63661b29cd747cf485fb26898163066cb84328f3855f877dbbeef5d56",
    "09a2f4897466c7a542e994bed0ffced8d57e475766c6c3e7d84d2219f567a0d9",
    "b0126946c556dc47a63edd3ba7ab3671ef0a46c22d51775debc63291b510fccc",
    "38e0c90a73bd834832b7b4ecd6c9a3488d3d6bc46e49ab40c29b60767e502814",
    "5ba14c9c0738b2e6450ed1c25f0ad21336f29ee2a4fb83051555a4a6ac6162f1",
    "479d0a486a92e55c156ea1cb76c68c68a92b577fd6b403b7c7484bcecdc3d1f5",
    "86383905a1d19ba626fffbfe13be1b1a1571ac4b11d2fbb627e2dafaaa636085",
})

# Test functions that check CTDI-only files; dropped from the copy by name.
DROP_TESTS = {
    "tests/scripts/test_dns_lock_encrypted.py": ["test_both_health_probes_use_the_probe_group"],
}


def drop_tests(text: str, names: list[str]) -> str:
    for name in names:
        m = re.search(rf"^def {re.escape(name)}\(.*?(?=^(?:def |class |# ---|@)|\Z)", text, re.M | re.S)
        if m:
            text = text[:m.start()] + text[m.end():]
    return text


def render(src: str) -> bytes:
    text = (REPO / src).read_text()
    for a, b in FILE_SUBS.get(src, []):
        if a not in text:
            raise SystemExit(f"dns-repo-sync: REFUSED, the substitution for {src} no longer matches its source:\n  {a[:120]}")
        text = text.replace(a, b)
    for a, b in SUBS:
        text = text.replace(a, b)
    if src in DROP_TESTS:
        text = drop_tests(text, DROP_TESTS[src])
    return text.encode()


def forbidden_hits(rel: str, data: bytes) -> list[str]:
    t = data.decode("utf-8", "replace")
    out = [f"{rel}: {why}" for rx, why in FORBIDDEN if rx.search(t)]
    if any(hashlib.sha256(w.encode()).hexdigest() in VENDOR_SHA256 for w in set(re.findall(r"[a-z0-9]+", t.lower()))):
        out.append(f"{rel}: a gig-platform vendor name (mechanics only; vendor names live in lists/gig-apps/)")
    return out


def source_rev() -> str:
    r = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True)
    return r.stdout.strip() or "unknown"


def cmd_write(dest: Path, rev: str | None) -> int:
    hits, manifest = [], {}
    rendered = {dest_of(s): render(s) for s in FILES}
    for rel, data in rendered.items():
        hits += forbidden_hits(rel, data)
    if hits:
        print("dns-repo-sync: REFUSED, deployment values left after substitution:\n  " + "\n  ".join(hits))
        return 1
    for src in FILES:
        rel = dest_of(src); data = rendered[rel]
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        out.chmod((REPO / src).stat().st_mode & 0o777)
        manifest[rel] = hashlib.sha256(data).hexdigest()
    (dest / "SYNCED.json").write_text(json.dumps(
        {"source": "ctdi-dispatch-internal", "source_rev": rev or source_rev(),
         "tool": "scripts/dns-repo-sync.py", "files": dict(sorted(manifest.items()))}, indent=1) + "\n")
    print(f"dns-repo-sync: {len(manifest)} files written to {dest}")
    return 0


def cmd_check(dest: Path) -> int:
    drift, hits = [], []
    for src in FILES:
        rel = dest_of(src); data = render(src)
        hits += forbidden_hits(rel, data)
        p = dest / rel
        if not p.exists():
            drift.append(f"{rel}: missing in the DNS repo")
        elif p.read_bytes() != data:
            drift.append(f"{rel}: differs (re-run write, or move the DNS-repo edit into CTDI first)")
    for line in hits + drift:
        print("  " + line)
    print(f"dns-repo-sync check: {len(FILES)} files, {len(drift)} drifted, {len(hits)} forbidden")
    return 1 if (drift or hits) else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("write"); w.add_argument("--dest", type=Path, required=True); w.add_argument("--source-rev")
    c = sub.add_parser("check"); c.add_argument("--dest", type=Path, required=True)
    a = ap.parse_args(argv)
    if not a.dest.is_dir():
        print(f"dns-repo-sync: {a.dest} is not a directory"); return 2
    return cmd_write(a.dest, a.source_rev) if a.cmd == "write" else cmd_check(a.dest)


if __name__ == "__main__":
    sys.exit(main())
