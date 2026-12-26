"""second_brain/spec_promote.py -- the rules for promoting an operator-approved spec change (2026-12-25).

The watch-brief lanes read one SPEC.md at the start of every run. An approved change to it used to wait for a separate
relay, so a lane could run for days on the old text. Operator 2026-12-25: a change is drafted to the project, goes to
the weekly reconcile, and there "anything that has either a prompt or tool approval, or has the stated citation of my
approval in the transcript" updates the spec by itself, much as a pamphlet does, for the next run of every session.

This module is pure text work: no vault, network or database call. scripts/vault-master-promote.py does the I/O
(subcommand `spec`, and at the end of each sentinel run when SPEC_PROMOTE_ENABLED=1).

A change is one block in a contribution of the configured task and account:

    <!-- spec-change: id=lane-c-coach-carriers target=spec section="## 2. Lanes" mode=add
         approval="transcript 2026-12-25 'yes, add that'" genre=industry_legal terms="coach carrier, motorcoach" -->
    The new text.
    <!-- /spec-change -->

  * approval: transcript | prompt | tool | board, the date, and the operator's words in single quotes. A board receipt
    also names its brd- id. A block without a complete receipt is queued and reported, never promoted. The box cannot
    read a cloud transcript, so it relies on the receipt the drafting agent cites; the receipt is stored beside the
    text, and every promotion is pushed to the operator, so a wrong citation can be seen and reverted.
  * mode=add puts the text at the end of the section. mode=replace holds the old text, a line `<!-- with -->`, and
    the new text; the old text must occur exactly once in the section.
  * the scheduled run writes only a target whose config says auto (the lane spec). Any other target (the platform
    rules, which bind every account) waits for an operator's own run.
  * feeds="Name|https://...; Name2|https://..." is optional (operator 2026-12-26): the feeds of a promoted change are
    added to the RSS pool in the same run, when the host is open and the address gives a readable feed. A host that
    Pi-hole blocks waits, and the report gives the exact allow command. The box never changes the allow list.
  * a block inside a code fence is an example and is never read as a change.
  * protected sections, deletions, new top-level headings and unknown sections are refused.
  * a change that was promoted once is never promoted again, so an operator who removes it by hand stays the winner.
"""
from __future__ import annotations

import hashlib
import re
from urllib.parse import urlsplit

BLOCK_RE = re.compile(r"<!--\s*spec-change:\s*(?P<attrs>.*?)-->(?P<body>.*?)<!--\s*/spec-change\s*-->", re.S)
_ATTR_RE = re.compile(r'(\w+)=(?:"([^"]*)"|(\S+))')
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{3,60}$")
_RECEIPT_RE = re.compile(r"^(transcript|prompt|tool|board)\s+(?:(brd-[0-9a-f]{12})\s+)?(\d{4}-\d{2}-\d{2})\s+'(.{4,300})'$")
_WITH_RE = re.compile(r"^\s*<!--\s*with\s*-->\s*$", re.M)
_FENCE_RE = re.compile(r"^(```|~~~).*?^\1[^\n]*$", re.S | re.M)      # an example in a code fence is not a change
MARK_RE = re.compile(r"<!-- promoted-id: (\S+) sha: ([0-9a-f]{8})")
MAX_TEXT = 8000
MAX_FEEDS = 10          # for each change
_FEED_SPLIT_RE = re.compile(r";\s*(?=[^;|]+\|)")       # a ';' inside an address does not split it
# The same rule as DOMAIN_RE in config/pihole/profiles/app-allow/apply.sh: the host goes into a command.
_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")
# Sites that refuse every automated reader in robots.txt (read 2026-12-26). An allow entry does not change that.
_REFUSED_HOSTS = {"reddit.com": "Reddit refuses automated readers; it needs an approved API application",
                  "itunes.apple.com": "Apple refuses automated readers of its review feeds"}


def sha8(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text).strip().encode()).hexdigest()[:8]


def parse_changes(text: str, source: str = "") -> list[dict]:
    """Every spec-change block of one document, in order. A malformed block is returned too; check() names its fault."""
    out = []
    for m in BLOCK_RE.finditer(_FENCE_RE.sub("", text or "")):
        a = {k: (q or w).strip() for k, q, w in _ATTR_RE.findall(re.sub(r"\s+", " ", m.group("attrs")))}
        body = m.group("body").strip()
        old, new = "", body
        if a.get("mode", "add") == "replace":
            parts = _WITH_RE.split(body)
            old, new = (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else ("", "")
        out.append({"id": a.get("id", ""), "target": a.get("target", "spec"), "section": a.get("section", ""),
                    "mode": a.get("mode", "add"), "approval": a.get("approval", ""), "old": old, "text": new,
                    "genre": a.get("genre", ""), "lane": a.get("lane", ""),
                    "terms": [t.strip() for t in a.get("terms", "").split(",") if t.strip()],
                    "feeds": parse_feeds(a.get("feeds", "")),
                    "sha": sha8(f"{a.get('mode', 'add')}|{old}|{new}"), "source": source})
    return out


def parse_feeds(value: str) -> list[tuple[str, str]]:
    """[(name, address)] of a feeds attribute. An entry with no '|' comes back with an empty name; feed_fault()
    names what is wrong with it."""
    out = []
    for entry in _FEED_SPLIT_RE.split(value or ""):
        name, bar, url = entry.strip().rpartition("|")
        if url.strip():
            out.append((name.strip() if bar else "", url.strip()))
    return out


def feed_host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def feed_fault(name: str, url: str) -> str | None:
    """None when the entry can be tried, else why it is refused."""
    if not name:
        return "write the feed as Name|https://address"
    host = feed_host(url)
    if not url.startswith("https://") or not _HOST_RE.fullmatch(host):
        return "the address must be https with a host name"
    parts = urlsplit(url)
    if parts.netloc.lower() != host:
        return "the address must have no port and no login"
    for site, why in _REFUSED_HOSTS.items():
        if host == site or host.endswith("." + site):
            return why
    return None


def receipt(approval: str, today: str) -> str | None:
    """None when the approval receipt is complete, else what is missing. today: YYYY-MM-DD (UTC)."""
    if not approval:
        return "no approval receipt"
    m = _RECEIPT_RE.match(approval)
    if not m:
        return "approval receipt incomplete (kind, date and the operator's words in single quotes)"
    if m.group(1) == "board" and not m.group(2):
        return "a board receipt must name its brd- id"
    if m.group(3) > today:
        return "approval date is in the future"
    return None


def section_span(doc: str, section: str) -> tuple[int, int] | None:
    """(start of the body, end of the body) of a '## ' section named by its exact heading line, or None."""
    heads = [(m.start(), m.end(), m.group(0).strip()) for m in re.finditer(r"^## .*$", doc, re.M)]
    hits = [i for i, h in enumerate(heads) if h[2] == section.strip()]
    if len(hits) != 1:
        return None
    i = hits[0]
    return heads[i][1], heads[i + 1][0] if i + 1 < len(heads) else len(doc)


def check(ch: dict, target: dict | None, doc: str, today: str, auto: bool) -> tuple[str, str]:
    """('ok' | 'queued' | 'refused' | 'operator', reason). auto: the scheduled run; False: an operator's own run."""
    if target is None:
        return "refused", f"unknown target {ch['target']!r}"
    if not _ID_RE.match(ch["id"]):
        return "refused", "id must be 4 to 61 characters of a-z, 0-9 and hyphen"
    if ch["mode"] not in ("add", "replace"):
        return "refused", f"unknown mode {ch['mode']!r}"
    if not ch["text"]:
        return "refused", "empty new text (a deletion is an operator edit)"
    if len(ch["text"]) > MAX_TEXT:
        return "refused", f"text over {MAX_TEXT} characters"
    if re.search(r"^#{1,2} ", ch["text"], re.M):
        return "refused", "a new top-level heading is an operator edit"
    if "<!--" in ch["text"] or "-->" in ch["text"]:
        return "refused", "comment markers are not allowed in the text"
    if any(ch["section"].strip() == p for p in target.get("protected", [])):
        return "refused", f"{ch['section']} is protected"
    span = section_span(doc, ch["section"])
    if span is None:
        return "refused", f"section {ch['section']!r} not found once"
    if ch["mode"] == "replace" and (not ch["old"] or doc[span[0]:span[1]].count(ch["old"]) != 1):
        return "refused", "the old text does not occur exactly once in the section"
    missing = receipt(ch["approval"], today)
    if missing:
        return "queued", missing
    if auto and not target.get("auto"):
        return "operator", f"target {ch['target']} changes only in an operator's own run"
    return "ok", ""


def marker(ch: dict, when: str) -> str:
    clean = re.sub(r"-->|<!--", "", f"src: {ch['source'] or 'operator run'} approval: {ch['approval']} at: {when}")
    return f"<!-- promoted-id: {ch['id']} sha: {ch['sha']} {clean} -->"


def apply_change(doc: str, ch: dict, when: str) -> str:
    """The document with one checked change in it."""
    a, b = section_span(doc, ch["section"])
    body = doc[a:b]
    if ch["mode"] == "replace":
        body = body.replace(ch["old"], f"{marker(ch, when)}\n{ch['text']}", 1)
    else:
        body = f"{body.rstrip()}\n\n{marker(ch, when)}\n{ch['text']}\n"
        if b < len(doc):
            body += "\n"
    return doc[:a] + body + doc[b:]


def plan(changes: list[dict], targets: dict, docs: dict[str, str], done: dict[str, str], when: str,
         auto: bool = True) -> dict:
    """Decide every change and build the new documents. done: {id: sha} promoted earlier (state), so a change the
    operator took out by hand is not put back. Returns {promoted, waiting, docs}; `waiting` holds (change, status,
    reason) for queued, refused and operator-run changes. An unchanged document is not in `docs`."""
    now = {t: d for t, d in docs.items()}
    known = dict(done)
    for d in docs.values():
        known.update(dict(MARK_RE.findall(d)))
    promoted, waiting = [], []
    for ch in changes:
        if ch["id"] in known:
            if known[ch["id"]] != ch["sha"]:
                waiting.append((ch, "refused", "this id was promoted earlier with other text; use a new id"))
            continue
        status, why = check(ch, targets.get(ch["target"]), now.get(ch["target"], ""), when[:10], auto)
        if status != "ok":
            waiting.append((ch, status, why))
            continue
        now[ch["target"]] = apply_change(now[ch["target"]], ch, when)
        known[ch["id"]] = ch["sha"]
        promoted.append(ch)
    return {"promoted": promoted, "waiting": waiting, "docs": {t: d for t, d in now.items() if d != docs[t]}}


# --- the RSS side: a promoted change also reaches the feed lanes -----------------------------------------------------

def add_lane_context(ctx: dict, changes: list[dict], find_category, suggest, when: str) -> list[str]:
    """Put each promoted change that names a genre or terms under its RSS category in ctx ({category: [entry]}), for
    shared.news_lanes. find_category(label) -> {'id'} | None (rss_catalog.find_existing_category); suggest(text) ->
    category id | ''. Returns one line per change that found no category: a suggestion, never a new category."""
    lines = []
    for ch in changes:
        genre = ch["genre"] or suggest(ch["text"])
        if not genre:
            if ch["terms"]:
                lines.append(f"no RSS category fits {ch['id']} (terms: {', '.join(ch['terms'])}); name a genre for it")
            continue
        hit = find_category(genre)
        if hit is None:
            lines.append(f"suggested new RSS category {genre!r} (from {ch['id']}; terms: {', '.join(ch['terms']) or 'none'})")
            continue
        entries = [e for e in ctx.get(hit["id"], []) if e.get("id") != ch["id"]]
        entries.append({"id": ch["id"], "lane": ch["lane"], "terms": ch["terms"], "note": ch["text"][:400], "at": when})
        ctx[hit["id"]] = entries
    return lines


def report(result: dict, rss_lines: list[str], when: str, feed_lines: list[str] | tuple = ()) -> str:
    """The markdown report the reconcile reads (mirrored into the vault)."""
    out = [f"# Spec promotions, {when}", "",
           "Written by scripts/vault-master-promote.py. Promoted text is live for the next run of every session.", "",
           "## Promoted", ""]
    out += [f"- `{c['id']}` into {c['target']} {c['section']} ({c['mode']}), receipt: {c['approval']}, from {c['source'] or 'operator run'}"
            for c in result["promoted"]] or ["- none"]
    for status, title in (("queued", "Queued (no complete approval receipt)"), ("operator", "Needs an operator run"),
                          ("refused", "Refused")):
        out += ["", f"## {title}", ""]
        out += [f"- `{c['id'] or 'no id'}` {c['target']} {c['section']}: {why} (from {c['source'] or 'operator run'})"
                for c, s, why in result["waiting"] if s == status] or ["- none"]
    out += ["", "## RSS feed lanes", ""] + ([f"- {ln}" for ln in rss_lines] or ["- no new category suggested"])
    out += ["", "## RSS feeds", ""] + ([f"- {ln}" for ln in feed_lines] or ["- no feed was named or waits"])
    return "\n".join(out) + "\n"
