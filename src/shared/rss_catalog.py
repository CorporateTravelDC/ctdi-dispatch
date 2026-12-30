"""
shared/rss_catalog.py -- single source of truth for the dispatch RSS feed
pool: the built-in category catalog shown in the PWA Intel tab, plus any
operator-added custom feeds persisted via that same tab.

Split out of runner/main.py 2026-07-28 so second_brain_rss (a poller
skill, separate container from runner) can churn on the exact same feed
pool instead of a disconnected, manually-maintained list -- operator
request: "seed second-brain-rss with the same feeds in the FAA UTM bits
and the current intel tile ... so it's churning on the existing intel and
anything added to the dispatch's rss pool" going forward. Since both
runner and second_brain_rss now import from here, any feed added via the
PWA (user_rss_feeds.json) or added to the built-in catalog below
automatically flows into second-brain ingestion too -- no separate seed
step needed ever again.
"""
import json
import logging
import os
import re
import uuid
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

log = logging.getLogger(__name__)

# 2026-12-20 (operator: add a private Substack podcast feed). A private feed URL carries the subscriber's own key in
# its path ("/private/<key>/...") and some feeds carry one as a query parameter. That key works like a password, so
# no log line and no vault note may hold it. Every place that prints or stores a feed or item URL goes through
# redact_feed_url(). The stored feed list (user_rss_feeds.json, runtime state, never in the repo) keeps the real URL,
# because the fetcher needs it.
_SECRET_QUERY_KEYS = {"token", "key", "secret", "auth", "sig", "signature", "access_token", "apikey", "api_key"}


def redact_feed_url(url: str) -> str:
    """The URL with any '/private/<key>' path segment and any secret-looking query value replaced by a marker."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return "<unparseable url>"
    path = re.sub(r"(/private/)[^/]+", r"\1<private-key>", parts.path)
    query = urlencode([(k, "<masked>" if k.lower() in _SECRET_QUERY_KEYS else v)
                       for k, v in parse_qsl(parts.query, keep_blank_values=True)])
    return urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def is_private_feed(url: str) -> bool:
    """True when the URL carries a subscriber key, or cannot be read. 2026-12-26: not a comparison with the redacted
    text any more, because that also differs when only the encoding of a harmless query changes."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return True
    return bool(re.search(r"/private/[^/]+", parts.path)) or any(
        k.lower() in _SECRET_QUERY_KEYS for k, _ in parse_qsl(parts.query, keep_blank_values=True))

_RSS_CATALOG: dict[str, list[dict]] = {
    "corporate_intel": [
        {"name": "Skift",                   "url": "https://skift.com/feed/"},
        {"name": "Federal News Network",    "url": "https://federalnewsnetwork.com/feed/"},
        {"name": "The Air Current",         "url": "https://theaircurrent.com/feed/"},
        # 2026-12-26 (operator, the market-intel scope fix of 2026-12-22): more corporate travel voices beside Skift,
        # so no single trade voice sets the tone. Each checked from this Pi 2026-12-26 (one request each, 200 with
        # items). BTN and PhocusWire refuse this network (403), and the catalogue takes no search-company feed.
        {"name": "The Company Dime",        "url": "https://www.thecompanydime.com/feed/"},
        {"name": "Business Travel Executive", "url": "https://www.businesstravelexecutive.com/feed/"},
        {"name": "View from the Wing",      "url": "https://viewfromthewing.com/feed/"},
        {"name": "Cranky Flier",            "url": "https://crankyflier.com/feed/"},
    ],
    "marketing_intel": [
        {"name": "Robb Report Travel",      "url": "https://robbreport.com/category/travel/feed/"},
        {"name": "Forbes Travel Guide",     "url": "https://stories.forbestravelguide.com/feed/"},
        {"name": "Lodging Magazine",        "url": "https://lodgingmagazine.com/feed/"},
    ],
    "travel_trends": [
        {"name": "The Points Guy",          "url": "https://thepointsguy.com/feed/"},
        {"name": "Condé Nast Traveler",     "url": "https://www.cntraveler.com/feed/rss"},
        {"name": "One Mile at a Time",      "url": "https://onemileatatime.com/feed/"},
        # 2026-12-25 (operator): the corporate-travel side. Checked from this Pi 2026-12-25. Business Travel News,
        # PhocusWire and TravelPulse refuse this network (403).
        {"name": "Business Traveller",      "url": "https://www.businesstraveller.com/feed/"},
        # 2026-12-25 c (operator): the chauffeur, taxi and motorcoach trade press. Here because the ontology puts
        # ground transport under corporate_travel, whose nearest feed category is this one. LCT and Chauffeur Driven
        # expose no working feed from the Pi (404).
        {"name": "Taxi Point (UK)",          "url": "https://www.taxi-point.co.uk/blog-feed.xml"},
        {"name": "Professional Driver (UK)", "url": "https://www.prodrivermags.com/feed/"},
        {"name": "Black Car News",           "url": "https://www.blackcarnews.com/feed/"},
        {"name": "Bus and Motorcoach News",  "url": "https://busandmotorcoachnews.com/feed/"},
        {"name": "PR Newswire Travel",
         "url": "https://www.prnewswire.com/rss/travel-latest-news/travel-latest-news-list.rss"},
        {"name": "View from the Wing",      "url": "https://viewfromthewing.com/feed/"},
        # 2026-12-25 b (operator): the Condé Nast Traveller editions with working feeds, and the US YouTube channel.
        # The US site's section feeds (/feed/rss/<section>) 404 from the Pi; its main feed is above.
        {"name": "Condé Nast Traveller (UK)",   "url": "https://www.cntraveller.com/feed/rss"},
        {"name": "Condé Nast Traveller India",  "url": "https://www.cntraveller.in/feed/rss"},
        {"name": "Condé Nast Traveller Middle East", "url": "https://www.cntravellerme.com/feed/rss"},
        {"name": "Condé Nast Traveler (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC3TIRH4PPSDde66Hg5wGh-w"},
    ],
    "dc_area": [
        # 2026-12-25 c: WTOP's traffic section feed is valid RSS with no items in it; the local section has them.
        {"name": "WTOP Local",              "url": "https://wtop.com/local/feed/"},
        {"name": "Washingtonian",           "url": "https://www.washingtonian.com/feed/"},
        {"name": "ARLnow",                  "url": "https://www.arlnow.com/feed/"},
    ],
    "aviation": [
        {"name": "AOPA News",               "url": "https://www.aopa.org/news-and-media/all-news/rss"},
        {"name": "Cranky Flier",            "url": "https://crankyflier.com/feed/"},
        # Added 2026-08-16 per operator request -- a podcast tracked via a
        # listening-app share link that sat unwired since it was dropped:
        # that app's own share page is a JS-rendered shell with no feed
        # exposed statically, not a real RSS source. Real feed resolved via
        # scripts/podcast-feed-resolve.py (iTunes Search API) and
        # independently verified live from this Pi -- real RSS 2.0,
        # lastBuildDate current. Deliberately no show name in this comment
        # or the entry below -- operator directive, avoid a discoverable
        # list of tracked shows even in private-repo history.
        {"name": "Aviation Podcast 1",
         "url": "https://api.riverside.fm/hosting/D6ypuoEj.rss"},
        # 2026-12-25 (operator, after a Private Jet Card Comparisons piece on a public operator's exchange listing
        # notice): the private-aviation business side. Operators, fractionals, card programmes, earnings, listing
        # notices and lawsuits between operators. Each feed checked from this Pi on 2026-12-25 (RSS 2.0, items dated
        # that week). AIN and Aviation Week expose no working feed from here (404/403).
        {"name": "Private Jet Card Comparisons", "url": "https://privatejetcardcomparisons.com/feed/"},
        {"name": "Corporate Jet Investor",       "url": "https://www.corporatejetinvestor.com/feed/"},
        {"name": "Simple Flying",                "url": "https://simpleflying.com/feed/"},
        {"name": "Leeham News",                  "url": "https://leehamnews.com/feed/"},
        {"name": "Airline Geeks",                "url": "https://airlinegeeks.com/feed/"},
        # 2026-12-25 b (operator): Mentour's news and Black Box channels (also listed in aviation_safety; the
        # second-brain pool dedups by URL), NBAA and Robb Report's aviation section. NBAA's own /feed/ refuses the Pi
        # (403); its public WordPress post list answers (shared.feed_parse kind "wpjson").
        {"name": "Mentour Now! (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCTbcSRduRJJTMaQhUVqywRw"},
        {"name": "Mentour's Black Box (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCoftW9U27KfkNz5jFES7htg"},
        {"name": "NBAA News",
         "url": "https://nbaa.org/wp-json/wp/v2/posts?per_page=20&_fields=title,link,date_gmt,excerpt"},
        {"name": "Robb Report Aviation",         "url": "https://robbreport.com/motors/aviation/feed/"},
        # 2026-12-25 c: Avi-Go publishes a news sitemap instead of a feed (kind "newssitemap").
        {"name": "Avi-Go",                       "url": "https://avi-go.com/news/sitemap/news-en.xml"},
        {"name": "FLYING Magazine",              "url": "https://www.flyingmag.com/feed/"},
        {"name": "Paddle Your Own Kanoo",        "url": "https://www.paddleyourownkanoo.com/feed/"},
    ],
    # Added 2026-07-23 per operator request (vertiport/eVTOL/Part 108
    # research chat). Only URLs independently verified to return real
    # RSS/Atom XML from this Pi are included here -- Electric VTOL News
    # (evtol.news) and AIN FutureFlight both publish <link rel="alternate"
    # rss+xml> tags that 404/serve HTML instead of feed content when
    # fetched externally (bot-gated or broken), and Federal Register's
    # search.rss endpoint 500s regardless of params/UA from this network.
    # Don't add those three without re-verifying from a different network
    # first -- see hex_only_sweep_authority-adjacent lesson on unverified
    # feeds/parsers (feedback_swim_parser_verification memory).
    "advanced_air_mobility": [
        {"name": "Urban Air Mobility News",  "url": "https://urbanairmobilitynews.com/feed/"},
        {"name": "UASWeekly",                "url": "https://uasweekly.com/feed/"},
        {"name": "FAA News",                 "url": "https://www.faa.gov/rss.xml"},
        # Added 2026-08-13 per operator request -- eVTOL/AAM research had
        # only covered the corporate-travel/EP framing (vertiport siting,
        # Part 108, air-taxi commercialization); operator flagged the
        # emergency-medical-response side (Hyde County NC's first-in-the-
        # nation live eVTOL EMS deployment, Pivotal BlackFly, Jun 2026) as
        # a distinct angle worth tracking going forward too. All four
        # verified live from this Pi 2026-08-13 (real RSS/Atom XML, not
        # bot-gated HTML). EMS-AI.com evaluated but has no discoverable
        # feed -- site only, not added here.
        {"name": "JEMS (EMS trade)",               "url": "https://www.jems.com/feed/"},
        {"name": "Fire Apparatus Magazine",         "url": "https://www.fireapparatusmagazine.com/feed/"},
        {"name": "Vertical Aviation International", "url": "https://verticalavi.org/feed/"},
        {"name": "AvWeb",                            "url": "https://avweb.com/feed/"},
        {"name": "eVTOL Insights",                   "url": "https://evtolinsights.com/feed/"},
    ],
    # Added 2026-08-07 per operator request (cross-link auto-track feature --
    # gig-platform moves and legal/policy/venture signals came up as explicit
    # examples of "first-mover" content worth tracking as its own category,
    # not just mentions inside AAM/aviation feeds). Only one feed verified so
    # far -- most gig-economy commentary lives on one-off Substack/Medium
    # posts rather than an ongoing trade outlet, or the outlet blocks
    # scraping/bot UAs outright (elitetraveler.com, techcrunch.com tag feeds,
    # several rideshare-adjacent blogs all failed live verification from this
    # Pi 2026-08-07). Add more here as they're independently verified --
    # don't add an unverified URL, see the 2026-07-23 comment above.
    "gig_economy": [
        {"name": "The Rideshare Guy",         "url": "https://therideshareguy.com/feed/"},
        # 2026-12-25 (operator): platform and labour news beyond one creator. Checked from this Pi 2026-12-25.
        # The Uber/Lyft newsroom and investor pages expose no working feed from here (404). Their exchange filings
        # arrive through shared.news_lanes.
        {"name": "TechCrunch Transportation", "url": "https://techcrunch.com/category/transportation/feed/"},
        {"name": "TechCrunch: Uber",          "url": "https://techcrunch.com/tag/uber/feed/"},
        {"name": "Rest of World",             "url": "https://restofworld.org/feed/latest/"},
        {"name": "Payday Report",             "url": "https://paydayreport.com/feed/"},
        # 2026-12-25 b (operator): more legal review, with a DOL lean, and the international platform-work rules.
        {"name": "US Department of Labor News", "url": "https://www.dol.gov/rss/releases.xml"},
        {"name": "Federal Register: Department of Labor",
         "url": "https://www.federalregister.gov/api/v1/documents.rss?conditions%5Bagencies%5D%5B%5D=labor-department"},
        {"name": "NLRB Press Releases",        "url": "https://www.nlrb.gov/rss/rssPressReleases.xml"},
        {"name": "OnLabor",                    "url": "https://onlabor.org/feed/"},
        # 2026-12-26 (operator, research lane G): what drivers report about the apps themselves, for example a wrong
        # pin or a wrong address. Checked from this Pi 2026-12-26. Read through their public feeds only: UberPeople.net
        # refuses named AI crawlers on its pages, and Rideshare Forum refuses its category and topic feeds.
        # Not here: Reddit and the App Store review feeds (robots.txt refuses all automated readers), and X and
        # Instagram (no open feed).
        {"name": "UberPeople.net",             "url": "https://www.uberpeople.net/forums/-/index.rss"},
        {"name": "Rideshare Forum",            "url": "https://www.ridesharingforum.com/latest.rss"},
        {"name": "Gridwise",                   "url": "https://gridwise.io/blog/rss.xml"},
        {"name": "Rideshare Rodeo Podcast",    "url": "https://feed.podbean.com/uberlyftdrivers/feed.xml"},
    ],
    # Added 2026-08-07, same request -- concierge/luxury/private-travel deal
    # sourcing is directly relevant to the operator's own executive-services
    # business line, distinct from marketing_intel's hospitality-MARKETING
    # framing (Robb Report Travel there is the trade-press angle; this is
    # the deal/destination-sourcing angle). Same one-feed caveat as above --
    # most luxury-travel "concierge" sites (Departures, Elite Traveler,
    # Quintessentially, PrivateFly, private-island brokers) either have no
    # discoverable feed or block scraping; only robbreport.com's general
    # feed (broader than the travel-only one already in marketing_intel)
    # verified live.
    "concierge_luxury_travel": [
        {"name": "Robb Report",               "url": "https://robbreport.com/feed/"},
        # 2026-12-10 (operator): Jetset Magazine (affluent lifestyle: private aviation, yachts, luxury real estate,
        # autos, travel) and its YouTube channel (@JetsetMag). Magazine feed checked 2026-12-10: HTTP 200, 9 items.
        # Channel id from the channel's own feed, checked 2026-12-10: 15 entries.
        {"name": "Jetset Magazine",            "url": "https://jetsetmag.com/feed/"},
        {"name": "Jetset Magazine (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCgVWc99EH59rcXsNNcfntHw"},
        # 2026-12-25 (operator): hotels and short-term rental, as a travel and protection surface (data breaches,
        # guest safety, labour and regulation). Here, not a new category: the ontology's concierge_luxury_travel
        # concept already owns "hotel" and "hospitality". Checked from this Pi 2026-12-25. Hotel Management refuses
        # this network (403).
        {"name": "Hotel Dive",               "url": "https://www.hoteldive.com/feeds/news/"},
        {"name": "Hospitality Net",          "url": "https://www.hospitalitynet.org/news/global.xml"},
        # 2026-12-25 b (operator): the Robb Report suite (main and travel feeds are already listed; aviation is in
        # aviation, marine in trains_yachts). robbreport.co.uk refuses the Pi (connection refused).
        {"name": "Robb Report Lifestyle",    "url": "https://robbreport.com/lifestyle/feed/"},
        {"name": "Robb Report Food & Drink", "url": "https://robbreport.com/food-drink/feed/"},
        {"name": "Robb Report Real Estate",  "url": "https://robbreport.com/shelter/feed/"},
        {"name": "Robb Report Cars",         "url": "https://robbreport.com/motors/cars/feed/"},
        {"name": "Robb Report (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCad9XfyHa3dikbSSLyOiguQ"},
    ],
    # Added 2026-08-07 per operator request -- rail/marine industry
    # "first-mover" signal worth tracking (shipbuilder output shifts, new
    # shipyard openings, next-gen rail program status e.g. Acela rebuild).
    # Combined into one category rather than split -- total feed volume
    # for either half alone is thin, matches gig_economy's precedent of
    # starting small and adding more once verified.
    "trains_yachts": [
        {"name": "Railway-News",              "url": "https://railway-news.com/feed/"},
        {"name": "Baird Maritime", "url": "https://www.bairdmaritime.com/news_sitemap.xml"},
        {"name": "Trade Only Today",           "url": "https://tradeonlytoday.com/feed/"},
        # 2026-12-25 (operator): commercial and private maritime operations, and US passenger and freight rail.
        # Checked from this Pi 2026-12-25. Superyacht Times exposes no working feed from here (404). FRA's own feed
        # is not added: its newest item was June 2022.
        {"name": "gCaptain",                   "url": "https://gcaptain.com/feed/"},
        {"name": "Maritime Executive",         "url": "https://maritime-executive.com/articles.rss"},
        {"name": "Splash247",                  "url": "https://splash247.com/feed/"},
        {"name": "Trains.com",                 "url": "https://www.trains.com/feed/"},
        {"name": "Railway Age",                "url": "https://www.railwayage.com/feed/"},
        # 2026-12-25 b (operator): two maritime YouTube channels, superyacht and Robb Report marine, and the less
        # obvious rail sources: the Federal Register's FRA and USCG documents (FRA's own newsroom refuses the Pi and
        # its feed stopped in 2022), the STB, track and structures trade, international rail, rail passengers, and
        # the UK accident boards and regulators (gov.uk Atom). Global lens. Checked from the Pi 2026-12-25.
        {"name": "What's Going On With Shipping? (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCT_yBgKSiwb3WP4ACPnF5nA"},
        {"name": "The Yacht Report (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCAwniUYYxhjOGhM86x0h0Bg"},
        {"name": "SuperYacht Times (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCbq-TTBQZi1G4hhao4f6ALg"},
        {"name": "Robb Report Marine",         "url": "https://robbreport.com/motors/marine/feed/"},
        {"name": "UK MAIB",                    "url": "https://www.gov.uk/government/organisations/marine-accident-investigation-branch.atom"},
        {"name": "UK Maritime and Coastguard Agency", "url": "https://www.gov.uk/government/organisations/maritime-and-coastguard-agency.atom"},
        {"name": "Federal Register: US Coast Guard", "url": "https://www.federalregister.gov/api/v1/documents.rss?conditions%5Bagencies%5D%5B%5D=coast-guard"},
        {"name": "Federal Register: FRA",      "url": "https://www.federalregister.gov/api/v1/documents.rss?conditions%5Bagencies%5D%5B%5D=federal-railroad-administration"},
        {"name": "Surface Transportation Board", "url": "https://www.stb.gov/feed/"},
        {"name": "Railway Track & Structures", "url": "https://www.rtands.com/feed/"},
        {"name": "International Railway Journal", "url": "https://www.railjournal.com/feed/"},
        {"name": "Railway Technology",         "url": "https://www.railway-technology.com/feed/"},
        {"name": "RailFan",                    "url": "https://www.railfan.com/feed/"},
        {"name": "Rail Passengers Association", "url": "https://www.railpassengers.org/feed/"},
        {"name": "FreightWaves",               "url": "https://www.freightwaves.com/news/feed"},
        {"name": "Amtrak Media",               "url": "https://media.amtrak.com/feed/"},
        {"name": "UK RAIB",                    "url": "https://www.gov.uk/government/organisations/rail-accident-investigation-branch.atom"},
        {"name": "UK Office of Rail and Road", "url": "https://www.gov.uk/government/organisations/office-of-rail-and-road.atom"},
    ],
    # 2026-12-25 b (operator): aviation safety, its own lane. Accident investigation and safety regulation,
    # worldwide. NTSB's press-release page loads from the Pi but its RSS is not well-formed XML, so RSS-Bridge's
    # CssSelectorComplexBridge reads the page (8 dated items on 2026-12-25). The UK feeds are gov.uk Atom.
    # Each checked from the Pi on 2026-12-25 with shared.feed_parse.FEED_USER_AGENT.
    "aviation_safety": [
        {"name": "NTSB Press Releases (page via RSS-Bridge)",
         "url": "http://100.x.x.x:3001/?action=display&bridge=CssSelectorComplexBridge&home_page=https%3A%2F%2Fwww.ntsb.gov%2Fnews%2Fpress-releases%2FPages%2Fdefault.aspx&entry_element_selector=div.news-feed%20div.box&url_selector=a.link-more&title_selector=h3&time_selector=div.time%20p&time_format=d%20M%20Y&limit=20&format=Atom"},
        {"name": "Mentour's Black Box (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCoftW9U27KfkNz5jFES7htg"},
        {"name": "Mentour Now! (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCTbcSRduRJJTMaQhUVqywRw"},
        {"name": "Mentour Pilot (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCwpHKudUkP5tNgmMdexB3ow"},
        {"name": "EASA News",                "url": "https://www.easa.europa.eu/en/newsroom-and-events/news/feed.xml"},
        {"name": "UK AAIB",                  "url": "https://www.gov.uk/government/organisations/air-accidents-investigation-branch.atom"},
        {"name": "UK Civil Aviation Authority", "url": "https://www.gov.uk/government/organisations/civil-aviation-authority.atom"},
        {"name": "Federal Register: FAA final rules",
         "url": "https://www.federalregister.gov/api/v1/documents.rss?conditions%5Bagencies%5D%5B%5D=federal-aviation-administration&conditions%5Btype%5D%5B%5D=RULE"},
    ],
    # Added 2026-08-07 per operator request -- single category, multiple
    # signal types (folds in counter-UAS, previously only an incidental
    # AAM-adjacent finding, plus two new angles): training/certification
    # opportunities (trauma/critical care, security-driving courses) and
    # threat intelligence aimed at service providers specifically (cyber
    # threats, targeted-attack-vector trends). See entity_tracking.py's
    # SIGNAL_TYPES for how these are distinguished at the extraction
    # layer -- same category, tagged differently, not split categories.
    "executive_protection": [
        {"name": "Krebs on Security",          "url": "https://krebsonsecurity.com/feed/"},
        {"name": "Security Magazine",          "url": "https://www.securitymagazine.com/rss/topic/2236-security-news"},
        # 2026-12-08 (operator): ESL, Executive Support & Logistics (@ESLmedia), executive protection training and
        # field scenarios. Channel id from the channel page's canonical link. 2026-12-25 c: every YouTube entry
        # in this file reads YouTube's own channel feed. The RSS-Bridge copy of this one had cached a DNS failure and
        # served it as an item, and a bridge hop adds nothing: the shared reader takes YouTube's Atom directly.
        {"name": "ESL: Executive Support & Logistics (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCm1eXy42azGzWNj5QV9P-MA"},
    ],
    # Added 2026-08-07 per operator request. Category is OSINT / cybersecurity
    # (video feeds), for future work; pentest is a NESTED topic/signal within it,
    # NOT the category name (operator correction 2026-08-07). First feed: Black
    # Hat conference talks; channel confirmed via YouTube oEmbed
    # (id UCJ6q9Ie29ajGqKApbLqfBOg, @BlackHatOfficialYT). Add DEF CON / others
    # as independently verified.
    "osint_cybersecurity_video": [
        {"name": "Black Hat (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCJ6q9Ie29ajGqKApbLqfBOg"},
    ],
    # 2026-12-07 (operator): the technology and autonomous-tech space, and where the money is moving in ways most
    # people don't follow. The channel feed and its
    # Shorts playlist (UUSH + the channel id after "UC"). Both checked 2026-12-07: 15 entries each.
    "autonomy_tech_capital": [
        {"name": "Upside Invest (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC5N4RVKoMQLaH51C3pV9j-w"},
        {"name": "Upside Invest Shorts (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?playlist_id=UUSH5N4RVKoMQLaH51C3pV9j-w"},
    ],
    # 2026-12-25 (operator, same day): compliance and governance, kept as its own island beside industry_legal and
    # never merged into it. This category is the frame the platform's OWN controls answer to (AI governance, privacy
    # and data-broker enforcement, security advisories); industry_legal is what happens to the companies around us.
    # The two are linked as related concepts in the ontology, so a reviewer can push the platform's own posture
    # against an industry event (the "crossfeed") without mixing the two feeds. Checked from this Pi 2026-12-25.
    # CISA's advisories feed arrives cut short from here (malformed XML); CISA's news feed works.
    "compliance_governance": [
        {"name": "FTC Consumer Protection",  "url": "https://www.ftc.gov/feeds/press-release-consumer-protection.xml"},
        {"name": "NIST News",                "url": "https://www.nist.gov/news-events/news/rss.xml"},
        {"name": "CISA News",                "url": "https://www.cisa.gov/news.xml"},
        {"name": "EDPB News",                "url": "https://www.edpb.europa.eu/feed/news_en"},
    ],
    # 2026-12-25 (operator): legal and compliance issues in the industries the business works beside (not the
    # platform's own compliance, which is the ontology's compliance_governance): private aviation, maritime (private and commercial),
    # chauffeur and motorcoach operations, rail, gig work and hospitality, "regardless how it is sourced", with a
    # global lens. The entries here are regulators, a court record and trade law writers with a feed of their own.
    # The rest of this category comes from shared.news_lanes: exchange filings and court opinions of the big players,
    # and world news matched on our own sector and legal terms. There is no Google News or Bing search in this file:
    # their terms allow personal use only, and one search host would be a single point of dependence.
    # 2026-12-26 (operator, research lane H): energy as a whole and where it meets the business: nuclear (small modular
    # reactors, Natrium, microreactors), solar and other renewables, hydrogen, and how each applies to EVs, eVTOLs
    # and aviation (battery and hydrogen aircraft, sustainable aviation fuel), to data centres (their power and the
    # reactors built for them), and to oil, fuel and shipping (tanker rates, delays) with a lean into luxury and
    # maritime. Checked from this Pi 2026-12-26: 200 with items, newest item within a week. Not added: NRC and EIA
    # (403 from here), Hydrogen Insight, Data Center Frontier, Heatmap and Ship & Bunker (404), Offshore Energy (429),
    # H2 View (empty feed), SAF Magazine (no answer), GreenAir News (newest item 2026-09-30), Aviation Week (2025),
    # FreightWaves (2022). gCaptain, Splash247 and Maritime Executive are already in trains_yachts; world news, SEC
    # filings and the lane terms in shared.news_lanes fill the rest.
    "energy_transition": [
        {"name": "Canary Media",               "url": "https://www.canarymedia.com/rss.rss"},
        {"name": "Utility Dive",               "url": "https://www.utilitydive.com/feeds/news/"},
        {"name": "POWER Magazine",             "url": "https://www.powermag.com/feed/"},
        {"name": "World Nuclear News",         "url": "https://www.world-nuclear-news.org/rss"},
        {"name": "ANS Nuclear Newswire",       "url": "https://www.ans.org/news/feed/"},
        {"name": "DOE Office of Nuclear Energy", "url": "https://www.energy.gov/ne/rss.xml"},
        {"name": "CleanTechnica",              "url": "https://cleantechnica.com/feed/"},
        {"name": "pv magazine",                "url": "https://www.pv-magazine.com/feed/"},
        {"name": "Solar Power World",          "url": "https://www.solarpowerworldonline.com/feed/"},
        {"name": "Electrek",                   "url": "https://electrek.co/feed/"},
        {"name": "InsideEVs",                  "url": "https://insideevs.com/rss/articles/all/"},
        {"name": "electrive",                  "url": "https://www.electrive.com/feed/"},
        {"name": "Charged EVs",                "url": "https://chargedevs.com/feed/"},
        {"name": "Hydrogen Fuel News",         "url": "https://www.hydrogenfuelnews.com/feed/"},
        {"name": "FuelCellsWorks",             "url": "https://fuelcellsworks.com/feed/"},
        {"name": "Data Center Dynamics",       "url": "https://www.datacenterdynamics.com/en/rss/"},
        {"name": "Data Center Knowledge",      "url": "https://www.datacenterknowledge.com/rss.xml"},
        {"name": "OilPrice.com",               "url": "https://oilprice.com/rss/main"},
        {"name": "Rigzone",                    "url": "https://www.rigzone.com/news/rss/rigzone_latest.aspx"},
        {"name": "Hellenic Shipping News",     "url": "https://www.hellenicshippingnews.com/feed/"},
    ],
    # 2026-12-30 (operator): natural hazards, the ground and sky events that close roads, airports and ports:
    # earthquakes, volcanic eruptions and ash, severe weather, wildfire, solar storms. Channel ids from each channel
    # page's canonical link; each feed checked from this Pi 2026-12-30 (15 items each). Stefan Burns posts about four
    # times a week. The clips channel's newest item is 2026-09-24 (operator: add it too). The Field Report is an
    # independent hazards news channel, not one of Mentour's.
    "natural_hazards": [
        {"name": "Stefan Burns (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCGutiiMqD6jEy6J9hNdNniA"},
        {"name": "Stefan Burns Clips (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCz6nw2h7hRqFk4mNLBibGmw"},
        {"name": "The Field Report (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCKo4BH0r4lkHxHTr0QO2I5w"},
    ],
    # 2026-12-30 (operator): a general science tab, named for the core genre of its first channel. Smarter Every Day
    # (science and engineering explainers, often on aviation, the Coast Guard and nuclear power). Channel id from the
    # channel page's canonical link; feed checked from this Pi 2026-12-30 (15 items, newest 2026-12-19).
    "science_engineering": [
        {"name": "Smarter Every Day (YouTube)",
         "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC6107grRI4m0o2-emgoDnAA"},
    ],
    "industry_legal": [
        # Not FMCSA's rss.xml: that feed is a list of process agents, mostly people's names. The newsroom page is read
        # instead (its items carry no date).
        {"name": "FMCSA Newsroom (page via RSS-Bridge)",
         "url": "http://100.x.x.x:3001/?action=display&bridge=CssSelectorBridge&home_page=https%3A%2F%2Fwww.fmcsa.dot.gov%2Fnewsroom&url_selector=a%5Bhref%2A%3D%22%2Fnewsroom%2F%22%5D&url_pattern=newsroom%2F%28%3F%21press-releases%24%29%5Ba-z0-9-%5D%7B25%2C%7D&limit=20&format=Atom"},
        {"name": "Federal Register: FMCSA",
         "url": "https://www.federalregister.gov/api/v1/documents.rss?conditions%5Bagencies%5D%5B%5D=federal-motor-carrier-safety-administration"},
        {"name": "US Coast Guard News",
         "url": "https://www.news.uscg.mil/DesktopModules/ArticleCS/RSS.ashx?max=20&ContentType=1&Site=1182"},
        {"name": "Federal Register: part 135",
         "url": "https://www.federalregister.gov/api/v1/documents.rss?conditions%5Bterm%5D=%22part+135%22"},
        {"name": "UK case law: private hire",
         "url": "https://caselaw.nationalarchives.gov.uk/atom.xml?query=%22private+hire%22"},
        {"name": "Cruise Law News",          "url": "https://www.cruiselawnews.com/feed/"},
    ],
}

USER_FEEDS_PATH = "/var/lib/corporatetraveldc/user_rss_feeds.json"
USER_CATEGORIES_PATH = "/var/lib/corporatetraveldc/user_rss_categories.json"


def load_user_feeds() -> list[dict]:
    try:
        with open(USER_FEEDS_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except FileNotFoundError:
        return []
    except Exception as e:
        log.warning("user_rss_feeds: load failed: %s", e)
        return []


def save_user_feeds(feeds: list[dict]) -> bool:
    """Replace the list in one step, so a reader in another process never sees half a file. True when it is saved."""
    tmp = f"{USER_FEEDS_PATH}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(feeds, f, indent=2)
        os.chmod(tmp, 0o644)
        os.replace(tmp, USER_FEEDS_PATH)
        return True
    except Exception as e:
        log.error("user_rss_feeds: save failed: %s", e)
        return False


def add_user_feed(name: str, url: str, category: str, created_by: str) -> str:
    """Add one company-scope feed for a job outside the runner (2026-12-26: scripts/vault-master-promote.py). Returns
    'added', 'exists' or 'failed: ...'. A list that exists and cannot be read is never overwritten."""
    if url.rstrip("/") in {u.rstrip("/") for u in all_feed_urls()}:
        return "exists"
    try:
        with open(USER_FEEDS_PATH) as f:
            feeds = json.load(f)
    except FileNotFoundError:
        feeds = []
    except (OSError, ValueError) as e:
        return f"failed: the feed list cannot be read ({type(e).__name__})"
    if not isinstance(feeds, list):
        return "failed: the feed list has an unexpected form"
    feeds.append({"id": str(uuid.uuid4()), "name": name or redact_feed_url(url), "url": url, "category": category,
                  "scope": "company", "department": None, "owner": None, "created_by": created_by})
    return "added" if save_user_feeds(feeds) else "failed: the feed list cannot be written"


# ── User-defined categories + multi-operator visibility model ───────────────
# Added 2026-08-02 per operator direction: "Add Category" parallel to Add
# Feed, plus a department/multi-operator model -- "Anyone within a
# department or division is able to see the same feeds if they are opted
# in, or create a department-wide category ... Everyone could have, on an
# admin token or username basis, their own independent feeds ... not flood
# everybody else's feed."
#
# Both categories (this file) and feeds (user_rss_feeds.json above) share
# the same three-value `scope` field:
#   "company"    -- visible to everyone, including anonymous/no-token
#                   callers. Default for anything with no scope set at all
#                   (backward compat with every category/feed that existed
#                   before this change -- nothing already saved silently
#                   becomes hidden).
#   "department" -- visible only to callers whose resolved identity
#                   (auth/auth.py resolve_identity(), via web/main.py's
#                   /api/v1/whoami-token) has a `department` matching this
#                   entry's `department` field.
#   "personal"   -- visible only to the caller whose token_prefix matches
#                   this entry's `owner` field.
# `owner` is always a token_prefix (e.g. "ctdc_operator_"), never a raw token
# or hashed value -- token_prefix is already the codebase's existing
# display/audit identifier (see auth/auth.py's _token_prefix()), so this
# reuses that rather than inventing a second identity string.
def load_user_categories() -> list[dict]:
    try:
        with open(USER_CATEGORIES_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except FileNotFoundError:
        return []
    except Exception as e:
        log.warning("user_rss_categories: load failed: %s", e)
        return []


def save_user_categories(categories: list[dict]) -> None:
    try:
        with open(USER_CATEGORIES_PATH, "w") as f:
            json.dump(categories, f, indent=2)
    except Exception as e:
        log.error("user_rss_categories: save failed: %s", e)


# ── Alias-aware duplicate-category guard (added 2026-08-07) ──────────────────
# Prevents the bug where "AAM" was created as a second, EMPTY category while the
# built-in "advanced_air_mobility" (display "Advanced Air Mobility") already
# existed -- an exact-name check missed the shorthand. This maps known
# shorthand / industry jargon / common speech-to-text mishears to ONE canonical
# category so neither the operator "Add Category" path nor the automated
# promotion path can silently spawn a concept that already exists.
#
# To extend a cluster, add normalized surface forms (see _normalize_label).
# STT-typo precedent (recorded in AI-memory): "eVTOL"/"eSTOL" mis-transcribes to
# "EV toll(s)" -- included explicitly so a voice-typed variant still matches.
_CONCEPT_ALIASES: dict[str, set[str]] = {
    "advanced_air_mobility": {
        "aam", "advancedairmobility",
        "evtol", "estol", "evtolestol", "evtols",
        "evtoll", "evtolls",              # STT mishear of eVTOL -> "EV toll(s)"
        "uam", "urbanairmobility",
        "vertiport", "vertiports", "airtaxi", "airtaxis",
    },
    "aviation": {"aviation", "aero", "airtravel", "airlineindustry", "airlines"},
    "gig_economy": {"gigeconomy", "gig", "rideshare", "ridesharing", "gigwork"},
    "concierge_luxury_travel": {
        "conciergeluxurytravel", "conciergetravel", "luxurytravel", "concierge"},
    "trains_yachts": {"trainsyachts", "rail", "railways", "yacht", "yachts", "marine"},
    "aviation_safety": {"aviationsafety", "airsafety", "flightsafety", "accidentinvestigation"},
    "industry_legal": {
        "industrylegal", "legal", "litigation", "lawsuit", "lawsuits", "enforcement", "listingnotice"},
    "compliance_governance": {"compliancegovernance", "compliance", "governance", "regulatory"},
    "energy_transition": {
        "energytransition", "energy", "cleanenergy", "renewables", "renewableenergy", "nuclear", "nuclearenergy",
        "smr", "smrs", "smallmodularreactors", "natrium", "natrum",   # "natrum": speech-to-text form of Natrium
        "hydrogen", "saf", "sustainableaviationfuel", "sustainableaviationfuels", "datacenterpower", "oilandgas"},
    "natural_hazards": {
        "naturalhazards", "naturalhazard", "hazards", "naturaldisasters", "naturaldisaster",
        "earthquake", "earthquakes", "seismic", "volcano", "volcanoes", "volcanic", "eruption", "eruptions",
        "geophysics", "geohazards", "spaceweather", "solarstorm", "solarstorms", "severeweather"},
    "science_engineering": {
        "scienceengineering", "science", "sciences", "engineering", "physics", "scienceexplainers",
        "sciencevideo", "stem"},
    "executive_protection": {
        "executiveprotection", "ep", "closeprotection", "protectivedetail",
        "counteruas", "counteruav", "cuas"},
    "osint_cybersecurity_video": {
        "osintcybersecurityvideo", "osintcybersecurity", "osint",
        "cybersecurityvideo", "cybersecurity", "cybersec", "infosec",
        # pentest is a NESTED signal within this category -- kept as an alias so
        # a future "pentest" category attempt folds in here rather than splitting
        "pentest", "pentesting", "penetrationtesting", "offsec", "redteam",
        "blackhat", "defcon", "securityvideo",
        # operator STT variant "paint (cyber) security"
        "paintcybersecurity", "paintsecurityvideo", "paintsecurity"},
}


def _normalize_label(s: str) -> str:
    """Lowercase and strip everything but a-z0-9, so 'Advanced Air Mobility',
    'advanced_air_mobility', 'AAM', and 'A.A.M.' all collapse to a comparable
    key. Deliberately aggressive so spacing/punctuation/casing never hides a dup."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def canonical_concept(label: str) -> str | None:
    """Return the canonical category id a label refers to -- via an exact
    (normalized) built-in catalog key OR one of the alias clusters above --
    or None if it names no known concept."""
    norm = _normalize_label(label)
    if not norm:
        return None
    for key in _RSS_CATALOG:
        if _normalize_label(key) == norm:
            return key
    for canonical, aliases in _CONCEPT_ALIASES.items():
        if norm in aliases:
            return canonical
    return None


def find_existing_category(label: str, user_categories: list[dict] | None = None) -> dict | None:
    """If `label` names a category (or the same concept as one) that ALREADY
    exists -- built-in or user-created, matched by exact name, id, or known
    alias/shorthand/STT-variant -- return that existing category as
    {id, label, source}. Otherwise None. Callers use this to REFUSE creating a
    duplicate. Symmetric: a new 'AAM' matches existing 'advanced_air_mobility'
    and vice-versa; 'eVTOL' / 'EV tolls' match it too."""
    norm = _normalize_label(label)
    if not norm:
        return None
    if user_categories is None:
        user_categories = load_user_categories()
    concept = canonical_concept(label)

    # 1) built-in catalog -- exact-normalized key, or shared concept
    for key in _RSS_CATALOG:
        if _normalize_label(key) == norm or (concept is not None and concept == key):
            return {"id": key, "label": key.replace("_", " ").title(), "source": "builtin"}

    # 2) user categories -- exact-normalized id/label, or shared concept
    for c in user_categories:
        cid = c.get("id", "")
        clabel = c.get("label", "")
        if norm in (_normalize_label(cid), _normalize_label(clabel)):
            return {"id": cid, "label": clabel, "source": "user"}
        if concept is not None and canonical_concept(clabel) == concept:
            return {"id": cid, "label": clabel, "source": "user"}
    return None


def visible_to(entry: dict, identity: dict) -> bool:
    """Shared visibility rule for both user categories and user feeds.
    identity is the dict shape returned by auth.auth.resolve_identity() /
    GET /api/v1/whoami-token: {tier, user_label, department, token_prefix}.
    Fails open to visible for an unrecognized scope value rather than
    silently hiding an entry someone can't explain the disappearance of."""
    scope = entry.get("scope") or "company"
    if scope == "company":
        return True
    if scope == "department":
        dept = identity.get("department")
        return bool(dept) and dept == entry.get("department")
    if scope == "personal":
        prefix = identity.get("token_prefix")
        return bool(prefix) and prefix == entry.get("owner")
    return True


def list_all_categories(identity: dict) -> list[dict]:
    """Built-in catalog categories (always company-scope) + user-created
    categories filtered by visibility for this identity. Built-ins get a
    human label derived from their key since _RSS_CATALOG only ever had
    keys, not display labels, before this."""
    result = [
        {"id": key, "label": key.replace("_", " ").title(), "scope": "company", "builtin": True}
        for key in _RSS_CATALOG
    ]
    for cat in load_user_categories():
        if visible_to(cat, identity):
            result.append(cat)
    return result


def all_feed_urls() -> list[str]:
    """Every feed URL in the dispatch RSS pool -- built-in catalog (all
    categories, including advanced_air_mobility / the FAA UTM feeds) plus
    operator-added custom feeds -- deduplicated, stable order. This is
    "everything the PWA Intel tab currently shows, plus anything added to
    it going forward" flattened to a URL list, for consumers (like
    second_brain_rss) that just want to ingest the whole pool rather than
    render it by category.
    """
    seen: set[str] = set()
    urls: list[str] = []
    for feeds in _RSS_CATALOG.values():
        for feed in feeds:
            u = feed.get("url")
            if u and u not in seen:
                seen.add(u)
                urls.append(u)
    for feed in load_user_feeds():
        u = feed.get("url")
        if u and u not in seen:
            seen.add(u)
            urls.append(u)
    return urls
