# Licence notice: `config/pihole/lists/doh-ip4.txt` is GPL-3.0

This repository is under the Business Source License (`LICENSE`). **`config/pihole/lists/doh-ip4.txt` is not.** It
stays under the GNU General Public License v3.0, the licence of the data it is derived from.

- **Source:** HaGeZi's DNS Blocklists, `ips/doh.txt`, the IPv4 addresses of encrypted-DNS (DoH/DoT/DoQ) resolvers.
  <https://github.com/hagezi/dns-blocklists>. Copyright © HaGeZi (Gerd, @hagezi). Licensed GNU GPL v3.0. Credited in
  `CONTRIBUTORS.md`.
- **Licence text:** `config/pihole/lists/LICENSE-GPL-3.0.txt` (unchanged), also at
  <https://www.gnu.org/licenses/gpl-3.0.txt>.
- **Modification notice (GPL-3.0 §5):** this file is a modified copy. It is exported from this deployment's live DNS
  lock set (`doh_ip4`) by the DNS repo's `scripts/export-lists.py`, which:
  - normalises and de-duplicates the entries;
  - sorts them;
  - drops anything that is not a global address;
  - adds a comment header.

  The date of each change is the file's `generated-at` stamp and this repository's history.
- **Separate work:** the GPL covers this data file only. Nothing in this repository links against it; the DNS lock and
  the exit-node firewall download the list at run time. It is aggregated here as a record, so no other file takes
  its licence, and the BSL does not apply to it. If you redistribute it, keep it under GPL-3.0 with this notice.
- **Not GPL:** `doh-ip6.txt`. HaGeZi's list has no IPv6 entries; that file is this project's own list of addresses
  resolvers publish themselves.
