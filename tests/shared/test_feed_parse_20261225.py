"""shared.feed_parse, shared.news_lanes and their use by second_brain_rss and the runner (2026-12-25).

The defect these tests hold: second_brain_rss parsed only RSS 2.0 <item>, so every Atom feed in the pool (YouTube
through RSS-Bridge, gov.uk, CssSelectorBridge pages) reached the vault as zero items with no log line. Synthetic
feeds only (example.com).
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from shared.feed_parse import (  # noqa: E402
    FEED_HEADERS, FEED_HEADERS_PLAIN, FEED_USER_AGENT, HostPacer, bridge_error, parse_feed,
)

RSS2 = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>One</title><link>https://feeds.example.com/1</link><description>&lt;p&gt;Body&lt;/p&gt;</description>
<pubDate>Thu, 24 Dec 2026 10:00:00 +0000</pubDate></item>
<item><title></title><link></link></item></channel></rss>"""

RSS1 = b"""<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/"
 xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel rdf:about="https://feeds.example.com/"><title>T</title></channel>
<item rdf:about="https://feeds.example.com/r1"><title>RDF item</title><link>https://feeds.example.com/r1</link>
<description>Text</description><dc:date>2026-12-24T10:00:00Z</dc:date></item></rdf:RDF>"""

ATOM_YT = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">
<title>Channel</title>
<entry><title>Video</title><link rel="alternate" href="https://video.example.com/watch?v=abc"/>
<published>2026-12-24T10:00:00+00:00</published>
<media:group><media:description>What the video covers</media:description></media:group></entry>
<entry><title>Page item</title><link href="https://feeds.example.com/p2"/><updated>2026-12-23T09:00:00Z</updated>
<summary>Summary text</summary></entry></feed>"""

JSONFEED = json.dumps({"version": "https://jsonfeed.org/version/1.1", "title": "T", "items": [
    {"id": "1", "url": "https://feeds.example.com/j1", "title": "JSON item", "content_text": "Text",
     "date_published": "2026-12-24T10:00:00Z"}]}).encode()


def test_rss2():
    items = parse_feed(RSS2)
    assert [i["title"] for i in items] == ["One"]
    assert items[0]["kind"] == "rss2" and items[0]["description"] == "Body"
    assert items[0]["published"].startswith("Thu, 24 Dec 2026")


def test_rss1_rdf():
    items = parse_feed(RSS1)
    assert items == [{"title": "RDF item", "link": "https://feeds.example.com/r1", "description": "Text",
                      "published": "2026-12-24T10:00:00Z", "kind": "rss1"}]


def test_atom_including_youtube_media_description():
    items = parse_feed(ATOM_YT)
    assert [i["kind"] for i in items] == ["atom", "atom"]
    assert items[0]["link"] == "https://video.example.com/watch?v=abc"
    assert items[0]["description"] == "What the video covers"
    assert items[1]["link"] == "https://feeds.example.com/p2" and items[1]["published"] == "2026-12-23T09:00:00Z"


def test_json_feed():
    items = parse_feed(JSONFEED)
    assert items[0]["title"] == "JSON item" and items[0]["kind"] == "jsonfeed"


def test_junk_never_raises():
    for junk in (b"", b"<html><body>not a feed</body></html>", b"{not json", b'{"version": "other"}', b"<rss"):
        assert parse_feed(junk) == []


def test_user_agent_identifies_and_is_browser_compatible():
    assert FEED_USER_AGENT.startswith("Mozilla/5.0 (compatible; corporatetraveldc-dispatch/")
    assert FEED_HEADERS["User-Agent"] == FEED_USER_AGENT and "atom" in FEED_HEADERS["Accept"]


def test_pacer_gap_per_host_and_429_stop():
    t = [100.0]
    slept = []
    p = HostPacer(gap_s=2.0, slow_hosts={"search.example.com": 6.0},
                  clock=lambda: t[0], sleep=lambda s: (slept.append(round(s, 3)), t.__setitem__(0, t[0] + s)))
    p.wait("https://search.example.com/a")
    p.wait("https://feeds.example.com/x")          # another host: no wait
    p.wait("https://search.example.com/b")          # same host at once: waits the slow gap
    assert slept == [6.0]
    p.note_status("https://search.example.com/b", 429)
    assert p.stopped("https://search.example.com/c") and not p.stopped("https://feeds.example.com/x")


def test_news_sitemap_and_wordpress_posts():
    sm = b"""<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
    xmlns:n="http://www.google.com/schemas/sitemap-news/0.9"><url><loc>https://feeds.example.com/s1</loc><n:news>
    <n:publication_date>2026-12-24T10:00:00Z</n:publication_date><n:title>Sitemap item</n:title></n:news></url>
    <url><loc>https://feeds.example.com/plain</loc></url></urlset>"""
    assert [(i["title"], i["link"], i["kind"]) for i in parse_feed(sm)] == [
        ("Sitemap item", "https://feeds.example.com/s1", "newssitemap")]
    wp = json.dumps([{"title": {"rendered": "A &#038; B"}, "link": "https://feeds.example.com/w1",
                      "date_gmt": "2026-12-24T10:00:00", "excerpt": {"rendered": "<p>Text</p>"}}]).encode()
    assert parse_feed(wp) == [{"title": "A & B", "link": "https://feeds.example.com/w1", "description": "Text",
                               "published": "2026-12-24T10:00:00Z", "kind": "wpjson"}]


def test_a_multibyte_encoding_and_stray_leading_bytes_still_parse():
    doc = ('<?xml version="1.0" encoding="euc-kr"?><rss><channel><item><title>\ud55c\uad6d</title>'
           '<link>https://feeds.example.com/k</link></item></channel></rss>').encode("euc-kr")
    assert parse_feed(doc)[0]["title"] == "\ud55c\uad6d"
    assert len(parse_feed(b"Notice: something\n" + RSS2)) == 1


def test_filing_feed_names_the_company_and_shows_readable_text():
    doc = b"""<feed xmlns="http://www.w3.org/2005/Atom"><company-info><conformed-name>EXAMPLE CO</conformed-name>
    </company-info><entry><title>8-K - Current report</title><link href="https://feeds.example.com/f"/>
    <updated>2026-12-22T10:00:00-05:00</updated><summary type="html">&amp;lt;b&amp;gt;Filed:&amp;lt;/b&amp;gt; 2026-12-22</summary>
    </entry></feed>"""
    it = parse_feed(doc)[0]
    assert it["title"] == "EXAMPLE CO: 8-K - Current report" and it["description"] == "Filed: 2026-12-22"


def test_a_bridge_error_report_is_never_an_item():
    doc = ATOM_YT.replace(b"<title>Video</title>", b"<title>Bridge returned error 0! (20812)</title>")
    assert bridge_error(doc) and [i["title"] for i in parse_feed(doc)] == ["Page item"]
    assert not bridge_error(ATOM_YT)


def _skill(monkeypatch):
    monkeypatch.setenv("NEXTCLOUD_ADMIN_USER", "test-placeholder")
    import importlib
    try:
        return importlib.import_module("poller.skills.second_brain_rss")
    except Exception as e:  # noqa: BLE001 -- the skill's imports need the second_brain env
        import pytest
        pytest.skip(f"second_brain_rss not importable here: {e}")


def test_the_poller_tries_the_plain_agent_once_after_a_refusal(monkeypatch):
    import httpx
    mod = _skill(monkeypatch)
    sent = []

    def get(url, headers, **kw):
        sent.append(headers["User-Agent"])
        if len(sent) == 1:
            if "drop" in url:
                raise httpx.RemoteProtocolError("closed")
            return httpx.Response(403)
        return httpx.Response(200, content=RSS2)
    monkeypatch.setattr(mod.httpx, "get", get)
    for url in ("https://feeds.example.com/a", "https://drop.example.com/a"):
        sent.clear()
        assert mod._fetch(url).status_code == 200
        assert sent == [FEED_USER_AGENT, FEED_HEADERS_PLAIN["User-Agent"]]
    monkeypatch.setattr(mod.httpx, "get", lambda url, headers, **kw: sent.append(1) or httpx.Response(429))
    sent.clear()
    assert mod._fetch("https://feeds.example.com/a").status_code == 429 and len(sent) == 1


class _Vault:
    BUSINESS_ROOT = "root"

    def __init__(self):
        self.notes = {}

    def get(self, p):
        return self.notes.get(p)

    def put(self, p, text):
        self.notes[p] = text


def _run(monkeypatch, tmp_path, enabled: str, feeds: dict):
    """One poller run: feeds {url: bytes}; the first URL is the only catalog feed. Returns (vault, news_lanes)."""
    import contextlib

    import httpx
    from shared import news_lanes, rss_catalog
    mod, vault = _skill(monkeypatch), _Vault()
    first = next(iter(feeds))
    monkeypatch.setattr(news_lanes, "ITEMS_PATH", tmp_path / "items.json")
    monkeypatch.setattr(news_lanes, "CONTEXT_PATH", tmp_path / "ctx.json")
    monkeypatch.setattr(news_lanes, "DIRECT_FEEDS", [("Filings", "https://filings.example.com/x")])
    monkeypatch.setattr(news_lanes, "WORLD_FEEDS", [("World", "https://world.example.com/x")])
    monkeypatch.setattr(news_lanes.Collector, "read_gdelt", lambda self, get, until: "GDELT stub")
    monkeypatch.setattr(rss_catalog, "_RSS_CATALOG", {"aviation": [{"name": "Cat", "url": first}]})
    monkeypatch.setattr(mod, "webdav_client", vault)
    monkeypatch.setattr(mod, "_feed_urls", lambda: list(feeds)[:2])
    monkeypatch.setattr(mod, "_fetch", lambda url: httpx.Response(200, content=feeds.get(url, b""),
                                                                  request=httpx.Request("GET", url)))
    monkeypatch.setattr(mod, "get_conn", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(mod, "index_note", lambda *a, **k: None)
    monkeypatch.setattr(mod, "HostPacer", lambda: HostPacer(gap_s=0))
    monkeypatch.setattr(mod, "_CURSOR", tmp_path / "cursor.json")     # never the box's real cursor
    monkeypatch.setenv("NEWS_LANES_ENABLED", enabled)
    mod.main()
    return vault, news_lanes


def _rss(title: str, link: str) -> bytes:
    from email.utils import formatdate
    return (f"<rss><channel><item><title>{title}</title><link>{link}</link><pubDate>{formatdate()}</pubDate></item>"
            f"</channel></rss>").encode()


FEEDS = {
    "https://cat.example.com/x": _rss("Charter jet operator fined by regulator", "https://cat.example.com/1"),
    "https://user.example.com/x?key=private": _rss("Hotel group sued by staff", "https://user.example.com/1"),
    "https://filings.example.com/x": _rss("8-K", "https://filings.example.com/1"),
    "https://world.example.com/x": _rss("Cruise line fined over discharge", "https://world.example.com/1"),
}


def test_a_poller_run_files_feeds_and_lanes(monkeypatch, tmp_path):
    vault, nl = _run(monkeypatch, tmp_path, "1", FEEDS)
    text = "\n".join(vault.notes.values())
    assert len(vault.notes) == 4 and "key=private" not in text
    assert "news_lane: maritime_legal (industry_legal)" in text
    titles = {i["title"] for i in nl.items_for("industry_legal")}
    # the operator's own feed is filed but never matched into a shared category
    assert titles == {"Charter jet operator fined by regulator", "8-K", "Cruise line fined over discharge"}
    assert nl.items_for("aviation") == []            # that headline already shows there through its own feed
    assert all(i["filed"] for i in json.loads((tmp_path / "items.json").read_text())["items"])


def test_the_lanes_are_off_by_default(monkeypatch, tmp_path):
    vault, nl = _run(monkeypatch, tmp_path, "0", FEEDS)
    assert len(vault.notes) == 2 and not (tmp_path / "items.json").exists() and nl.items_for("industry_legal") == []


def test_the_feed_loop_stops_by_itself_before_the_unit_does(monkeypatch, tmp_path, caplog):
    mod = _skill(monkeypatch)
    monkeypatch.setattr(mod, "_FEEDS_UNTIL_S", -1)
    vault, _ = _run(monkeypatch, tmp_path, "0", FEEDS)
    assert vault.notes == {} and "2 of 2 feeds wait for the next run" in caplog.text
    unit = (ROOT / ".config/containers/systemd/corporatetraveldc-second-brain-rss.container").read_text()
    limit = int(unit.rsplit("TimeoutStartSec=", 1)[1].split()[0])
    assert 540 < mod._LANE_FETCH_UNTIL_S < mod._LANE_FILE_UNTIL_S < limit


def test_runner_uses_the_shared_reader_and_merges_the_lanes():
    r = (ROOT / "src/runner/main.py").read_text()
    assert "ET.fromstring" not in r and "news.google.com" not in r
    assert "FEED_HEADERS_PLAIN" in r and "bridge_error(r.content)" in r and "items_for(category)" in r
    assert "_rss_host_cooloff[host] = now + 600" in r


def test_the_catalog_depends_on_no_search_company():
    from shared.news_lanes import DIRECT_FEEDS, WORLD_FEEDS
    from shared.rss_catalog import _RSS_CATALOG
    catalog = {f["url"] for feeds in _RSS_CATALOG.values() for f in feeds}
    lanes = [u for _, u in DIRECT_FEEDS + WORLD_FEEDS]
    assert len(lanes) == len(set(lanes)) and not catalog & set(lanes)      # no feed is fetched twice in one run
    assert not [u for u in [*catalog, *lanes] if "news.google." in u or "bing.com" in u]


def test_every_catalog_feed_is_one_the_reader_can_take():
    from shared.rss_catalog import _RSS_CATALOG
    for cat, feeds in _RSS_CATALOG.items():
        for f in feeds:
            u = f["url"]
            assert u.startswith(("https://", "http://100.x.x.x:3001/")), (cat, f["name"])
            assert " " not in u and '"' not in u, (cat, f["name"])
            if "bridge=" in u:
                assert "format=Atom" in u, (cat, f["name"])   # bridge output is Atom; the reader handles it


def test_second_brain_rss_parses_atom_through_its_own_entry_point(monkeypatch):
    items = _skill(monkeypatch)._parse_rss_items(ATOM_YT)
    assert len(items) == 2 and items[0]["pubDate"] == "2026-12-24T10:00:00+00:00" and items[0]["kind"] == "atom"


def test_the_next_run_starts_at_the_first_feed_not_reached(monkeypatch, tmp_path):
    # 2026-12-30: each run began at feed 0, so the tail past the soft cut was never read
    import contextlib

    import httpx
    mod = _skill(monkeypatch)
    feeds = [f"https://f{i}.example.com/x" for i in range(5)]
    seen = []
    clock = {"t": 0.0}

    def fetch(url):
        seen.append(url)
        clock["t"] += 100.0
        return httpx.Response(200, content=b"<rss><channel></channel></rss>", request=httpx.Request("GET", url))

    monkeypatch.setattr(mod, "_feed_urls", lambda: list(feeds))
    monkeypatch.setattr(mod, "_fetch", fetch)
    monkeypatch.setattr(mod, "get_conn", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(mod, "HostPacer", lambda: HostPacer(gap_s=0))
    monkeypatch.setattr(mod, "_CURSOR", tmp_path / "cursor.json")
    monkeypatch.setattr(mod, "_FEEDS_UNTIL_S", 250)
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["t"])
    monkeypatch.setenv("NEWS_LANES_ENABLED", "0")
    mod.main()
    assert seen == feeds[:3]                                   # 0, 100, 200 s fit; the 4th check is at 300 s
    seen.clear()
    clock["t"] = 0.0
    mod.main()
    assert seen[:2] == feeds[3:5] and seen[2] == feeds[0]      # it goes on at f3, then wraps
