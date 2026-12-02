"""tests/shared/test_ssrf_guard_pinned.py -- 2026-11-29: the pinned, redirect-safe fetch in shared.ssrf_guard.
No network: a fake resolver and httpx MockTransport. Documentation-range and synthetic tailnet addresses only."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from shared import ssrf_guard as g  # noqa: E402

PUBLIC = "1.1.1.1"           # a global address (never contacted: MockTransport); on the public scrub's allowlist


def res(table):
    def r(host, _port):
        if host not in table:
            raise __import__("socket").gaierror("nx")
        return [(None, None, None, None, (a, 0)) for a in table[host]]
    return r


@pytest.mark.parametrize("addr", ["100.64.0.11", "127.0.0.1", "10.x.x.x", "169.254.169.254",
                                  "fd7a:115c:a1e0::11", "::1", "::ffff:100.64.0.11", "64:ff9b::7f00:1", "192.0.2.10",
                                  "ff02::1", "0.0.0.0"])
def test_non_global_addresses_are_refused(addr):
    with pytest.raises(g.UnsafeURL):
        g.resolve_public("https://feed.example/x", res({"feed.example": [addr]}))


def test_the_tailnet_range_fails_the_legacy_check_too():
    ok, _ = g.is_safe_public_url("http://100.64.0.11:8000/")
    assert not ok


def test_a_mixed_answer_is_refused_not_filtered():
    with pytest.raises(g.UnsafeURL):
        g.resolve_public("https://feed.example/", res({"feed.example": [PUBLIC, "100.64.0.11"]}))


@pytest.mark.parametrize("url", ["file:///etc/passwd", "gopher://x/", "https://u:p@feed.example/", "https:///nohost"])
def test_bad_urls(url):
    with pytest.raises(g.UnsafeURL):
        g.resolve_public(url, res({"feed.example": [PUBLIC]}))


def test_connection_is_pinned_with_host_and_sni():
    seen = []

    def handler(req):
        seen.append((str(req.url), req.headers["host"], req.extensions.get("sni_hostname")))
        return httpx.Response(200, text="ok")

    c = httpx.Client(transport=httpx.MockTransport(handler))
    r = g.safe_get("https://feed.example:8443/a?b=1", client=c, resolver=res({"feed.example": [PUBLIC]}))
    assert r.status_code == 200
    assert seen == [(f"https://{PUBLIC}:8443/a?b=1", "feed.example:8443", "feed.example")]


def test_redirect_to_the_tailnet_is_refused():
    def handler(req):
        return httpx.Response(302, headers={"location": "http://box.internal:8000/admin"})

    c = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(g.UnsafeURL):
        g.safe_get("http://feed.example/", client=c,
                   resolver=res({"feed.example": [PUBLIC], "box.internal": ["100.64.0.5"]}))


def test_https_to_http_downgrade_and_redirect_cap():
    def down(req):
        return httpx.Response(301, headers={"location": "http://feed.example/"})

    with pytest.raises(g.UnsafeURL):
        g.safe_get("https://feed.example/", client=httpx.Client(transport=httpx.MockTransport(down)),
                   resolver=res({"feed.example": [PUBLIC]}))

    def loop(req):
        return httpx.Response(302, headers={"location": "/again"})

    with pytest.raises(g.UnsafeURL):
        g.safe_get("https://feed.example/", client=httpx.Client(transport=httpx.MockTransport(loop)),
                   resolver=res({"feed.example": [PUBLIC]}), max_redirects=3)
    with pytest.raises(g.UnsafeURL):
        g.safe_get("https://feed.example/", client=httpx.Client(transport=httpx.MockTransport(loop)),
                   resolver=res({"feed.example": [PUBLIC]}), max_redirects=0)


def test_a_redirect_is_followed_and_rechecked():
    def handler(req):
        if req.headers["host"] == "a.example":
            return httpx.Response(302, headers={"location": "https://b.example/feed"})
        return httpx.Response(200, text="<rss/>")

    r = g.safe_get("https://a.example/", client=httpx.Client(transport=httpx.MockTransport(handler)),
                   resolver=res({"a.example": [PUBLIC], "b.example": [PUBLIC]}))
    assert r.text == "<rss/>"


def test_only_the_exact_allowed_base_is_internal():
    bridge = "http://100.64.0.11:3001"
    seen = []

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(200, text="<rss/>")

    c = httpx.Client(transport=httpx.MockTransport(handler))
    g.safe_get(f"{bridge}/?action=display", client=c, allow_bases=(bridge,), resolver=res({}))
    assert seen == [f"{bridge}/?action=display"]
    with pytest.raises(g.UnsafeURL):                       # another port on the same address
        g.safe_get("http://100.64.0.11:8000/", client=c, allow_bases=(bridge,), resolver=res({}))


def test_async_variant():
    def handler(req):
        return httpx.Response(200, text="ok")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await g.safe_get_async(c, "https://feed.example/", resolver=res({"feed.example": [PUBLIC]}))

    assert asyncio.run(go()).text == "ok"


def test_gateway_cimd_host_allowlist(monkeypatch):
    from common import agent_gateway as gw
    with pytest.raises(gw.GatewayError):
        gw._fetch_cimd("https://evil.example/c.json")
    with pytest.raises(gw.GatewayError):
        gw._fetch_cimd("http://claude.ai/c.json")       # https only
    called = {}
    monkeypatch.setattr(g, "safe_get", lambda url, **k: called.update(url=url, **k) or httpx.Response(
        200, content=b'{"client_id": "https://claude.ai/c.json"}', request=httpx.Request("GET", url)))
    assert gw._fetch_cimd("https://claude.ai/c.json")["client_id"] == "https://claude.ai/c.json"
    assert called["max_redirects"] == 0


def test_no_redirect_following_fetches_remain():
    root = Path(__file__).resolve().parents[2] / "src"
    for rel in ("poller/skills/osint_monitor.py", "shared/feed_resolve.py"):
        assert "follow_redirects=True" not in (root / rel).read_text(), rel
    runner = (root / "runner/main.py").read_text()
    i = runner.index("async def _fetch_one_rss")
    assert "safe_get_async" in runner[i:i + 2500]
