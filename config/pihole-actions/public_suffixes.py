"""config/pihole-actions/public_suffixes.py -- the zones an agent wildcard (or a country-block exclusion) never
covers. The same list as src/common/pihole_requests.py PUBLIC_SUFFIXES (a test keeps the two equal): the route
checks first, the root applier checks again with this copy, installed beside it."""
from __future__ import annotations

PUBLIC_SUFFIXES = frozenset("""
co.uk org.uk ac.uk gov.uk me.uk ltd.uk plc.uk net.uk com.au net.au org.au edu.au gov.au co.nz org.nz co.jp ne.jp
or.jp ac.jp go.jp co.kr or.kr com.cn net.cn org.cn gov.cn com.hk com.tw com.sg com.my co.in net.in org.in gov.in
com.br net.br org.br gov.br com.mx com.ar co.za org.za com.tr com.ru com.ua co.il com.sa com.eg com.pk com.ng
co.id com.ph com.vn co.th eu.com uk.com us.com gb.net
github.io githubusercontent.com gitlab.io pages.dev workers.dev netlify.app vercel.app herokuapp.com appspot.com
blogspot.com web.app firebaseapp.com azurewebsites.net cloudapp.net trafficmanager.net amazonaws.com cloudfront.net
elasticbeanstalk.com s3.amazonaws.com fastly.net global.ssl.fastly.net akamaihd.net akamaized.net edgekey.net
edgesuite.net azureedge.net r2.dev fly.dev onrender.com repl.co glitch.me ngrok.io ngrok-free.app duckdns.org
dyndns.org no-ip.org
""".split())


def wildcard_refusal(d: str) -> str | None:
    """None when a wildcard on D is allowed, else the reason it is refused."""
    if len(d.split(".")) < 2:
        return "a wildcard on a top-level domain is refused"
    if d in PUBLIC_SUFFIXES:
        return "a wildcard on a public suffix or a shared hosting zone is refused"
    return None
