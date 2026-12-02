"""The TUI's transcript fetch (`g t`, and `:transcript` with no command set):
it uses the configured proxy, and a rate limit gets a message that says so."""
from types import SimpleNamespace

import yanger.core.transcript_fetcher as tf
from yanger.app import YouTubeRangerApp
from yanger.config.settings import ProxySettings as ConfigProxySettings


def test_app_fetcher_carries_the_configured_proxy(monkeypatch):
    for var in ("YANGER_PROXY_URL", "YANGER_PROXY_HTTP", "YANGER_PROXY_HTTPS"):
        monkeypatch.delenv(var, raising=False)
    proxy = ConfigProxySettings(enabled=True, type="generic", https_url="http://p:1")
    app = SimpleNamespace(settings=SimpleNamespace(
        transcripts=SimpleNamespace(languages=["de"], proxy=proxy)))
    fetcher = YouTubeRangerApp._new_transcript_fetcher(app)
    assert fetcher.preferred_languages == ["de"]
    assert fetcher.proxy_settings.enabled and fetcher.proxy_settings.https_url == "http://p:1"


async def test_rate_limit_says_rate_limited(monkeypatch):
    monkeypatch.setattr(tf, "fetch_and_cache_transcript", lambda f, c, v: (None, "IP_BLOCKED"))
    notes = []
    app = SimpleNamespace(
        current_video=SimpleNamespace(id="vid", title="t"),
        notify=lambda msg, **kw: notes.append((msg, kw.get("severity"))),
        _new_transcript_fetcher=lambda: None,
        _cache=None,
    )
    await YouTubeRangerApp.fetch_transcript_for_current_video(app)
    msg, severity = notes[-1]
    assert "rate-limiting" in msg and "proxy" in msg and severity == "error"
