"""common/frontmatter.py -- one front-matter title rule for every note the platform writes (operator 2026-12-23).

Operator: "a background sweep of everything that creates files and make sure that it now has that front matter
logic, including the context-derived placeholder titles, across the entire platform."

The 2026-12-21 rule (common.governance.prepare_contribution) gave every contribution a title: a real one, or the
placeholder draft.<task>.<UTC stamp>. This module is that rule for every writer, and the placeholder is now
context-derived. When a note has no title, the title comes from, in order:

  1. the front matter's own `title:` (kept untouched when it is real),
  2. the first `# ` heading,
  3. a caller hint (for example the source file's name),
  4. the front matter's `subject:`, `summary:` or `description:`,
  5. the first sentence of the body,
  6. draft.<task>.<UTC stamp> -- the 12-21 placeholder, only when nothing above is usable.

A derived title is cleaned (Markdown marks and links removed, whitespace folded), capped at TITLE_CAP characters on a
word boundary, and marked `title_generated: true`, so it can be found and renamed. A candidate that looks like
personal data (an email address, a phone number, a street address, an IP address) is never used: the next candidate
is tried. A real title is never replaced. The body below the front matter is never changed.
"""
from __future__ import annotations

import json
import re
import time

TITLE_CAP = 120                 # well inside the 200-character shape rule (contribution.title.length)
PLACEHOLDER_PREFIX = "draft"

_FM = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.S)
_PII = (
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),                       # email
    re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)"),      # phone
    re.compile(r"\b\d{1,6}\s+(?:[A-Z][a-z]+\s+){1,3}(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Boulevard|Dr|Drive|"
               r"Ln|Lane|Ct|Court|Way|Pl|Place|Pkwy|Parkway|Hwy|Highway)\b\.?", re.I),    # street address
    re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),                                           # IPv4
    re.compile(r"\b(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}\b", re.I),                        # IPv6
)


def placeholder_title(task: str | None, now: float | None = None) -> str:
    """draft.<task>.<YYYYMMDDTHHMMSSZ>; draft.untitled.<stamp> without a task (the 2026-12-21 placeholder)."""
    now = time.time() if now is None else now
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    return f"{PLACEHOLDER_PREFIX}.{(task or '').strip() or 'untitled'}.{stamp}"


def split(text: str) -> tuple[str | None, str]:
    """(front matter text without the --- lines, or None; the body after it)."""
    m = _FM.match(text or "")
    if not m:
        return None, text or ""
    return m.group(1), text[m.end():]


def field(fm: str | None, key: str) -> str | None:
    if not fm:
        return None
    m = re.search(rf"^{re.escape(key)}:[ \t]*(.*)$", fm, re.M)
    if not m:
        return None
    v = m.group(1).strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        try:
            v = json.loads(v) if v[0] == '"' else v[1:-1]
        except ValueError:
            v = v[1:-1]
    return v.strip() or None


def looks_personal(s: str) -> bool:
    return any(p.search(s or "") for p in _PII)


def clean(s: str, cap: int = TITLE_CAP) -> str:
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", s or "")          # images
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)              # links -> their text
    s = re.sub(r"https?://\S+", " ", s)
    s = re.sub(r"[`*_~>#|]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" -:;,.")
    if len(s) > cap:
        cut = s[:cap]
        s = (cut[:cut.rfind(" ")] if " " in cut else cut).rstrip(" -:;,.") + "…"
    return s


def _sentences(body: str):
    """The first sentence of each prose paragraph, in order. Headings are not sentences (the heading is its own
    candidate), so a skipped personal-looking heading never hides the sentence after it."""
    for block in re.split(r"\n\s*\n", body):
        b = "\n".join(ln for ln in block.splitlines() if not ln.lstrip().startswith("#")).strip()
        if not b or b.startswith(("|", "```", "---", "<!--", "!")) or re.fullmatch(r"[-*\s]+", b):
            continue
        b = re.sub(r"^\s*(?:[-*+]|\d+\.)\s+", "", b.splitlines()[0])
        m = re.match(r"(.+?[.!?])(?:\s|$)", b)
        yield (m.group(1) if m else b)


def _first_sentence(body: str) -> str | None:
    return next(_sentences(body), None)


def derive_title(text: str, task: str | None = None, now: float | None = None, hint: str | None = None,
                 fallback: bool = True) -> tuple[str | None, bool]:
    """(title, generated). generated is False only for a real front-matter title. With fallback=False, returns
    (None, True) when nothing usable is found instead of the placeholder."""
    fm, body = split(text)
    real = field(fm, "title")
    if real:
        return real, False
    cands = []
    m = re.search(r"^#[ \t]+(.+?)[ \t]*#*[ \t]*$", body, re.M)
    if m:
        cands.append(m.group(1))
    if hint:
        cands.append(re.sub(r"[-_]+", " ", hint))
    for k in ("subject", "summary", "description"):
        v = field(fm, k)
        if v:
            cands.append(v)
    cands.extend(_sentences(body))
    for c in cands:
        if looks_personal(c):
            continue
        t = clean(c)
        if len(t) >= 3 and not looks_personal(t):
            return t, True
    return (placeholder_title(task, now) if fallback else None), True


def ensure_title(text: str, task: str | None = None, now: float | None = None, hint: str | None = None) -> str:
    """The note with a front-matter title. Unchanged when it already has a real one. Otherwise `title:` and
    `title_generated: true` go first in the existing front matter, or in a new block before the body. The body is
    never changed."""
    if not isinstance(text, str):
        return text
    fm, body = split(text)
    if field(fm, "title"):
        return text
    title, _ = derive_title(text, task=task or field(fm, "ingest_method") or field(fm, "task"), now=now, hint=hint)
    head = [f"title: {json.dumps(title, ensure_ascii=False)}", "title_generated: true"]
    if fm is None:
        return "---\n" + "\n".join(head) + "\n---\n\n" + text
    kept = [ln for ln in fm.split("\n") if not re.match(r"^(title|title_generated):", ln)]
    return "---\n" + "\n".join(head + kept) + "\n---\n" + body


def needs_title(text: str) -> bool:
    fm, _ = split(text or "")
    return not field(fm, "title")
