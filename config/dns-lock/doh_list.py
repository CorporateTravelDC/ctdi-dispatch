#!/usr/bin/env python3
"""config/dns-lock/doh_list.py -- the encrypted-DNS resolver addresses for the dns-lock table (2026-11-29, operator:
"disable encrypted DNS outbound unless it's coming through Pi-hole or Unbound").

The same list the exit-node firewall drops for forwarded peers (HaGeZi `ips/doh.txt`, config/exit-node): read from
the live exit-node table when it is loaded (no download), else from a file the caller downloaded. Prints nft set
element lines for one family; every entry is validated, nothing else passes through.

  doh_list.py from-nft-json FAMILY < `nft -j list set inet ctdc_exitnode doh_ip4|doh_ip6`
  doh_list.py from-text FAMILY < doh.txt
  doh_list.py probes "1.1.1.1 8.8.8.8 9.9.9.9"     the probe addresses, validated, as one nft element list
  doh_list.py known 6                              the curated IPv6 list alone, one address per line

2026-12-11: HaGeZi's list carries no IPv6 entries at all, so doh_ip6 was always empty and DoH over IPv6 passed. Every
IPv6 list printed here is merged with doh_ip6_known.txt beside this file (CTDC_DOH_IP6_KNOWN overrides the path), the
published IPv6 addresses of the major public DoH/DoT resolvers, each from the provider's own page.
"""
from __future__ import annotations

import ipaddress
import json
import os
import sys
from pathlib import Path

MAX_ENTRIES = 20000
KNOWN6 = Path(__file__).resolve().with_name("doh_ip6_known.txt")


def _ok(entry: str, family: int) -> str | None:
    try:
        net = ipaddress.ip_network(entry.strip(), strict=False)
    except ValueError:
        return None
    if net.version != family or not net.is_global:
        return None
    return str(net.network_address) if net.prefixlen == net.max_prefixlen else str(net)


def from_text(text: str, family: int) -> list[str]:
    out = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            v = _ok(line, family)
            if v:
                out.append(v)
    return sorted(set(out))[:MAX_ENTRIES]


def _range(pair, family: int) -> list[str]:
    try:
        lo, hi = (ipaddress.ip_address(str(x)) for x in pair)
        nets = list(ipaddress.summarize_address_range(lo, hi))
    except (ValueError, TypeError):
        return []
    out = []
    for net in nets[:MAX_ENTRIES]:
        v = _ok(str(net), family)
        if v:
            out.append(v)
    return out


def from_nft_json(text: str, family: int) -> list[str]:
    out = []
    try:
        doc = json.loads(text or "{}")
    except ValueError:
        return []
    for item in doc.get("nftables", []):
        for e in (item.get("set") or {}).get("elem", []) or []:
            if isinstance(e, dict) and "prefix" in e:
                e = f"{e['prefix'].get('addr')}/{e['prefix'].get('len')}"
            elif isinstance(e, dict) and "range" in e:
                # 2026-12-11: an interval set with auto-merge lists neighbouring entries as one range; reading it back
                # must keep every address (skipping ranges silently shrank each copied list)
                out.extend(_range(e["range"], family))
                continue
            v = _ok(str(e), family)
            if v:
                out.append(v)
    return sorted(set(out))[:MAX_ENTRIES]


def known(family: int) -> list[str]:
    """The curated resolver list for this family (IPv6 only; empty for IPv4 or when the file is missing)."""
    if family != 6:
        return []
    path = Path(os.environ.get("CTDC_DOH_IP6_KNOWN") or KNOWN6)
    try:
        return from_text(path.read_text(), 6)
    except OSError:
        return []


def merged(items: list[str], family: int) -> list[str]:
    return sorted(set(items) | set(known(family)))[:MAX_ENTRIES]


def probes(text: str) -> list[str]:
    out = []
    for tok in text.split():
        try:
            ip = ipaddress.ip_address(tok)
        except ValueError:
            raise SystemExit(f"probe address {tok!r} is not an IP address")
        if ip.version != 4 or not ip.is_global:
            raise SystemExit(f"probe address {tok!r} must be a public IPv4 address")
        out.append(str(ip))
    if not out:
        raise SystemExit("no probe addresses")
    return out


def main(argv: list[str]) -> int:
    if argv[:1] == ["probes"] and len(argv) == 2:
        print(", ".join(probes(argv[1])))
        return 0
    if argv == ["known", "6"]:
        print("\n".join(known(6)))
        return 0
    if len(argv) != 2 or argv[0] not in ("from-nft-json", "from-text") or argv[1] not in ("4", "6"):
        print("usage: doh_list.py from-nft-json|from-text 4|6  |  probes LIST  |  known 6", file=sys.stderr)
        return 2
    fam = int(argv[1])
    data = sys.stdin.read()
    items = merged(from_nft_json(data, fam) if argv[0] == "from-nft-json" else from_text(data, fam), fam)
    print(",\n".join(f"            {x}" for x in items))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
