# Release watch (2026-12-06)

Operator 2026-12-06: "a 6-month watcher for new Fedora releases on the host and a companion for Debian in the
containers; at T-2 months or beta freeze, start upgrade-test logic." The Fedora 45 upgrade was found a month after its
release, and at reboot time `/boot` turned out to be 114 MB short. Upgrades should be rehearsed, not discovered.

`scripts/release-watch.py run` runs weekly (`corporatetraveldc-release-watch.timer`, user unit, catch-up after
downtime). It only reads: it never upgrades, downloads packages or changes repos. Alerts go to `ops-health`, once each.

## Fedora (the host)

| when | what | priority |
|---|---|---|
| 6 months before the next release's final target | heads-up with the beta freeze, final target and window date | p3 |
| the earlier of (final target - 60 days) and the beta freeze | upgrade-test window opens; readiness checks start | p3 |
| every week in the window that a check fails | "upgrade NOT ready" with the failures | p4 |
| all checks pass | "upgrade checks pass" | p3 |
| current release's end of life within 60 days | end-of-life warning | p4 |

Readiness checks:
- **/boot headroom:** free space for one more kernel of every installed kernel build, plus 50 MB.
- **Third-party repos:** every enabled repo whose `baseurl` uses `$releasever` (the Copr kernel and firmware repos,
  for example) answers for the next release. Official Fedora repos and disabled repos are skipped.
- **Board kernel:** `kernel-rpi5-core` exists for the next release (`dnf repoquery`, unprivileged).

Sources: the official schedule (`fedorapeople.org/groups/schedule/f-N/f-N-key.ics`, "Beta Freeze" and "Current
Final Target date") and Bodhi (`/releases/FN`, end of life).

## Debian (the container base)

The images' codename comes from the apt-snapshot guard's suites (trixie today). Release dates come from
distro-info-data's `debian.csv`. When the next codename gets a release date: a heads-up (p3); 60 days before it: the
container-base window opens with a checklist (base image tag, snapshot suites, a throwaway rebuild). The current
codename's end of life within 180 days: p4. No date announced yet is normal and stays quiet.

## First run (2026-12-06)

Fedora 45 -> 46: beta freeze 2027-02-23, final target 2027-04-20, so the window opens **2027-02-19**; the heads-up
fires now. None of the five Copr repos had Fedora 46 yet (expected before branching), which is exactly what the
weekly check will track. Debian: images on trixie (end of life 2028-08-09); forky has no release date yet.
