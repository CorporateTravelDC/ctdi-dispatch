"""
shared/feed_parse.py -- one feed reader for every consumer of the RSS pool (2026-12-25).

Why: second_brain_rss read only RSS 2.0 <item> elements. Every Atom feed in the pool (each YouTube channel through
the box's RSS-Bridge, the gov.uk accident boards, every CssSelectorBridge page) parsed to zero items and never reached
the vault, with no error. It also sent httpx's default User-Agent, which several government and trade sites refuse
(403), and it fetched every feed back to back, so a run with many news searches drew HTTP 429 from the search host.

This module gives the consumers:
  * FEED_USER_AGENT and FEED_HEADERS: one identifying, browser-compatible User-Agent. Checked from the Pi on
    2026-12-25: it clears the 403s that "corporatetraveldc-dispatch/1.0" and "python-httpx" drew (DOL, FTC, Trains.com,
    OnLabor, Amtrak media, Railway Technology). A feed that still refuses the Pi goes through RSS-Bridge
    (FeedReducerBridge, percentage=100, passes the feed through unchanged).
  * FEED_USER_AGENT_PLAIN: a few hosts refuse the browser-compatible form and accept the plain one (the FAA answers
    403, UASWeekly and Vertical Aviation International drop the connection). RETRY_PLAIN_STATUS says when to try it.
  * parse_feed(): RSS 2.0, RSS 1.0 (RDF), Atom 1.0 (YouTube's media:group description too), JSON Feed 1.x, news
    sitemaps (urlset with news:title) and WordPress's own JSON post list (/wp-json/wp/v2/posts), to one item shape
    {title, link, description, published, kind}, with audio_url added for a podcast enclosure. Odd encodings, a
    byte-order mark or stray leading bytes are repaired. Malformed input returns [] and never raises.
  * bridge_error(): RSS-Bridge reports its own failure as HTTP 200 with one item titled "Bridge returned error ...".
    parse_feed drops that item, so an error page never becomes a note; the caller names it in the log.
  * HostPacer: a minimum gap between two requests to the same host, and a per-run stop for a host that answered 429.
"""
from __future__ import annotations

import html
import json
import re
import time
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

FEED_USER_AGENT = "Mozilla/5.0 (compatible; corporatetraveldc-dispatch/1.0; +https://example.com)"
FEED_USER_AGENT_PLAIN = "corporatetraveldc-dispatch/1.0"
FEED_HEADERS = {
    "User-Agent": FEED_USER_AGENT,
    "Accept": "application/rss+xml, application/atom+xml, application/feed+json, application/json;q=0.9, "
              "application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
}

FEED_HEADERS_PLAIN = {**FEED_HEADERS, "User-Agent": FEED_USER_AGENT_PLAIN}
# A refusal of the agent, not of the request: worth one try with the plain agent. 429 is never retried.
RETRY_PLAIN_STATUS = frozenset({403, 406})

_ATOM = "{http://www.w3.org/2005/Atom}"
_RSS1 = "{http://purl.org/rss/1.0/}"
_RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
_DC = "{http://purl.org/dc/elements/1.1/}"
_CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
_MEDIA = "{http://search.yahoo.com/mrss/}"
_SM = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
_NEWS = "{http://www.google.com/schemas/sitemap-news/0.9}"   # the namespace's published name; nothing is fetched there

FEED_KINDS = ("rss2", "rss1", "atom", "jsonfeed", "newssitemap", "wpjson")
_BRIDGE_ERROR = re.compile(r"^\s*Bridge returned error\b", re.I)
_XML_DECL_ENC = re.compile(rb"""^<\?xml[^>]*?encoding=["']([A-Za-z0-9._-]+)["'][^>]*\?>""")


def _t(el, path: str) -> str:
    return ((el.findtext(path) if el is not None else None) or "").strip()


def _strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


def _item(title: str, link: str, desc: str, published: str, kind: str) -> dict | None:
    if not (title or link):
        return None
    return {"title": title.strip(), "link": link.strip(), "description": _strip_tags(html.unescape(desc))[:2000],
            "published": published.strip(), "kind": kind}


def _atom_link(entry) -> str:
    best = ""
    for ln in entry.findall(f"{_ATOM}link"):
        rel = ln.get("rel", "alternate")
        href = ln.get("href") or ""
        if rel == "alternate" and href:
            return href
        best = best or href
    return best


def _parse_wp_posts(doc: list) -> list[dict]:
    """WordPress REST posts: some sites refuse their RSS address but serve this public list (NBAA does)."""
    def rendered(v) -> str:
        return html.unescape(_strip_tags(str((v or {}).get("rendered") or ""))) if isinstance(v, dict) else ""
    out = []
    for it in doc:
        if not (isinstance(it, dict) and isinstance(it.get("title"), dict) and it.get("link")):
            continue
        when = str(it.get("date_gmt") or "")
        x = _item(rendered(it["title"]), str(it["link"]), rendered(it.get("excerpt")), f"{when}Z" if when else "", "wpjson")
        if x:
            out.append(x)
    return out


def _parse_json_feed(data: bytes) -> list[dict]:
    try:
        doc = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return []
    if isinstance(doc, list):
        return _parse_wp_posts(doc)
    if not isinstance(doc, dict) or "jsonfeed.org" not in str(doc.get("version", "")):
        return []
    out = []
    for it in doc.get("items") or []:
        if not isinstance(it, dict):
            continue
        x = _item(str(it.get("title") or ""), str(it.get("url") or it.get("external_url") or ""),
                  str(it.get("summary") or it.get("content_text") or it.get("content_html") or ""),
                  str(it.get("date_published") or it.get("date_modified") or ""), "jsonfeed")
        if x:
            out.append(x)
    return out


def _root(data: bytes):
    """The XML root, or None. A plain parse first; if that fails, decode by the declared encoding (expat cannot read
    a multi-byte one such as EUC-KR or Shift_JIS), drop control characters XML forbids, and parse the text."""
    try:
        return ET.fromstring(data)
    except (ET.ParseError, ValueError, LookupError):
        pass
    m = _XML_DECL_ENC.match(data)
    try:
        text = data.decode(m.group(1).decode("ascii") if m else "utf-8", errors="replace")
    except LookupError:
        text = data.decode("utf-8", errors="replace")
    text = re.sub(r"^<\?xml[^>]*\?>", "", text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    try:
        return ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return None


def bridge_error(data: bytes) -> bool:
    """True when the document is RSS-Bridge's own error report (served with HTTP 200)."""
    return b"Bridge returned error" in (data or b"")[:20000]


def parse_feed(data: bytes) -> list[dict]:
    """Every item of a feed document (FEED_KINDS), in the document's order. [] on junk or on a bridge error report."""
    return [it for it in _parse(data) if not _BRIDGE_ERROR.match(it["title"])]


def _parse(data: bytes) -> list[dict]:
    data = (data or b"").removeprefix(b"\xef\xbb\xbf").lstrip()
    if data[:1] in (b"{", b"["):
        return _parse_json_feed(data)
    if data[:1] != b"<" and data[:2] not in (b"\xff\xfe", b"\xfe\xff"):
        cut = data.find(b"<?xml", 0, 2000)          # stray bytes (a PHP notice, for example) before the document
        if cut < 0:
            return []
        data = data[cut:]
    root = _root(data)
    if root is None:
        return []
    out: list[dict] = []
    tag = root.tag
    if tag == f"{_ATOM}feed" or tag == "feed":
        ns = _ATOM if tag.startswith("{") else ""
        # SEC EDGAR company feeds title every entry "8-K - Current report"; the company is only in the feed's header.
        who = _t(root, f"{ns}company-info/{ns}conformed-name")
        for e in root.findall(f"{ns}entry"):
            desc = (_t(e, f"{ns}summary") or _t(e, f"{ns}content")
                    or _t(e, f"{_MEDIA}group/{_MEDIA}description"))
            title = _t(e, f"{ns}title")
            x = _item(f"{who}: {title}" if who and title else title, _atom_link(e) if ns else _t(e, "link"), desc,
                      _t(e, f"{ns}published") or _t(e, f"{ns}updated"), "atom")
            if x:
                out.append(x)
        return out
    if tag == f"{_RDF}RDF":
        for it in root.findall(f"{_RSS1}item"):
            x = _item(_t(it, f"{_RSS1}title"), _t(it, f"{_RSS1}link") or it.get(f"{_RDF}about", ""),
                      _t(it, f"{_RSS1}description"), _t(it, f"{_DC}date"), "rss1")
            if x:
                out.append(x)
        return out
    if tag == f"{_SM}urlset":
        for u in root.findall(f"{_SM}url"):
            n = u.find(f"{_NEWS}news")
            if n is None:
                continue                             # an ordinary sitemap has no titles; RSS-Bridge reads those
            x = _item(_t(n, f"{_NEWS}title"), _t(u, f"{_SM}loc"), _t(n, f"{_NEWS}keywords"),
                      _t(n, f"{_NEWS}publication_date"), "newssitemap")
            if x and x["title"]:
                out.append(x)
        return out
    for it in root.findall(".//item"):
        desc = _t(it, "description") or _t(it, f"{_CONTENT}encoded")
        x = _item(_t(it, "title"), _t(it, "link") or _t(it, "guid"), desc,
                  _t(it, "pubDate") or _t(it, f"{_DC}date"), "rss2")
        if x:
            enc = it.find("enclosure")
            if enc is not None and enc.get("type", "").startswith(("audio/", "video/")) and enc.get("url"):
                x["audio_url"] = enc.get("url")
            out.append(x)
    return out


class HostPacer:
    """A minimum gap between two requests to one host, and a per-run stop for a host that answered 429.

    gap_s: the default gap. slow_hosts: hosts with a longer gap.
    The clock and sleep are injectable for tests."""

    def __init__(self, gap_s: float = 2.0, slow_hosts: dict[str, float] | None = None,
                 clock=time.monotonic, sleep=time.sleep):
        self.gap_s = gap_s
        self.slow_hosts = dict(slow_hosts or {})
        self._last: dict[str, float] = {}
        self._stopped: set[str] = set()
        self._clock, self._sleep = clock, sleep

    @staticmethod
    def host(url: str) -> str:
        try:
            return (urlsplit(url).hostname or "").lower()
        except ValueError:
            return ""

    def stopped(self, url: str) -> bool:
        return self.host(url) in self._stopped

    def wait(self, url: str) -> None:
        h = self.host(url)
        gap = self.slow_hosts.get(h, self.gap_s)
        last = self._last.get(h)
        if last is not None:
            left = gap - (self._clock() - last)
            if left > 0:
                self._sleep(left)
        self._last[h] = self._clock()

    def note_status(self, url: str, status: int) -> None:
        if status == 429:
            self._stopped.add(self.host(url))
