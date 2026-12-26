# app-allow

**Allow one app through Pi-hole instead of blocking it.** Each `<app>.allow` file holds the allow rules for one app,
plus names that must resolve once the rules are in and names that must stay blocked. In Pi-hole an allow always beats
a block, whichever adlist carries the name. The rules file is parsed and validated, never sourced, and a regex must
name its app, so a file cannot open an unrelated domain.

    sudo config/pihole/profiles/app-allow/apply.sh add whatsapp      # rules in (comment ctdc-app-allow:whatsapp), then checks
    sudo config/pihole/profiles/app-allow/apply.sh check whatsapp    # allowed names resolve, blocked names stay blocked
    sudo config/pihole/profiles/app-allow/apply.sh remove whatsapp
    sudo config/pihole/profiles/app-allow/apply.sh status
    config/pihole/profiles/app-allow/apply.sh rules whatsapp         # the validated rules (no root)

WhatsApp (2026-11-30): see [`docs/BLOCKLIST_MERGE.md`](../../../../docs/BLOCKLIST_MERGE.md), "WhatsApp is allowed,
not blocked".

Social sites and driver forums (`social-research`, 2026-12-26): X/Twitter, Instagram, Reddit, UberPeople.net and the
hosts of the driver feeds, opened for research. The entries apply to every device that uses this Pi-hole. X and Twitter
use exact names, so their ad and analytics hosts stay blocked. An allow entry opens a site for a person who reads it. It
does not open a site to automated readers that refuses them (Reddit does), and Pi-hole cannot allow one subreddit,
because it sees the host name only.

A feed that a lane spec adds can have a blocked host. The box then sends an alert that names the host, and its report
gives the exact `pihole allow` command, with the comment `ctdc-research-feed:<change id>` (see
[`docs/VAULT_MASTERS.md`](../../../../docs/VAULT_MASTERS.md)). It never runs that command itself.
