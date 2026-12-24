"""
shared.ssrf_guard -- host/IP validation for server-side fetches of
caller-supplied or admin-configured URLs.

2026-08-26 (Opus blind review C-13): extracted from runner/main.py's
rss_custom() fix so poller.osint_monitor's admin-configured feed_urls
fetch path can use the same check -- both are "this process makes an
outbound HTTP request to a URL that ultimately traces back to something
other than a hardcoded, reviewed source," the class of bug SSRF is.

2026-08-26 follow-up (found live, same day): plain socket.getaddrinfo()
has NO timeout of its own -- a single feed whose hostname's DNS
resolution hangs (dead resolver, black-holed query, slow authoritative
server) blocked here indefinitely, with nothing downstream to catch it.
This defeated osint_monitor.py's own FETCH_TIMEOUT=20s on the httpx.get()
that comes AFTER this check, since the hang happened before the fetch
ever started. Confirmed live: `Skill osint-monitor timed out after 2000s`
fired on every single poller cycle since this guard was added -- the
skill-level watchdog was the only thing ever stopping it. Wrapped in a
bounded thread with a short deadline; a DNS resolution that can't
complete in DNS_TIMEOUT_SECS is treated as unsafe (fail closed) rather
than hung forever.
"""
import ipaddress
import socket
from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FutureTimeoutError
from urllib.parse import urljoin, urlsplit, urlunsplit

DNS_TIMEOUT_SECS = 5
MAX_REDIRECTS = 3


class UnsafeURL(ValueError):
    """The URL (or a redirect hop) is not a public http(s) destination."""


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _bad_ip(ip) -> bool:
    """Anything not globally routable. 2026-11-29: the old private/loopback/... test let the tailnet's CGNAT range
    (100.64.0.0/10, where this box and every peer live) through, because Python does not count it as private."""
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return _bad_ip(ip.ipv4_mapped)
        if ip in _NAT64:
            return _bad_ip(ipaddress.ip_address(int(ip) & 0xFFFFFFFF))
    return (not ip.is_global) or ip.is_multicast


def resolve_public(url: str, resolver=None) -> tuple[str, list[str]]:
    """(hostname, validated addresses) for a public http(s) URL, or raise UnsafeURL. EVERY address the name
    resolves to must be public (2026-11-29: a mixed answer is refused, not filtered)."""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURL("only http(s) URLs")
    host = parsed.hostname
    if not host:
        raise UnsafeURL("URL has no host")
    if parsed.username or parsed.password:
        raise UnsafeURL("credentials in a URL are not allowed")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _bad_ip(literal):
            raise UnsafeURL("URL resolves to a private/internal address")
        return host, [host]
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(resolver or socket.getaddrinfo, host, None)
        addrs = sorted({info[4][0] for info in future.result(timeout=DNS_TIMEOUT_SECS)},
                       key=lambda a: ":" in a)          # IPv4 first, then IPv6
    except socket.gaierror as e:
        raise UnsafeURL(f"could not resolve host: {e}") from None
    except _FutureTimeoutError:
        raise UnsafeURL(f"DNS resolution did not complete within {DNS_TIMEOUT_SECS}s") from None
    finally:
        pool.shutdown(wait=False)
    if not addrs:
        raise UnsafeURL("no address")
    for addr in addrs:
        try:
            ip = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            raise UnsafeURL(f"unresolvable address {addr!r}") from None
        if _bad_ip(ip):
            raise UnsafeURL("URL resolves to a private/internal address")
    return host, addrs


def _pinned(url: str, addr: str) -> tuple[str, dict, dict]:
    """The request URL with the validated address in place of the name, plus the Host header and the TLS SNI
    name, so the connection goes to the address that was checked (no second DNS lookup, no rebinding) while the
    certificate is still verified against the real hostname."""
    p = urlsplit(url)
    ip_host = f"[{addr}]" if ":" in addr else addr
    netloc = ip_host + (f":{p.port}" if p.port else "")
    host_header = p.hostname + (f":{p.port}" if p.port else "")
    ext = {"sni_hostname": p.hostname} if p.scheme == "https" else {}
    return urlunsplit((p.scheme, netloc, p.path or "/", p.query, "")), {"Host": host_header}, ext


def _next_hop(url: str, resp, hops: int, max_redirects: int) -> str | None:
    if resp.status_code not in (301, 302, 303, 307, 308):
        return None
    loc = resp.headers.get("location")
    if not loc:
        return None
    if hops >= max_redirects:
        raise UnsafeURL(f"more than {max_redirects} redirects")
    nxt = urljoin(url, loc)
    if urlsplit(url).scheme == "https" and urlsplit(nxt).scheme != "https":
        raise UnsafeURL("redirect from https to http refused")
    return nxt


def _allowed_base(url: str, allow_bases) -> bool:
    """True when URL is on one of ALLOW_BASES exactly (scheme, host, port): a reviewed internal service such as the
    self-hosted RSS-Bridge. Nothing else internal is ever reachable."""
    p = urlsplit(url)
    for base in allow_bases or ():
        b = urlsplit(base)
        if (p.scheme, p.hostname, p.port) == (b.scheme, b.hostname, b.port):
            return True
    return False


def _target(url: str, allow_bases, resolver):
    if _allowed_base(url, allow_bases):
        return url, {}, {}
    _host, addrs = resolve_public(url, resolver)
    return _pinned(url, addrs[0])


def safe_get(url: str, *, headers: dict | None = None, timeout: float = 15, max_redirects: int = MAX_REDIRECTS,
             client=None, resolver=None, allow_bases=(), follow_redirects: bool = True):
    """GET a public URL safely: every hop is resolved once, every address checked, and the connection pinned to
    the checked address (SNI and certificate checks still use the hostname); redirects are followed by hand, at
    most MAX_REDIRECTS, each re-checked, never https -> http. Returns the final httpx.Response; raises UnsafeURL
    or httpx errors.
    2026-12-24: follow_redirects=False returns the first response as it is, a redirect included. The caller then
    reads its Location header and never connects to the redirect target (common.wayback_save)."""
    import httpx
    own = client is None
    c = client or httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False)
    try:
        hops = 0
        while True:
            purl, hh, ext = _target(url, allow_bases, resolver)
            resp = c.get(purl, headers={**(headers or {}), **hh}, extensions=ext, follow_redirects=False)
            if not follow_redirects:
                return resp
            nxt = _next_hop(url, resp, hops, max_redirects)
            if nxt is None:
                return resp
            url, hops = nxt, hops + 1
    finally:
        if own:
            c.close()


async def safe_get_async(client, url: str, *, headers: dict | None = None, timeout: float = 15,
                         max_redirects: int = MAX_REDIRECTS, resolver=None, allow_bases=()):
    """safe_get for an httpx.AsyncClient (the caller's client; its own follow_redirects setting is ignored)."""
    import asyncio
    hops = 0
    while True:
        purl, hh, ext = await asyncio.to_thread(_target, url, allow_bases, resolver)
        resp = await client.get(purl, headers={**(headers or {}), **hh}, extensions=ext, timeout=timeout,
                                follow_redirects=False)
        nxt = _next_hop(url, resp, hops, max_redirects)
        if nxt is None:
            return resp
        url, hops = nxt, hops + 1


def is_safe_public_url(url: str) -> tuple[bool, str]:
    """Resolve the URL's hostname and reject anything that lands in a
    private/loopback/link-local/reserved/multicast range. Returns
    (is_safe, reason_if_not). Does not itself fetch the URL.
    2026-11-29: a CHECK only -- a later fetch resolves the name again (rebinding). Fetch with safe_get /
    safe_get_async, which pin the checked address."""
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host:
        return False, "URL has no host"
    # NOT a context manager on purpose: `with ThreadPoolExecutor()` calls
    # shutdown(wait=True) on exit, which would block on the very same
    # hung getaddrinfo() call we're trying to time out on -- reintroducing
    # the exact indefinite hang this fix exists to prevent. shutdown(wait=
    # False) lets the orphaned resolver thread finish (or not) on its own
    # in the background without this function ever waiting on it again.
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(socket.getaddrinfo, host, None)
        addrs = {info[4][0] for info in future.result(timeout=DNS_TIMEOUT_SECS)}
    except socket.gaierror as e:
        return False, f"could not resolve host: {e}"
    except _FutureTimeoutError:
        return False, f"DNS resolution did not complete within {DNS_TIMEOUT_SECS}s"
    finally:
        pool.shutdown(wait=False)
    for addr in addrs:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False, f"unresolvable address {addr!r}"
        if _bad_ip(ip):
            return False, "URL resolves to a private/internal address"
    return True, ""
