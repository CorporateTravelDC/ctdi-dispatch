# config/pihole/lists -- this deployment's DNS lists, exported (2026-12-11)

A copy of the main lists the live Pi-hole and the DNS lock run: deny and allow (exact and regex), the blocklist
subscriptions, and the encrypted-DNS resolver addresses (IPv4 and IPv6). It is the same export the public DNS repo
(`pihole-unbound-selinux-internal`, `lists/`) carries, so the two can be compared. The gig-app lists live only in
the DNS repo (`lists/gig-apps/`).

- **Written by** the DNS repo's weekly export (`corporatetraveldc-dns-lists-export.timer`, Sundays 07:30 UTC). It
  reads the live `gravity.db` and nft sets, leaves out local, private, personal and deployment names, and prepares a
  sha256-pinned patch plus a dated relay (`/srv/ctdc-ea/rlists`). It never commits here.
- **Lands only** through the operator's guarded relay (signed tree, `land_guarded`), like every other change here.
  Nothing pushes to this repository automatically.
- **Read only**: nothing in this repository reads these files at runtime. The live Pi-hole is the source of truth;
  these files are its record.
- **Licence:** `doh-ip4.txt` is GPL-3.0 (from HaGeZi's `ips/doh.txt`; see `NOTICE-doh-ip4.md` and
  `LICENSE-GPL-3.0.txt`). The rest of this folder is under the repository's licence.
- `tests/scripts/test_pihole_lists.py` checks the format, that `lists.json` matches the text files, and that no
  local, private or tailnet entry is present.
