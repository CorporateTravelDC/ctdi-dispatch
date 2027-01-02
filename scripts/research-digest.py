#!/usr/bin/env python3
"""Research digest, Part 1: the research lanes become knowledge items and a read-only feed for the CTDI bot.

Spec: drafts-20270101-from-ea/research-digest/SPEC.md v0.3, Part 1 and section 3 (operator blessed it as is on
2027-01-01). This file is the deterministic core. No model call is made here: a model writes nothing in Part 1.

What it reads (read only):
  --src   the handoff mirror of the vault contributions (default /srv/ctdc-handoff/research-intake/from-vault).
          Lanes are found from folder names (watch-briefs-<letter>-<slug>[-daily|-monthly|-radar|-drafts]), so a
          new lane joins with no code change. A personal-exposure folder never enters the items or the feed.
  --blog  the blog repo (read only). Series come from _data/sections.json (names and aliases) and from the
          series: values of every _md/*.md post, so a new series joins as soon as one post names it.

What it writes (into --out, a new folder each run; it never edits the inputs):
  items.jsonl        every item from every brief, in filing order, with its verdict
  feed/<cadence>/<period>.json and feed/<cadence>/latest.json   the CTDI bot feed (schema 1)
  lanes.json         every lane seen, with its first and last filing and its counts
  INVENTORY.md       counts by lane, cadence and verdict, and the items that were withheld

Verdicts (one per item):
  corroborated   two or more distinct source domains, and at least one source was read in full
  single source  one domain, or several domains that were all search snippets only
  duplicate      every source of the item was already cited by an earlier item (points at the first one)
  superseded     a later filing for the same lane, cadence and date (two runs of one scheduled task); the
                 earliest filename is kept, the later one is listed in INVENTORY.md and never filed or fed
  faded          the lane's own monthly dropped it ("Faded or wrong"); kept so that nobody revives it
  watching       an open item in a Watching, On the radar or Not yet section that cites no source
  legacy         a whole older filing (before the lane folders) that cites no link; kept as history
  unsupported    any other item that cites no source at all
  withheld       the item holds a tail-shaped or hex-shaped identifier, or fails the vault scrub gate; only its
                 id and reason go anywhere, never its text

Vault filing (--file-vault OUT, operator 2027-01-01: "make sure it actually takes everything and puts it into the
vault"): every item of a finished run except the withheld ones becomes one note at
  01-Sources/personal-notes/Series/research-digest/<cadence>/<period>/<item id>.md
inside the research route, so the cloud agents and the CTDI bot read it there. Each write is create-only and goes
through the scrub gate. A note that is already there is skipped, so a rerun files only what is new. Each period
also gets INDEX-<sha8>.md (its item list), and research-digest/CURRENT.md names the newest run. --vault-dry DIR
writes the same notes under DIR instead of the vault (the rehearsal).

Usage:
  python3 -I scripts/research-digest.py --out DIR [--src DIR] [--blog DIR] [--since YYYY-MM-DD]
  python3 -I scripts/research-digest.py --file-vault OUT [--vault-dry DIR] [--pace SECONDS]
"""
import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
try:
    from second_brain.scrub_gate import scan as scrub_scan  # noqa: E402
except Exception:  # pragma: no cover - the gate is part of the repo; fail closed if it cannot load
    def scrub_scan(text):
        return ["scrub gate could not load"]

SCHEMA = 1
DEFAULT_SRC = "/srv/ctdc-handoff/research-intake/from-vault"
DEFAULT_BLOG = "/opt/corporatetraveldc/private/executivestandard-website"
LANE_DIR = re.compile(r"^watch-briefs-(?P<letter>[a-z])-(?P<rest>[a-z0-9-]+)$")
SUFFIX = ("daily", "monthly", "radar", "drafts")
# Older research filings that predate the lane folders (a "digest" or a "projects-only-backfill" folder). Each
# file there becomes items the same way; a file with no item-bearing section becomes one "legacy" item.
LEGACY_DIR = re.compile(r"(^|-)digest(-|$)|^projects-only-backfill$")
PRIVATE_DIR = re.compile(r"personal-exposure|^personal-")
# Sections of a brief that hold findings. Everything else (calls, run limits, reconciliation) is not an item.
ITEM_SECTIONS = re.compile(r"^(findings|big topics|topics|other findings|new findings|watching|on the radar|"
                           r"materialized|not yet|faded or wrong|new signals|new reports on live signals)\b", re.I)
# Sections that track what is still open. An item there with no source is "watching", not "unsupported".
WATCH_SECTIONS = re.compile(r"^(watching|on the radar|not yet)\b", re.I)
# A monthly's "Faded or wrong" list: the lane itself dropped the item. It is kept so that nobody revives it.
FADED_SECTIONS = re.compile(r"^faded or wrong\b", re.I)
LINK = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")
BARE_URL = re.compile(r"(?<![(\[])\bhttps?://[^\s)>\]]+")
# Identifier shapes that never enter the feed: US tail numbers and 24-bit ICAO addresses.
TAIL_SHAPED = re.compile(r"\bN[0-9][0-9A-Z]{0,5}\b")
HEX_SHAPED = re.compile(r"\b(?=[0-9A-Fa-f]*[0-9])(?=[0-9A-Fa-f]*[A-Fa-f])[0-9A-Fa-f]{6}\b|\b(?:hex|icao24?)\W{0,3}[0-9A-Fa-f]{6}\b", re.I)
SECOND_LEVEL = {"co", "com", "org", "gov", "ac", "net", "edu"}


def _domain(url):
    host = (urlsplit(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in SECOND_LEVEL and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _norm_url(url):
    u = url.rstrip(".,;:")
    s = urlsplit(u)
    host = (s.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = s.path.rstrip("/")
    if path.endswith("/amp"):
        path = path[:-4]
    return host + path + ("?" + s.query if s.query else "")


def _front_blocks(text):
    """Return (dict of all front-matter keys, body). A contribution has two blocks: the filing, then the brief."""
    meta, rest = {}, text
    for _ in range(2):
        m = re.match(r"^---\n(.*?)\n---\n", rest, re.S)
        if not m:
            break
        block = m.group(1)
        key = None
        for line in block.splitlines():
            km = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
            if km:
                key = km.group(1)
                val = km.group(2).strip().strip('"')
                meta.setdefault(key, val if val else [])
            elif key and line.strip().startswith("- ") and isinstance(meta.get(key), list):
                meta[key].append(line.strip()[2:].strip())
        rest = rest[m.end():]
    return meta, rest


def _source_notes(meta):
    """Map each normalised URL in sources_read to its note: primary, snippet only."""
    notes = {}
    for entry in meta.get("sources_read") or []:
        if not isinstance(entry, str):
            continue
        m = BARE_URL.search(entry)
        if not m:
            continue
        low = entry.lower()
        notes[_norm_url(m.group(0))] = {
            "primary": "primary" in low,
            "snippet": "snippet only" in low or "did not open" in low,
        }
    return notes


def _strip_md(text):
    text = LINK.sub(lambda m: m.group(1), text)
    text = re.sub(r"[*_`>#]+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _sections(body):
    """Yield (h2 title, h3 title or None, text) for each item-bearing part of the body."""
    h2, h3, buf = None, None, []
    out = []

    def flush():
        if h2 and ITEM_SECTIONS.match(h2) and "".join(buf).strip():
            out.append((h2, h3, "\n".join(buf)))

    for line in body.splitlines():
        if line.startswith("## "):
            flush()
            h2, h3, buf = line[3:].strip(), None, []
        elif line.startswith("### "):
            flush()
            h3, buf = line[4:].strip(), []
        else:
            buf.append(line)
    flush()
    return out


def _bullets(text):
    """Top-level bullets of a section with no sub-headings. Each one is an item."""
    items, cur = [], None
    for line in text.splitlines():
        if re.match(r"^[-*] ", line):
            if cur:
                items.append(cur)
            cur = line[2:]
        elif cur is not None and (line.startswith("  ") or not line.strip()):
            cur += "\n" + line
        elif cur is not None:
            items.append(cur)
            cur = None
    if cur:
        items.append(cur)
    return items


def discover_lanes(src):
    lanes = {}
    for account_dir in sorted(p for p in Path(src).iterdir() if p.is_dir()):
        for d in sorted(p for p in account_dir.iterdir() if p.is_dir()):
            if PRIVATE_DIR.search(d.name):
                continue
            m = LANE_DIR.match(d.name)
            if not m:
                if LEGACY_DIR.search(d.name):
                    lanes.setdefault(d, {"letter": "legacy", "slug": d.name, "kind": "auto",
                                         "account": account_dir.name, "legacy": True})
                continue
            rest = m.group("rest")
            kind = "weekly"
            for suf in SUFFIX:
                if rest.endswith("-" + suf):
                    kind, rest = suf, rest[: -len(suf) - 1]
                    break
            lanes.setdefault(d, {"letter": m.group("letter").upper(), "slug": m.group("letter") + "-" + rest,
                                 "kind": kind, "account": account_dir.name})
    return lanes


def load_series(blog):
    """Return {lower-case name or alias: canonical series name} from the section map and the post front matter."""
    names = {}
    mapped = set()
    sec_path = Path(blog) / "_data" / "sections.json"
    if sec_path.is_file():
        for s in json.loads(sec_path.read_text(encoding="utf-8")).get("sections", []):
            canon = s.get("name")
            if not canon:
                continue
            mapped.add(canon)
            for alias in [canon] + list(s.get("series") or []):
                names[alias.lower()] = canon
    for post in sorted((Path(blog) / "_md").glob("*.md")):
        head = post.read_text(encoding="utf-8", errors="replace")[:4000]
        m = re.search(r"^series:[ \t]*(.*)\n((?:[ \t]+-.*\n)*)", head, re.M)
        if not m:
            continue
        vals = [m.group(1)] + [v.strip()[1:] for v in m.group(2).splitlines()]
        for v in vals:
            v = v.strip().strip('"').strip("'")
            if v and v.lower() not in names:
                names[v.lower()] = v
    return names, mapped


def _series_hits(text, series):
    low = text.lower()
    hits = set()
    for alias, canon in series.items():
        if len(alias) < 4:
            continue
        # A one-word series name ("Privacy") is an ordinary word too. It counts only next to "series".
        if " " not in alias and not re.search(r"(?<![a-z])" + re.escape(alias) + r" series\b|\bseries:? "
                                              + re.escape(alias) + r"(?![a-z])", low):
            continue
        if re.search(r"(?<![a-z])" + re.escape(alias) + r"(?![a-z])", low):
            hits.add(canon)
    # "Series Z" is named so in the briefs; "Z overlay" is the lanes' own word for it.
    if re.search(r"\bseries z\b|\bz overlay\b", low):
        for alias, canon in series.items():
            if alias in ("series z", "z"):
                hits.add(canon)
        hits.add(next((c for a, c in series.items() if a == "series z"), "Series Z"))
    return sorted(hits)


def parse_brief(path, lane, series):
    text = path.read_text(encoding="utf-8", errors="replace")
    meta, body = _front_blocks(text)
    notes = _source_notes(meta)
    brief_date = str(meta.get("date") or "")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", brief_date):
        m = re.search(r"(\d{4}-\d{2}-\d{2})", path.name[17:])
        brief_date = m.group(1) if m else path.name[:4] + "-" + path.name[4:6] + "-" + path.name[6:8]
    tier = str(meta.get("tier") or lane["kind"]).lower()
    if tier == "auto":
        tier = "weekly" if "weekly" in path.name else "daily"
    filed = str(meta.get("submitted_at") or "")
    if not filed:
        filed = datetime.strptime(path.name[:16], "%Y%m%dT%H%M%S").isoformat() + "Z"
    parts = []
    for h2, h3, sect in _sections(body):
        if h3:
            parts.append((h2, h3, sect))
        elif WATCH_SECTIONS.match(h2):
            parts.append((h2, None, sect))
        else:
            for b in _bullets(sect):
                parts.append((h2, None, b))
    items = []
    for n, (h2, h3, sect) in enumerate(parts):
        first = next((ln for ln in sect.splitlines() if ln.strip()), "")
        title = _strip_md(h3 or (h2 if WATCH_SECTIONS.match(h2) and not h3 and first.startswith("- ") else first))[:200]
        title = re.sub(r"^\d+\.\s*", "", title)
        if not h3 and WATCH_SECTIONS.match(h2) and title == _strip_md(h2)[:200]:
            title = f"{title}: lane {lane['letter']} {tier}, {brief_date}"
        title = re.sub(r"\s*(→|->)\s*\w+$", "", title).strip()
        full = (h3 or "") + "\n" + sect
        urls = []
        for m in LINK.finditer(full):
            urls.append(m.group(2))
        for m in BARE_URL.finditer(LINK.sub("", full)):
            urls.append(m.group(0))
        seen, clean = set(), []
        for u in urls:
            n = _norm_url(u)
            if n not in seen:
                seen.add(n)
                clean.append(u.rstrip(".,;:"))
        claim = _strip_md(sect)[:600]
        iid = hashlib.sha256(f"{lane['slug']}|{path.name}|{n}|{title}".encode()).hexdigest()[:16]
        items.append({
            "id": iid,
            "lane": lane["letter"],
            "lane_slug": lane["slug"],
            "cadence": tier,
            "date": brief_date,
            "filed_at": filed,
            "section": h2,
            "title": title,
            "claim": claim,
            "sources": [{"url": u, "domain": _domain(u), **notes.get(_norm_url(u), {"primary": False,
                                                                                   "snippet": False})}
                        for u in clean],
            "series": _series_hits(title + " " + claim, series),
            "brief": str(path.name),
            "_full": full,
        })
    if not items and lane.get("legacy"):
        title = str(meta.get("title") or path.stem)[:200]
        full = body
        urls = [m.group(2) for m in LINK.finditer(full)] + [m.group(0) for m in BARE_URL.finditer(LINK.sub("", full))]
        items.append({
            "id": hashlib.sha256(f"{lane['slug']}|{path.name}|legacy".encode()).hexdigest()[:16],
            "lane": "legacy", "lane_slug": lane["slug"], "cadence": tier, "date": brief_date, "filed_at": filed,
            "section": "legacy", "title": _strip_md(title), "claim": _strip_md(body)[:600],
            "sources": [{"url": u.rstrip(".,;:"), "domain": _domain(u), "primary": False, "snippet": False}
                        for u in dict.fromkeys(urls)],
            "series": _series_hits(title + " " + body, series), "brief": str(path.name), "_full": full})
    return items


def supersede(per_brief):
    """One filing per lane, cadence and date (operator 2027-01-01: Cowork's parallel runs filed the same day twice).
    PER_BRIEF is a list of (lane key, brief filename, items). The earliest filename wins: filenames start with
    the filing time. Every item of a later filing becomes "superseded" and points at the kept filing."""
    kept = {}
    for key, name, got in sorted(per_brief, key=lambda x: (x[0], x[1])):
        if not got:
            continue
        slot = (key, got[0]["cadence"], got[0]["date"])
        if slot not in kept:
            kept[slot] = name
            continue
        for it in got:
            it["verdict"] = "superseded"
            it["superseded_by"] = kept[slot]
    return kept


def judge(items):
    first_cite = {}
    for it in sorted(items, key=lambda i: (i["filed_at"], i["id"])):
        full = it.pop("_full")
        if it.get("verdict") == "superseded":
            continue
        reasons = scrub_scan(full)
        if TAIL_SHAPED.search(full):
            reasons.append("tail-shaped identifier")
        if HEX_SHAPED.search(full):
            reasons.append("hex-shaped identifier")
        if reasons:
            it["verdict"] = "withheld"
            it["withheld_reasons"] = sorted(set(reasons))
            continue
        srcs = it["sources"]
        keys = [_norm_url(s["url"]) for s in srcs]
        if FADED_SECTIONS.match(it["section"] or ""):
            it["verdict"] = "faded"
        elif not srcs:
            sec = it["section"] or ""
            it["verdict"] = ("watching" if WATCH_SECTIONS.match(sec) else
                             "legacy" if sec == "legacy" else "unsupported")
        elif all(k in first_cite for k in keys):
            it["verdict"] = "duplicate"
            it["duplicate_of"] = first_cite[keys[0]]
        else:
            domains = {s["domain"] for s in srcs}
            read_in_full = any(not s["snippet"] for s in srcs)
            it["verdict"] = "corroborated" if len(domains) >= 2 and read_in_full else "single source"
        for k in keys:
            first_cite.setdefault(k, it["id"])
    return items


def public_item(it):
    """What the CTDI bot may see. A withheld item keeps only its id, lane, date and reasons."""
    if it["verdict"] == "withheld":
        return {k: it[k] for k in ("id", "lane", "lane_slug", "cadence", "date", "verdict", "withheld_reasons")}
    if it["verdict"] == "superseded":
        return {k: it[k] for k in ("id", "lane", "lane_slug", "cadence", "date", "verdict", "brief", "superseded_by")}
    return {k: v for k, v in it.items() if not k.startswith("_")}


def _period(it):
    d = date.fromisoformat(it["date"])
    if it["cadence"] == "monthly":
        return "monthly", d.strftime("%Y-%m")
    if it["cadence"] == "daily":
        return "daily", d.isoformat()
    monday = d - timedelta(days=d.weekday())
    return "weekly", monday.isoformat()


def build(src, blog, out, since=None):
    series, mapped = load_series(blog)
    lanes = discover_lanes(src)
    items = []
    lane_stats = {}
    per_brief = []
    for d, lane in lanes.items():
        briefs = sorted(d.glob("*.md"))
        st = lane_stats.setdefault(lane["slug"] + "/" + lane["kind"], {
            "lane": lane["letter"], "slug": lane["slug"], "kind": lane["kind"], "account": lane["account"],
            "briefs": 0, "items": 0, "superseded_briefs": 0, "first": None, "last": None})
        for b in briefs:
            got = parse_brief(b, lane, series)
            if since and got and got[0]["date"] < since:
                continue
            st["briefs"] += 1
            st["items"] += len(got)
            day = got[0]["date"] if got else b.name[:4] + "-" + b.name[4:6] + "-" + b.name[6:8]
            st["first"] = min(filter(None, [st["first"], day]))
            st["last"] = max(filter(None, [st["last"], day]))
            items.extend(got)
            per_brief.append((lane["slug"] + "/" + lane["kind"], b.name, got))
    supersede(per_brief)
    for key, name, got in per_brief:
        if got and got[0].get("verdict") == "superseded":
            lane_stats[key]["superseded_briefs"] += 1
    judge(items)
    items.sort(key=lambda i: (i["filed_at"], i["id"]))
    out = Path(out)
    (out / "feed").mkdir(parents=True, exist_ok=False)
    with open(out / "items.jsonl", "w", encoding="utf-8") as f:
        for it in items:
            f.write(json.dumps(public_item(it), ensure_ascii=False) + "\n")
    by_period = defaultdict(list)
    for it in items:
        if it["verdict"] != "superseded":
            by_period[_period(it)].append(public_item(it))
    latest = {}
    for (cad, per), group in sorted(by_period.items()):
        doc = {"schema": SCHEMA, "cadence": cad, "period": per, "items": group,
               "counts": dict(Counter(i["verdict"] for i in group))}
        p = out / "feed" / cad
        p.mkdir(exist_ok=True)
        (p / f"{per}.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        latest[cad] = doc
    for cad, doc in latest.items():
        (out / "feed" / cad / "latest.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1),
                                                         encoding="utf-8")
    (out / "lanes.json").write_text(json.dumps(sorted(lane_stats.values(), key=lambda s: (s["slug"], s["kind"])),
                                               indent=1), encoding="utf-8")
    verdicts = Counter(i["verdict"] for i in items)
    ser = Counter(s for i in items if i["verdict"] != "withheld" for s in i["series"])
    lines = ["# Research digest inventory", "",
             f"Source: `{src}`. Items: {len(items)}. Lanes: {len(lane_stats)}.", "",
             "## Verdicts", ""] + [f"- {k}: {v}" for k, v in verdicts.most_common()] + \
            ["", "## Lanes", ""] + \
            [f"- {s['lane']} `{s['slug']}` {s['kind']}: {s['briefs']} briefs, {s['items']} items, "
             f"{s['first']} to {s['last']}" for s in sorted(lane_stats.values(), key=lambda s: (s['slug'], s['kind']))] + \
            ["", "## Series touched", ""] + \
            [f"- {k}: {v}{'' if k in mapped else ' (not in the section map)'}" for k, v in ser.most_common()] + \
            ["", "## Withheld (ids only)", ""] + \
            [f"- `{i['id']}` lane {i['lane']} {i['date']}: {', '.join(i['withheld_reasons'])}"
             for i in items if i["verdict"] == "withheld"] + \
            ["", "## Superseded filings (a later filing for the same lane, cadence and date; not filed)", ""] + \
            sorted({f"- lane {i['lane']} `{i['lane_slug']}` {i['cadence']} {i['date']}: `{i['brief']}` "
                    f"(kept: `{i['superseded_by']}`)" for i in items if i["verdict"] == "superseded"})
    (out / "INVENTORY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return items, lane_stats


VAULT_DIR = "01-Sources/personal-notes/Series/research-digest"


def _note(it):
    fm = ["---", f"title: {json.dumps(it['title'] or it['id'])}", f"created: {it['filed_at']}",
          "ingest_method: research-digest", f"tags: research-digest,lane-{it['lane'].lower()},{it['verdict'].replace(' ', '-')}",
          f"id: {it['id']}", f"lane: {it['lane']}", f"lane_slug: {it['lane_slug']}", f"cadence: {it['cadence']}",
          f"date: {it['date']}", f"verdict: {it['verdict']}", f"source_brief: {it['brief']}"]
    if it.get("duplicate_of"):
        fm.append(f"duplicate_of: {it['duplicate_of']}")
    if it.get("series"):
        fm.append("series: " + json.dumps(it["series"], ensure_ascii=False))
    fm += ["---", "", f"# {it['title'] or it['id']}", "", it["claim"], "", "## Sources", ""]
    for src in it["sources"]:
        tag = ", ".join(t for t, on in (("primary", src.get("primary")), ("snippet only", src.get("snippet"))) if on)
        fm.append(f"- <{src['url']}>" + (f" ({tag})" if tag else ""))
    if not it["sources"]:
        fm.append("- none cited")
    return "\n".join(fm) + "\n"


class _DryVault:
    """The rehearsal writer: the same paths, under a local folder."""
    def __init__(self, root):
        self.root = Path(root)

    def exists(self, rel):
        return (self.root / rel).exists()

    def create(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "x", encoding="utf-8") as f:
            f.write(text)

    def replace(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def index(self, rel, title, text):
        pass


class _Vault:
    """The vault writer: the platform's own WebDAV client, create-only, and the index when it can be reached."""
    def __init__(self):
        from second_brain import webdav_client
        self.w = webdav_client
        # 2027-01-02: get_conn() is a context manager, not a connection. rresdig2 stored it as one, so all 1,451
        # index calls raised AttributeError (the notes were filed; the daily index scan picks them up). Each call now
        # opens its own connection with `with`, and the run reports how many notes it indexed and skipped.
        self._get_conn = None
        self.indexed = self.index_skipped = 0
        self.index_error = ""
        try:
            from second_brain.index_db import get_conn, index_note
            self._get_conn, self._index = get_conn, index_note
        except Exception as e:  # the daily index scan indexes what this misses
            print(f"   the vault index is not reachable ({type(e).__name__}); the daily index scan indexes the notes")

    def _p(self, rel):
        return f"{self.w.BUSINESS_ROOT}/{rel}"

    def exists(self, rel):
        return self.w.get(self._p(rel)) is not None

    def create(self, rel, text):
        self.w.mkdirs(self._p(rel).rsplit("/", 1)[0])
        self.w.put_create_only(self._p(rel), text)

    def replace(self, rel, text):
        self.w.put(self._p(rel), text)

    def index(self, rel, title, text):
        if self._get_conn is None:
            return
        try:
            with self._get_conn() as conn:
                self._index(conn, self._p(rel), title=title, content=text, tags="research-digest",
                            ingest_method="research-digest")
            self.indexed += 1
        except Exception as e:
            self.index_skipped += 1
            self.index_error = self.index_error or type(e).__name__

    def index_report(self):
        if self._get_conn is None:
            return ""
        why = f"; first error {self.index_error}; the daily index scan indexes the rest" if self.index_skipped else ""
        return f"index: {self.indexed} indexed, {self.index_skipped} skipped{why}"


def file_vault(out, vault, pace=0.0):
    """File every item of the run in OUT except the withheld and superseded ones. Returns (written, already there,
    blocked)."""
    import time
    items = [json.loads(line) for line in open(Path(out) / "items.jsonl", encoding="utf-8")]
    written = present = blocked = 0
    periods = defaultdict(list)
    for it in items:
        if it["verdict"] in ("withheld", "superseded"):
            continue
        cad, per = _period(it)
        rel = f"{VAULT_DIR}/{cad}/{per}/{it['id']}.md"
        periods[(cad, per)].append((it, rel))
        if vault.exists(rel):
            present += 1
            continue
        text = _note(it)
        if scrub_scan(text):
            blocked += 1
            continue
        try:
            vault.create(rel, text)
        except FileExistsError:
            present += 1
            continue
        except Exception as e:
            if type(e).__name__ == "AlreadyExists":
                present += 1
                continue
            raise
        vault.index(rel, it["title"], text)
        written += 1
        if pace:
            time.sleep(pace)
    for (cad, per), group in sorted(periods.items()):
        lines = [f"- [{it['verdict']}] lane {it['lane']} {it['date']}: {it['title']} ({rel.rsplit('/', 1)[1]})"
                 for it, rel in group]
        body = f"# Research digest, {cad} {per}\n\n{len(group)} items.\n\n" + "\n".join(lines) + "\n"
        sha8 = hashlib.sha256(body.encode()).hexdigest()[:8]
        rel = f"{VAULT_DIR}/{cad}/{per}/INDEX-{sha8}.md"
        if not vault.exists(rel):
            head = f"---\ntitle: \"Research digest {cad} {per}\"\ncreated: {group[-1][0]['filed_at']}\n" \
                   "ingest_method: research-digest\n---\n\n"
            if not scrub_scan(body):
                vault.create(rel, head + body)
    counts = Counter(it["verdict"] for it in items)
    vault.replace(f"{VAULT_DIR}/CURRENT.md",
                  "---\ntitle: \"Research digest: current\"\ningest_method: research-digest\n---\n\n"
                  f"# Research digest: current\n\nRun folder: `{Path(out).name}`. Items: {len(items)} "
                  f"({', '.join(f'{k} {v}' for k, v in counts.most_common())}). Withheld items are not filed.\n\n"
                  "Notes are at `<cadence>/<period>/<item id>.md`, with one `INDEX-<sha8>.md` per period.\n")
    return written, present, blocked


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--src", default=DEFAULT_SRC)
    ap.add_argument("--blog", default=DEFAULT_BLOG)
    ap.add_argument("--out", help="a new folder; the run refuses one that exists")
    ap.add_argument("--file-vault", metavar="OUT", help="file a finished run to the vault")
    ap.add_argument("--vault-dry", metavar="DIR", help="with --file-vault: write under DIR, not the vault")
    ap.add_argument("--pace", type=float, default=0.2, help="seconds between vault writes")
    ap.add_argument("--since", help="skip briefs dated before this day (YYYY-MM-DD)")
    a = ap.parse_args(argv)
    if a.file_vault:
        vault = _DryVault(a.vault_dry) if a.vault_dry else _Vault()
        w, p, b = file_vault(a.file_vault, vault, 0.0 if a.vault_dry else a.pace)
        rep = vault.index_report() if hasattr(vault, "index_report") else ""
        print(f"vault: {w} written, {p} already there, {b} refused by the scrub gate" + (f"; {rep}" if rep else ""))
        return 1 if b else 0
    if not a.out:
        ap.error("--out or --file-vault is required")
    if os.path.exists(a.out):
        sys.exit(f"refused: {a.out} exists (each run writes a new folder)")
    items, lanes = build(a.src, a.blog, a.out, a.since)
    c = Counter(i["verdict"] for i in items)
    print(f"{len(items)} items from {sum(s['briefs'] for s in lanes.values())} briefs in {len(lanes)} lanes: "
          + ", ".join(f"{k} {v}" for k, v in c.most_common()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
