"""
shared/news_lanes.py -- world news, exchange filings and court opinions, matched on our own terms (2026-12-25).

Why: the sidelines around the business (private aviation, chauffeur, maritime, rail, gig work, hospitality) make news
in general outlets that no trade feed carries. The first draft used one Google News search per sector. Google's feed
terms allow personal use only, and one search host is a single point of dependence, so this module holds the search
terms here and applies them to open sources:

  * GDELT's Global Article List (https://www.gdeltproject.org/): headlines, addresses and short descriptions from
    outlets around the world, open for any use with a citation and a link. English titles only for now. The files
    appear about an hour late at no fixed minute and there is no index, so the reader asks for each minute and a 404
    is normal. Measured 2026-12-23: about 150 MB a day.
  * WORLD_FEEDS: general news feeds from four continents. Only a matching headline is kept.
  * DIRECT_FEEDS: the exchange filings (SEC 8-K) and court opinions (CourtListener) of the big players, kept whole.
  * the built-in catalog feeds the poller has already read. An operator's own or private feed is never matched here.

The poller's second_brain_rss run is the only writer (NEWS_LANES_ENABLED=1; the tracked default is off). It writes one
file (ITEMS_PATH); the runner's Intel tab merges that file into the matching category, and the same run files each item
to the vault. CONTEXT_PATH holds the extra terms that scripts/vault-master-promote.py adds when an approved lane-spec
change names a genre: each one widens its category's lane at the next run.
"""
from __future__ import annotations

import gzip
import io
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

ITEMS_PATH = Path("/var/lib/corporatetraveldc/news_lanes.json")
CONTEXT_PATH = Path("/var/lib/corporatetraveldc/rss_lane_context.json")

GDELT_URL = "https://data.gdeltproject.org/gdeltv3/gal/{stamp}00.gal.json.gz"
GDELT_CITE = "GDELT Project, https://www.gdeltproject.org/"
GDELT_LAG_MIN = 120         # the newest file seen on 2026-12-25 was 71 minutes old
GDELT_MAX_BACK_MIN = 360    # after an outage, start here and say what was skipped
GDELT_MAX_MB = 40           # compressed bytes per run
GDELT_MAX_RAW = 64 << 20    # bytes of one file after decompression

NEWS_DAYS, DIRECT_DAYS = 7, 45
MAX_ITEMS, MAX_NEW_PER_LANE = 1500, 25

_SEC = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&type=8-K&dateb=&owner=include&count=20"
        "&output=atom&CIK=")
_CL = "https://www.courtlistener.com/feed/search/?type=o&order_by=dateFiled+desc&q=caseName%3A%28{}%29"
DIRECT_FEEDS: list[tuple[str, str]] = [(f"SEC filings: {n}", _SEC + cik) for n, cik in (
    ("flyExclusive", "0001843973"), ("Surf Air Mobility", "0001936224"), ("Wheels Up", "0001819516"),
    ("Joby Aviation", "0001819848"), ("Archer Aviation", "0001824502"), ("Strata (formerly Blade)", "0001779128"),
    ("Uber", "0001543151"), ("Lyft", "0001759509"), ("Royal Caribbean", "0000884887"), ("Carnival", "0000815097"),
    ("Airbnb", "0001559720"), ("Global Business Travel Group", "0001820872"), ("Marriott", "0001048286"),
    ("Hilton", "0001585689"), ("Hyatt", "0001468174"),
    # 2026-12-26 (lane H): energy companies; their filings go to energy_transition (DIRECT_CATEGORY). CIKs checked
    # against SEC's own company name on 2026-12-26.
    ("Oklo", "0001849056"), ("NuScale Power", "0001822966"), ("Constellation Energy", "0001868275"),
    ("Vistra", "0001692819"), ("Centrus Energy", "0001065059"), ("Nano Nuclear Energy", "0001923891"),
    ("Plug Power", "0001093691"))] + [(f"Court opinions: {n}", _CL.format(q)) for n, q in (
    ("private aviation", "NetJets+OR+Flexjet+OR+VistaJet+OR+%22Wheels+Up%22+OR+flyExclusive+OR+%22Surf+Air%22"),
    ("gig platforms", "Uber+OR+Lyft+OR+DoorDash+OR+Instacart"),
    ("ground transport", "limousine+OR+motorcoach+OR+chauffeur"),
    ("maritime", "%22Royal+Caribbean%22+OR+%22Carnival+Corporation%22+OR+%22Norwegian+Cruise%22+OR+Maersk"),
    ("passenger rail", "Amtrak+OR+%22National+Railroad+Passenger%22+OR+Brightline"),
    ("hotels", "Marriott+OR+%22Hilton+Worldwide%22+OR+Hyatt+OR+Airbnb"))]

# The BBC and the Guardian are left out on purpose: the BBC's terms refuse picking metadata out of its feeds, and the
# Guardian's terms could not be read from here on 2026-12-25.
WORLD_FEEDS: list[tuple[str, str]] = [
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ("Yonhap (Korea)", "https://en.yna.co.kr/RSS/news.xml"),
    ("The Korea Herald", "https://www.koreaherald.com/rss/newsAll"),
    ("The Japan Times", "https://www.japantimes.co.jp/feed/"),
    ("Nikkei Asia", "https://asia.nikkei.com/rss/feed/nar"),
    ("DW Business", "https://rss.dw.com/rdf/rss-en-bus"),
    ("France 24", "https://www.france24.com/en/rss"),
    ("The Straits Times Business", "https://www.straitstimes.com/news/business/rss.xml"),
    ("CNA Business", "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml&category=6936"),
    ("SCMP Business", "https://www.scmp.com/rss/92/feed"),
    ("The Hindu Business", "https://www.thehindu.com/business/feeder/default.rss"),
    ("ABC News Australia", "https://www.abc.net.au/news/feed/51892/rss.xml"),
    ("Africanews", "https://www.africanews.com/feed/rss"),
    ("MercoPress", "https://en.mercopress.com/rss/"),
    ("The National (UAE)", "https://www.thenationalnews.com/arc/outboundfeeds/rss/?outputType=xml"),
    ("European Commission", "https://ec.europa.eu/commission/presscorner/api/rss?language=en"),
]

# 2026-12-26 (lane H): a direct feed whose items belong to a category other than industry_legal.
DIRECT_CATEGORY: dict[str, str] = {f"SEC filings: {n}": "energy_transition" for n in (
    "Oklo", "NuScale Power", "Constellation Energy", "Vistra", "Centrus Energy", "Nano Nuclear Energy", "Plug Power")}

_LEGAL = (
    r"lawsuit|sued|sues|suing|settle[sd]?|settlement|court|judge|ruling|fined|fines|penalt(?:y|ies)|regulators?|"
    r"enforcement|investigat\w+|indict\w+|charged|sanction\w*|bankrupt\w*|insolven\w+|chapter 11|administration order|"
    r"compliance|antitrust|class action|attorney general|recall|grounded|licen[cs]e\w*|directive|legislation|bill|ban|"
    r"banned|probe|inquiry|tribunal|data breach|GDPR|detained|seized|delist\w*|notice")
_PRIVATE_AVIATION = (
    r"private jets?|business jets?|business aviation|bizjets?|fractional ownership|jet charter|charter jet|"
    r"air charter|NetJets|Flexjet|VistaJet|Vista Global|Wheels Up|Bond Aviation|flyExclusive|Surf Air|Jet Aviation|"
    r"Luxaviation|Gulfstream (?:Aerospace|G\d+|jet)|Bombardier|Dassault Falcon|Embraer|Joby|Archer Aviation|eVTOL")
_CHAUFFEUR = (
    r"chauffeurs?|chauffeured|limousines?|black car|motorcoach\w*|Blacklane|Uber Black|Carey International|EmpireCLS|"
    r"Wheely|private hire|coach operators?|charter bus\w*")
_GIG = (
    r"gig (?:workers?|economy|work)|platform work(?:ers?)?|rideshar\w+|ride-hailing|ride-sharing|Uber|Lyft|DoorDash|"
    r"Instacart|Deliveroo|Glovo|Just Eat|independent contractors?|misclassif\w+|delivery riders?")
# 2026-12-26 (operator, research lane G): faults in the driver and navigation apps. The lane needs an app name and a
# fault word, both in the headline. Bare "crash", "pin", "wrong way" and "navigation" are left out: they match road
# accidents and other news.
_GIG_APPS = (
    r"Uber|Lyft|DoorDash|Dashers?|Instacart|Grubhub|Amazon Flex|Spark Driver|Google Maps|Apple Maps|Waze|"
    r"rideshare (?:apps?|drivers?)|driver app|delivery app")
_APP_FAULTS = (
    r"wrong (?:address(?:es)?|locations?|places?|house|turn|pin|destinations?)|GPS|glitch\w*|outages?|"
    r"app (?:crash\w*|down|bugs?|update|fail\w*)|navigation (?:bugs?|errors?|fail\w*)|map pins?|misplaced pins?|"
    r"misrout\w*|geocod\w*|spoof\w*|not working|stopped working")
# 2026-12-26 (operator, research lane H): energy as a whole and where it meets the business. One category, seven
# angles, the narrow ones first (the first lane of a category wins). Company names that make product news every day
# (Joby, Tesla) are left out, so a headline needs an energy word.
_ENERGY_AVIATION = (
    r"sustainable aviation fuels?|SAF|e-SAF|e-fuels?|power-to-liquids?|biojet|"
    r"hydrogen[- ](?:powered |electric )?(?:aircraft|planes?|aviation|flights?|airliners?)|"
    r"(?:battery|electric)[- ](?:powered |electric )?(?:aircraft|planes?|aviation|flights?|air taxis?|eVTOLs?)|"
    r"ZeroAvia|Heart Aerospace|Eviation|H2FLY|Universal Hydrogen|ZEROe|jet fuel")
_ENERGY_EV = (
    r"electric vehicles?|EVs?|EV (?:charging|chargers?|batter(?:y|ies)|sales|tax|fees?|registration)|"
    r"charging (?:stations?|networks?|corridors?)|NACS|road (?:user|usage) charges?|mileage[- ]based (?:fees?|tax\w*)|"
    r"congestion pricing|solid-state batter(?:y|ies)|electric (?:trucks?|buses|fleets?)")
_ENERGY_DATACENTER = (
    r"data cent(?:er|re)s?|hyperscal\w+|AI (?:power|energy|electricity) (?:demand|use|needs)|"
    r"power purchase agreements?|behind-the-meter")
_ENERGY_NUCLEAR = (
    r"nuclear (?:power|plants?|reactors?|energy|fuel|fusion|startups?|projects?)|small modular reactors?|SMRs?|"
    r"microreactors?|advanced reactors?|Natrium|TerraPower|NuScale|Oklo|X-energy|Kairos Power|Holtec|Westinghouse|"
    r"AP1000|HALEU|uranium|Centrus|fusion (?:energy|power|reactors?|startups?)|Commonwealth Fusion|Helion")
_ENERGY_HYDROGEN = (
    r"hydrogen|electroly[sz]\w+|fuel cells?|green ammonia|Plug Power|Ballard Power|Nel ASA")
_ENERGY_OIL_SHIPPING = (
    r"oil prices?|crude(?: oil)?|Brent|WTI|OPEC\+?|refiner(?:y|ies|s)|diesel|gasoline prices?|petrol prices?|"
    r"bunker fuel|LNG|oil tankers?|tankers?|tanker rates|freight rates|container rates|"
    r"shipping (?:delays?|costs?|rates|disruptions?|routes?)|Red Sea|Strait of Hormuz|Hormuz|Suez Canal|Panama Canal|"
    r"Houthis?|shadow fleet|oil supply|fuel (?:prices?|costs?|bills)|fuel surcharges?")
_ENERGY_RENEWABLES = (
    r"solar|wind (?:power|farms?|energy|turbines?|projects?)|offshore wind|renewables?|renewable energy|"
    r"battery storage|energy storage|grid (?:operators?|reliability|interconnection|capacity)|power grids?|"
    r"transmission lines?|geothermal|clean energy|energy transition|FERC|PJM|ERCOT")
# The lean into luxury and maritime: a luxury or shipping word in the headline, and an energy or delay word too.
_LUXURY = (
    r"superyachts?|yachts?|private jets?|business jets?|cruise (?:ships?|lines?)|luxury (?:travel|hotels?|resorts?|"
    r"brands?)|five-star")
_SHIPPING = (
    r"oil tankers?|tankers?|container ships?|cargo ships?|shipping (?:lines?|companies|industry|lanes?)|shipowners?|"
    r"ports?|cruise (?:ships?|lines?)|superyachts?|freight")
_ENERGY_HOOK = (
    r"fuel|fuels|SAF|surcharges?|emissions|carbon|hydrogen|electric|LNG|oil prices?|diesel|bunker\w*|net zero|"
    r"batter(?:y|ies)|delays?|disruptions?|freight rates|Red Sea|Hormuz|Suez|Panama Canal|rerout\w+")
# (lane, RSS category, sector terms, a legal word is needed). The categories stay separate: what happens to the
# companies around us is industry_legal; the frame our own controls answer to is compliance_governance.
LANES: list[tuple[str, str, str, bool]] = [
    ("private_aviation_legal", "industry_legal", _PRIVATE_AVIATION, True),
    ("commercial_aviation_legal", "industry_legal",
     r"airlines?|airports?|air traffic|FAA|EASA|Boeing|Airbus|NTSB|aviation", True),
    ("maritime_legal", "industry_legal",
     r"superyachts?|yachts?|cruise ships?|cruise lines?|Royal Caribbean|Carnival (?:Corp\w*|Cruise)|MSC Cruises|Maersk|"
     r"Hapag-Lloyd|oil tankers?|container ships?|cargo ships?|coast guard|port state control|"
     r"shipping (?:line|lines|company|industry|lanes?)|shipowners?|seafarers?|maritime", True),
    ("rail_legal", "industry_legal",
     r"Amtrak|Brightline|Eurostar|Network Rail|Deutsche Bahn|SNCF|JR East|high-speed rail|railways?|railroads?|"
     r"passenger rail|freight rail|passenger trains?|commuter rail|train (?:crash|derail\w+|strike|operators?|services?)|"
     r"derail\w+", True),
    ("chauffeur_legal", "industry_legal", _CHAUFFEUR, True),
    ("gig_legal", "industry_legal", _GIG, True),
    ("hospitality_legal", "industry_legal",
     r"hotels?|hoteliers?|hospitality industry|Airbnb|short-term rentals?|Marriott|Hilton|Hyatt|Accor|IHG|"
     r"Four Seasons|Rosewood|Belmond|Amex GBT|BCD Travel|business travel|corporate travel", True),
    ("privacy_governance", "compliance_governance",
     r"data brokers?|privacy law|AI governance|AI Act|ISO 42001|data protection|location data|GDPR", True),
    ("private_aviation_news", "aviation", _PRIVATE_AVIATION, False),
    ("chauffeur_news", "travel_trends", _CHAUFFEUR, False),
    ("gig_app_faults", "gig_economy", _GIG_APPS, False),          # before gig_news: the first lane of a category wins
    ("gig_news", "gig_economy", _GIG, False),
    ("energy_aviation", "energy_transition", _ENERGY_AVIATION, False),
    ("energy_ev", "energy_transition", _ENERGY_EV, False),
    ("energy_data_centers", "energy_transition", _ENERGY_DATACENTER, False),
    ("energy_nuclear", "energy_transition", _ENERGY_NUCLEAR, False),
    ("energy_hydrogen", "energy_transition", _ENERGY_HYDROGEN, False),
    ("energy_oil_shipping", "energy_transition", _ENERGY_OIL_SHIPPING, False),
    ("energy_renewables", "energy_transition", _ENERGY_RENEWABLES, False),
    ("luxury_energy", "concierge_luxury_travel", _LUXURY, False),
    ("maritime_energy", "trains_yachts", _SHIPPING, False),
]
# Law-firm shareholder alerts and local crime: a sector word in the headline, nothing about the sector.
_SPAM = re.compile(r"\b(?:shareholder alert|deadline alert|investor alert|class action deadline|levi & korsinsky|"
                   r"rosen law|pomerantz|law offices of|shooting|stabb\w*|murder\w*|recipes?|horoscopes?|drug bust|"
                   r"smuggl\w*|hoax|body found|found dead|kg (?:of )?gold)\b", re.I)


def _rx(terms: str) -> re.Pattern:
    return re.compile(rf"\b(?:{terms})\b", re.I)


_LEGAL_RX = _rx(_LEGAL)
_LANES_RX = [(lane, cat, _rx(terms), legal) for lane, cat, terms, legal in LANES]
_NEEDS = {"gig_app_faults": _rx(_APP_FAULTS), "luxury_energy": _rx(_ENERGY_HOOK), "maritime_energy": _rx(_ENERGY_HOOK)}                      # lane -> a second word that the headline must have
_LEGAL_CATEGORIES = frozenset({"industry_legal", "compliance_governance"})


# --- the context file: terms from promoted lane-spec changes ----------------------------------------------------------

def _read(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: Path, doc: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def load_context() -> dict:
    """{category: [{id, lane, terms, note, at}]}; {} when there is none."""
    return _read(CONTEXT_PATH)


def save_context(ctx: dict) -> None:
    _write(CONTEXT_PATH, ctx)


def context_lanes(ctx: dict) -> list[tuple[str, str, re.Pattern, bool]]:
    """One extra lane per category in the context. The terms are literal words, never patterns."""
    out = []
    for cat, entries in ctx.items():
        terms = [str(t).strip() for e in entries if isinstance(e, dict) for t in e.get("terms") or []]
        terms = sorted({t for t in terms if 4 <= len(t) <= 60})[:60]
        if terms:
            out.append((f"spec_{cat}", cat, _rx("|".join(re.escape(t) for t in terms)), cat in _LEGAL_CATEGORIES))
    return out


def suggest_category(text: str) -> str:
    """The RSS category whose sector words the text uses most, or ''. For a spec change that names no genre."""
    score: dict[str, int] = {}
    for lane, cat, rx, legal in _LANES_RX:
        if lane in _NEEDS and not _NEEDS[lane].search(text or ""):
            continue
        n = len(rx.findall(text or ""))
        if n and (not legal or _LEGAL_RX.search(text)):
            score[cat] = score.get(cat, 0) + n
    return max(score, key=score.get) if score else ""


# --- the matcher ------------------------------------------------------------------------------------------------------

def match(title: str, desc: str, lanes=None) -> dict[str, str]:
    """{category: lane} for one headline; the first lane of a category wins. A legal lane needs a sector word in the
    title and a legal word in the title or the description, or the other way round."""
    title, desc = title or "", (desc or "")[:600]
    if not title or _SPAM.search(title):
        return {}
    legal_title = bool(_LEGAL_RX.search(title))
    legal_any = legal_title or bool(_LEGAL_RX.search(desc))
    out: dict[str, str] = {}
    for lane, cat, rx, legal in (lanes if lanes is not None else _LANES_RX):
        if cat in out or (legal and not legal_any) or (lane in _NEEDS and not _NEEDS[lane].search(title)):
            continue
        if rx.search(title) or (legal and legal_title and rx.search(desc)):
            out[cat] = lane
    return out


def title_key(title: str) -> str:
    return re.sub(r"\W+", "", (title or "").lower())[:70]


def _when(raw: str) -> datetime | None:
    raw = (raw or "").strip()
    try:
        if raw[:4].isdigit():
            d = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        else:
            from email.utils import parsedate_to_datetime
            d = parsedate_to_datetime(raw)
    except (ValueError, TypeError, IndexError):
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _iso(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


class Collector:
    """One run. add_news() matches a headline; add_direct() keeps an item whole; save() writes the file."""

    def __init__(self, now: datetime | None = None):
        self.now = now or datetime.now(timezone.utc)
        self.doc = _read(ITEMS_PATH)
        self.items: list[dict] = [i for i in self.doc.get("items", []) if self._fresh(i)]
        self._links = {(i["category"], i["link"]) for i in self.items}
        self._titles = {(i["category"], title_key(i["title"])) for i in self.items if i["via"] != "direct"}
        self.lanes = _LANES_RX + context_lanes(load_context())
        self.new: dict[str, int] = {}
        self.dropped: dict[str, int] = {}

    def _fresh(self, i: dict) -> bool:
        d = _when(i.get("published", ""))
        return d is not None and self.now - d <= timedelta(days=DIRECT_DAYS if i.get("via") == "direct" else NEWS_DAYS)

    def _add(self, category: str, lane: str, it: dict, source: str, via: str) -> None:
        link = (it.get("link") or "").strip()
        title = re.sub(r"\s+", " ", it.get("title") or "").strip()[:300]
        if not title or not link.startswith(("https://", "http://")) or len(link) > 1000 or (category, link) in self._links:
            return
        d = _when(it.get("published", ""))
        if it.get("published") and d is None:
            return                                  # a date we cannot read could be years old
        d = min(d or self.now, self.now)            # an undated item takes the time we first saw it
        rec = {"category": category, "lane": lane, "title": title, "link": link,
               "summary": (it.get("description") or "")[:600], "published": _iso(d), "source": source[:80], "via": via,
               "filed": False}
        if not self._fresh(rec):
            return
        if via != "direct":
            if (category, title_key(title)) in self._titles:
                return                              # the same agency story in another outlet
            if self.new.get(lane, 0) >= MAX_NEW_PER_LANE:
                self.dropped[lane] = self.dropped.get(lane, 0) + 1
                return
            self._titles.add((category, title_key(title)))
        self._links.add((category, link))
        self.new[lane] = self.new.get(lane, 0) + 1
        self.items.append(rec)

    def add_news(self, it: dict, source: str, via: str = "feed", own_category: str = "") -> None:
        """own_category: the catalog category the item already shows in, so it is not listed there twice."""
        for cat, lane in match(it.get("title", ""), it.get("description", ""), self.lanes).items():
            if cat != own_category:
                self._add(cat, lane, it, source, via)

    def add_direct(self, it: dict, source: str) -> None:
        cat = DIRECT_CATEGORY.get(source, "industry_legal")
        self._add(cat, "filings_and_courts" if cat == "industry_legal" else "filings", it, source, "direct")

    def read_gdelt(self, get, deadline: float, clock=time.monotonic) -> str:
        """Every archive minute since the last run, up to GDELT_LAG_MIN ago. get(url) -> (status, bytes). Stops at the
        deadline, at the size cap or on an unexpected answer, and the next run goes on from there."""
        end = (self.now - timedelta(minutes=GDELT_LAG_MIN)).replace(second=0, microsecond=0, tzinfo=None)
        oldest = end - timedelta(minutes=GDELT_MAX_BACK_MIN)
        note = ""
        try:
            cur = datetime.strptime(self.doc.get("gdelt_next", ""), "%Y%m%d%H%M")
            if cur < oldest:
                note, cur = f", skipped {int((oldest - cur).total_seconds() // 60)} min of backlog", oldest
        except ValueError:
            cur = end - timedelta(minutes=120)
        files = size = titles = 0
        while cur <= end and clock() < deadline and size < GDELT_MAX_MB << 20:
            status, data = get(GDELT_URL.format(stamp=cur.strftime("%Y%m%d%H%M")))
            if status == 200:
                files, size = files + 1, size + len(data)
                titles += self._gdelt_file(data)
            elif status != 404:
                note += f", stopped on HTTP {status}"
                break
            cur += timedelta(minutes=1)
        self.doc["gdelt_next"] = cur.strftime("%Y%m%d%H%M")
        return f"GDELT {files} files, {size / 1e6:.1f} MB, {titles} English titles, next {self.doc['gdelt_next']}Z{note}"

    def _gdelt_file(self, data: bytes) -> int:
        n = 0
        try:
            with gzip.open(io.BytesIO(data)) as fh:
                raw = 0
                while raw < GDELT_MAX_RAW and (ln := fh.readline(1 << 20)):
                    raw += len(ln)
                    try:
                        r = json.loads(ln)
                    except ValueError:
                        continue
                    if not isinstance(r, dict) or r.get("lang") != "en" or not isinstance(r.get("title"), str):
                        continue
                    n += 1
                    self.add_news({"title": r["title"], "link": str(r.get("url") or ""),
                                   "description": str(r.get("desc") or ""), "published": str(r.get("date") or "")},
                                  str(r.get("outletName") or r.get("domain") or "GDELT"), via="gdelt")
        except (OSError, EOFError) as e:
            log.warning("news_lanes: a GDELT file did not decompress: %s", type(e).__name__)
        return n

    def unfiled(self) -> list[dict]:
        return [i for i in self.items if not i.get("filed")]

    def save(self) -> None:
        self.items = sorted(self.items, key=lambda i: i["published"], reverse=True)[:MAX_ITEMS]
        self.doc.update(updated=_iso(self.now), cite=GDELT_CITE, items=self.items)
        _write(ITEMS_PATH, self.doc)


# --- the reader (runner) ----------------------------------------------------------------------------------------------

_VIAS = ("direct", "feed", "gdelt")
_cache: tuple[float, dict] = (0.0, {})


def items_for(category: str) -> list[dict]:
    """The lane items of one category, newest first, in the runner's item shape. [] when nothing was collected."""
    global _cache
    try:
        mtime = ITEMS_PATH.stat().st_mtime
    except OSError:
        return []
    if _cache[0] != mtime:
        _cache = (mtime, _read(ITEMS_PATH))
    now = datetime.now(timezone.utc)            # the poller drops old items too; this holds if its lanes are off
    oldest = {v: _iso(now - timedelta(days=DIRECT_DAYS if v == "direct" else NEWS_DAYS)) for v in _VIAS}
    return [{"title": i["title"], "link": i["link"], "summary": i["summary"][:280], "published": i["published"],
             "source": f"{i['source']} (via GDELT)" if i["via"] == "gdelt" else i["source"]}
            for i in _cache[1].get("items", []) if i.get("category") == category and i["published"] >= oldest[i["via"]]]
