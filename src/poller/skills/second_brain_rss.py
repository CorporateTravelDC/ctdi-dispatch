"""
second_brain_rss -- RSS/Atom poller feeding corporatetraveldc/00-Inbox/rss/
in the second-brain vault.

2026-07-28: no longer a no-op. Seeded from shared.rss_catalog.all_feed_urls()
-- the same built-in catalog (all categories, including advanced_air_mobility
/ the FAA UTM feeds) and operator-added custom feeds (user_rss_feeds.json)
that the PWA Intel tab shows and churns on. Operator request: churn on "the
existing intel and anything added to the dispatch's rss pool" -- since this
reads the shared catalog live on every run rather than a static copy, any
feed added via the PWA or the built-in catalog going forward is picked up
automatically, no re-seeding needed.

Config:
  SECOND_BRAIN_RSS_FEEDS in dispatch.env -- optional comma-separated EXTRA
  feed URLs, additive on top of the shared catalog (not a replacement for
  it). Leave unset if the shared catalog covers everything you want ingested.

  NEWS_LANES_ENABLED=1 -- also collect the news lanes (shared.news_lanes: GDELT
  world news, exchange filings, court opinions), write them for the Intel tab
  and file each one here. Off by default.

2026-12-25: every feed kind is read by shared.feed_parse (stdlib only, no new
pip dependency). Before that only RSS 2.0 parsed, and every Atom feed was lost.
"""
import hashlib
import json
import logging
import os
import time
from pathlib import Path

import httpx

from second_brain import webdav_client
from second_brain.index_db import get_conn, index_note
from second_brain.scrub_gate import ScrubGateBlocked, gate
from shared.feed_parse import (
    FEED_HEADERS, FEED_HEADERS_PLAIN, RETRY_PLAIN_STATUS, HostPacer, bridge_error, parse_feed,
)
from shared.rss_catalog import redact_feed_url

log = logging.getLogger(__name__)

SKILL_NAME = "second-brain-rss"

# Cap per-feed, per-run item count -- avoids flooding the inbox the first
# time a feed with years of backlog gets configured.
_MAX_ITEMS_PER_FEED = 10
_MAX_REDIRECTS = 3
# The unit stops this run at 900 s (TimeoutStartSec), and a stopped run loses its index rows although its notes are in
# the vault. So the feed loop, the lane fetch and the lane filing each stop by themselves before that. The next run
# goes quickly past what is already filed and takes the rest.
_FEEDS_UNTIL_S, _LANE_FETCH_UNTIL_S, _LANE_FILE_UNTIL_S = 540, 640, 800
# 2026-12-30: the feed loop started at feed 0 each run and stopped at _FEEDS_UNTIL_S, so the same tail of the list
# (53-106 of 143 feeds on 12-30) was never read, though the log said it would wait for the next run. A saved cursor
# now starts each run at the first feed the last run did not reach.
_CURSOR = Path(os.getenv("SECOND_BRAIN_RSS_CURSOR", "/var/lib/corporatetraveldc/skill-state/second-brain-rss-cursor.json"))


def _cursor_load(n_feeds: int) -> int:
    try:
        c = int(json.loads(_CURSOR.read_text()).get("next", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0
    return c % n_feeds if n_feeds and c > 0 else 0


def _cursor_save(nxt: int) -> None:
    try:
        _CURSOR.parent.mkdir(parents=True, exist_ok=True)
        tmp = _CURSOR.with_suffix(".tmp")
        tmp.write_text(json.dumps({"next": int(nxt)}))
        os.replace(tmp, _CURSOR)
    except OSError as e:                     # a lost cursor only means the next run starts at feed 0 again
        log.warning("%s: cursor not saved (%s)", SKILL_NAME, type(e).__name__)


def _fetch(url: str) -> httpx.Response:
    """GET a feed. A few hosts refuse the browser-compatible agent (403, 406 or a dropped connection) and accept the
    plain one, so such a refusal gets one more try with that agent."""
    try:
        resp = _get(url, FEED_HEADERS)
        if resp.status_code not in RETRY_PLAIN_STATUS:
            return resp
    except (httpx.RemoteProtocolError, httpx.ReadError):
        pass
    return _get(url, FEED_HEADERS_PLAIN)


def _get(url: str, headers: dict) -> httpx.Response:
    """GET a feed, following at most _MAX_REDIRECTS redirects (2026-11-18: several feeds moved
    behind 301/302 and were silently skipped). A redirect may upgrade http->https or stay on
    https; a downgrade to http or any other scheme is refused."""
    current = url
    for _ in range(_MAX_REDIRECTS + 1):
        resp = httpx.get(current, timeout=20, follow_redirects=False, headers=headers)
        if resp.status_code not in (301, 302, 303, 307, 308):
            return resp
        loc = resp.headers.get("location", "")
        nxt = httpx.URL(current).join(loc)
        if nxt.scheme != "https" and not (nxt.scheme == "http" == httpx.URL(current).scheme):
            raise httpx.HTTPError(f"redirect to {nxt.scheme}:// refused ({redact_feed_url(current)} -> {redact_feed_url(str(nxt))})")
        if httpx.URL(current).scheme == "https" and nxt.scheme != "https":
            raise httpx.HTTPError(f"redirect downgrade refused ({redact_feed_url(current)} -> {redact_feed_url(str(nxt))})")
        log.info("%s: %s redirects (%d) to %s", SKILL_NAME, redact_feed_url(current), resp.status_code,
                 redact_feed_url(str(nxt)))
        current = str(nxt)
    raise httpx.HTTPError(f"more than {_MAX_REDIRECTS} redirects from {redact_feed_url(url)}")


def _feed_urls() -> list[str]:
    from shared.rss_catalog import all_feed_urls

    urls = list(all_feed_urls())
    raw = os.getenv("SECOND_BRAIN_RSS_FEEDS", "").strip()
    for u in (u.strip() for u in raw.split(",") if u.strip()):
        if u not in urls:
            urls.append(u)
    return urls


def _parse_rss_items(xml_bytes: bytes) -> list[dict]:
    """2026-12-25: every feed kind through shared.feed_parse (RSS 2.0, RSS 1.0, Atom, JSON Feed). Before this, only
    RSS 2.0 <item> parsed: each Atom feed (YouTube through RSS-Bridge, gov.uk, CssSelectorBridge pages) gave zero
    items and never reached the vault, with no log line. The keys stay as before (pubDate) for the writer below."""
    return [{"title": it["title"], "link": it["link"], "description": it["description"],
             "pubDate": it["published"], "kind": it["kind"]} for it in parse_feed(xml_bytes)]


def _file_item(conn, it: dict, front: dict[str, str]) -> bool | None:
    """Write one item to 00-Inbox/rss/ and index it. True = written, False = already there, None = the scrub gate
    refused it. front: the front-matter lines that come before ingest_method."""
    link = redact_feed_url(it["link"])
    try:
        body = gate(f"{it['title']}\n\n{it['description']}\n\n{link}", source=SKILL_NAME)
    except ScrubGateBlocked as e:
        log.error("%s: item BLOCKED by scrub gate: %s", SKILL_NAME, e)
        return None
    item_id = hashlib.sha256((it["link"] or it["title"]).encode()).hexdigest()[:16]
    rel_path = f"{webdav_client.BUSINESS_ROOT}/00-Inbox/rss/{item_id}.md"
    if webdav_client.get(rel_path) is not None:
        return False
    head = "".join(f"{k}: {v}\n" for k, v in front.items())
    note = f"---\n{head}ingest_method: rss\ntriaged: false\n---\n\n# {it['title']}\n\n{body}\n"
    webdav_client.put(rel_path, note)
    index_note(conn, rel_path, title=it["title"], content=note, tags="rss,untriaged", ingest_method="rss")
    return True


def _catalog_names() -> dict[str, tuple[str, str]]:
    """{url: (category, name)} of the built-in catalog. The news lanes match these feeds only, never an operator's
    own or private feed."""
    from shared.rss_catalog import _RSS_CATALOG
    return {f["url"]: (cat, f["name"]) for cat, feeds in _RSS_CATALOG.items() for f in feeds}


def _news_lanes(conn, lanes, pacer: HostPacer, started: float) -> None:
    """The lane feeds and GDELT, then the file for the Intel tab, then one vault note per new item."""
    from shared import news_lanes
    until = started + _LANE_FETCH_UNTIL_S
    failed: list[str] = []
    for name, url, direct in ([(n, u, True) for n, u in news_lanes.DIRECT_FEEDS]
                              + [(n, u, False) for n, u in news_lanes.WORLD_FEEDS]):
        if time.monotonic() > until:
            failed.append("the rest (out of time)")
            break
        if pacer.stopped(url):
            failed.append(f"{name} (429)")
            continue
        pacer.wait(url)
        try:
            resp = _fetch(url)
            pacer.note_status(url, resp.status_code)
            resp.raise_for_status()
            items = parse_feed(resp.content)
        except Exception as e:  # noqa: BLE001 -- one feed never stops the others
            failed.append(f"{name} ({type(e).__name__})")
            continue
        for it in items:
            if direct:
                lanes.add_direct(it, name)
            else:
                lanes.add_news(it, name)
    note = "GDELT not read"
    try:
        with httpx.Client(timeout=30, headers=FEED_HEADERS_PLAIN) as client:
            def get(url: str) -> tuple[int, bytes]:
                r = client.get(url)
                return r.status_code, r.content
            note = lanes.read_gdelt(get, until)
    except httpx.HTTPError as e:
        note = f"GDELT stopped: {type(e).__name__}"
    lanes.save()                                    # the Intel tab has the items even if the filing below is cut off
    filed = 0
    for it in lanes.unfiled():
        if time.monotonic() > started + _LANE_FILE_UNTIL_S:
            break
        front = {"source_feed": it["source"].replace("\n", " "), "pub_date": it["published"],
                 "news_lane": f"{it['lane']} ({it['category']})"}
        if it["via"] == "gdelt":
            front["found_through"] = news_lanes.GDELT_CITE
        if _file_item(conn, {**it, "description": it["summary"]}, front):
            filed += 1
        it["filed"] = True
    lanes.save()
    log.info("%s: news lanes: new %s; %d filed, %d wait for the next run; %s", SKILL_NAME,
             ", ".join(f"{k} {n}" for k, n in sorted(lanes.new.items())) or "none", filed, len(lanes.unfiled()), note)
    if lanes.dropped:
        log.warning("%s: news lanes over the per-run limit, not kept: %s", SKILL_NAME,
                    ", ".join(f"{k} {n}" for k, n in sorted(lanes.dropped.items())))
    if failed:
        log.warning("%s: news lane feeds not read: %s", SKILL_NAME, ", ".join(failed))


def main() -> None:
    started = time.monotonic()
    feeds = _feed_urls()

    if not feeds:
        log.info(
            "%s: no feeds configured (SECOND_BRAIN_RSS_FEEDS empty) -- "
            "awaiting operator input, no-op", SKILL_NAME,
        )
        return

    written = 0
    # 2026-12-25: a gap between two requests to one host, and no more requests to a host that answered 429 in this
    # run (a burst of news searches drew 429). Each feed that yields nothing is counted and named (masked) at the
    # end, so a dropped feed kind can never again disappear without a log line.
    pacer = HostPacer()
    empty: list[str] = []
    kinds: dict[str, int] = {}
    lanes = None
    if os.getenv("NEWS_LANES_ENABLED", "0") == "1":
        from shared.news_lanes import Collector
        lanes, names = Collector(), _catalog_names()

    start = _cursor_load(len(feeds))
    order = feeds[start:] + feeds[:start]
    reached = len(order)
    with get_conn() as conn:
        for n, url in enumerate(order):
            if time.monotonic() > started + _FEEDS_UNTIL_S:
                log.warning("%s: out of time; %d of %d feeds wait for the next run (it starts there)", SKILL_NAME,
                            len(order) - n, len(order))
                reached = n
                break
            if pacer.stopped(url):
                log.info("%s: skipped %s (its host answered 429 earlier in this run)", SKILL_NAME, redact_feed_url(url))
                continue
            pacer.wait(url)
            try:
                resp = _fetch(url)
                pacer.note_status(url, resp.status_code)
                resp.raise_for_status()
                if bridge_error(resp.content):
                    log.warning("%s: RSS-Bridge could not read %s", SKILL_NAME, redact_feed_url(url))
                items = _parse_rss_items(resp.content)
            except Exception as e:
                log.warning("%s: failed to fetch/parse %s: %s", SKILL_NAME, redact_feed_url(url), type(e).__name__)
                continue
            if not items:
                empty.append(redact_feed_url(url))
            for it in items[:1]:
                kinds[it["kind"]] = kinds.get(it["kind"], 0) + 1

            for it in items[:_MAX_ITEMS_PER_FEED]:
                if _file_item(conn, it, {"source_feed": redact_feed_url(url), "pub_date": it["pubDate"]}):
                    written += 1
            if lanes and url in names:
                category, name = names[url]
                for it in items:
                    lanes.add_news({**it, "published": it["pubDate"]}, name, own_category=category)

        _cursor_save((start + reached) % len(feeds))
        log.info("%s: %d new items written to 00-Inbox/rss/; feeds by kind %s", SKILL_NAME, written,
                 ", ".join(f"{k} {n}" for k, n in sorted(kinds.items())) or "none")
        if empty:
            log.warning("%s: %d feed(s) returned no items this run: %s", SKILL_NAME, len(empty), ", ".join(empty))
        if lanes:
            try:
                _news_lanes(conn, lanes, pacer, started)
            except Exception as e:  # noqa: BLE001 -- the feed run above is already done and stays good
                log.error("%s: news lanes failed: %s: %s", SKILL_NAME, type(e).__name__, str(e)[:200])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
