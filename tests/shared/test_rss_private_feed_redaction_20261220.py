"""2026-12-20: a private podcast feed URL carries the subscriber's key; no log line or vault note may hold it.

Before this change, four RSS log lines (feed added, two fetch failures in the runner, one in second-brain-rss) and the
redirect lines printed the full feed URL, and exception text (which also carries the URL) went to the log. These tests
hold the masking. All URLs here are synthetic."""
from pathlib import Path

from shared.rss_catalog import is_private_feed, redact_feed_url

ROOT = Path(__file__).resolve().parents[2]
PRIVATE = "https://feeds.example.invalid/feed/podcast/1/private/fixture-private-key.rss"


def test_the_private_path_key_is_masked():
    out = redact_feed_url(PRIVATE)
    assert "fixture-private-key" not in out
    assert out == "https://feeds.example.invalid/feed/podcast/1/private/<private-key>"
    assert is_private_feed(PRIVATE)


def test_secret_query_values_are_masked_and_others_kept():
    out = redact_feed_url("https://feeds.example.invalid/rss?token=fixture-token&format=audio")
    assert "fixture-token" not in out and "format=audio" in out
    assert is_private_feed("https://feeds.example.invalid/rss?key=fixture-token")


def test_a_public_feed_is_unchanged():
    url = "https://feeds.example.invalid/feed/"
    assert redact_feed_url(url) == url and not is_private_feed(url)
    # 2026-12-26: a harmless query that is only encoded another way is not a key
    assert not is_private_feed("https://feeds.example.invalid/rss?fields=title,link;x")
    assert is_private_feed("https://[broken")


def test_every_rss_log_line_and_the_vault_text_use_the_mask():
    runner = (ROOT / "src/runner/main.py").read_text()
    rss = (ROOT / "src/poller/skills/second_brain_rss.py").read_text()
    for line in ('log.warning("rss: %s returned %d", redact_feed_url(feed["url"])',
                 'log.warning("rss: fetch %s failed: %s", redact_feed_url(feed["url"]), type(e).__name__)',
                 'log.warning("rss/custom: fetch %s failed: %s", redact_feed_url(url), type(e).__name__)',
                 'name, redact_feed_url(url), category, scope'):
        assert line in runner
    assert "redact_feed_url(url), redact_feed_url(result.get(\"resolved\")" in runner
    assert 'redact_feed_url(url), type(e).__name__)' in rss                    # fetch failure, no exception text
    assert 'link = redact_feed_url(it["link"])' in rss and "\\n\\n{link}\"" in rss   # vault note text (_file_item)
    assert "redact_feed_url(current), resp.status_code" in rss                 # redirects
