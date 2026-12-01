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
