"""yt-dlp transcript fallback and the transient-vs-terminal error split.

Regression context: an outdated youtube-transcript-api got empty bodies from YouTube
(ParseError "no element found"), and every library error message contains the video's
https:// URL; both used to be classified NOT_AVAILABLE, cached forever, never retried.
"""

import json
import subprocess
from unittest.mock import MagicMock

import pytest

from yanger.core import transcript_fetcher as tf
from yanger.core.transcript_fetcher import (
    TranscriptData,
    TranscriptFetcher,
    _choose_caption_track,
    _parse_json3,
    fetch_via_ytdlp,
)


def _api_fetcher(exc):
    """A fetcher whose transcript API raises `exc`; yt-dlp fallback off."""
    fetcher = TranscriptFetcher()
    api = MagicMock()
    api.list.side_effect = exc
    fetcher._api_instance = api
    fetcher._api_available = True
    fetcher.ytdlp_path = None
    return fetcher


class ParseError(Exception):
    """Stand-in for xml.etree's ParseError (matched by class name)."""


@pytest.mark.parametrize("exc", [
    ParseError("no element found: line 1, column 0"),
    Exception("Could not retrieve a transcript for https://www.youtube.com/watch?v=x: 429"),
])
def test_api_parse_and_url_errors_are_transient_not_not_available(exc):
    result, status = _api_fetcher(exc).fetch_transcript("x")
    assert result is None
    assert status.startswith("ERROR:")
    assert status not in tf.TERMINAL_TRANSCRIPT_STATUSES


def _data(video_id="v"):
    return TranscriptData(video_id=video_id, language="ar", auto_generated=True,
                          segments=[tf.TranscriptSegment(0.0, 1.0, "hi")], fetched_at="t")


@pytest.mark.parametrize("api_status, ytdlp, expected", [
    ("ERROR: boom", (_data(), "SUCCESS"), "SUCCESS"),          # fallback rescues
    ("NOT_AVAILABLE", (_data(), "SUCCESS"), "SUCCESS"),        # API missed a track
    ("ERROR: boom", (None, "NOT_AVAILABLE"), "NOT_AVAILABLE"), # yt-dlp is definite
    ("NOT_AVAILABLE", (None, "ERROR: yt-dlp: x"), "NOT_AVAILABLE"),  # keep API answer
    ("ERROR: boom", (None, "ERROR: yt-dlp: x"), "ERROR: boom"),      # both transient
])
def test_fallback_decision(monkeypatch, api_status, ytdlp, expected):
    fetcher = TranscriptFetcher()
    fetcher.ytdlp_path = "/usr/bin/yt-dlp"
    monkeypatch.setattr(fetcher, "_fetch_via_api", lambda vid: (None, api_status))
    monkeypatch.setattr(tf, "fetch_via_ytdlp", lambda vid, path: ytdlp)

    result, status = fetcher.fetch_transcript("v")

    assert status == expected
    assert (result is not None) == (expected == "SUCCESS")


def test_api_success_never_calls_ytdlp(monkeypatch):
    fetcher = TranscriptFetcher()
    fetcher.ytdlp_path = "/usr/bin/yt-dlp"
    monkeypatch.setattr(fetcher, "_fetch_via_api", lambda vid: (_data(), "SUCCESS"))
    monkeypatch.setattr(tf, "fetch_via_ytdlp", lambda *a: pytest.fail("must not run"))
    assert fetcher.fetch_transcript("v")[1] == "SUCCESS"


AUTO = {"en": ["tr"], "en-orig": ["en"], "es-orig": ["dub"], "fr": ["tr"]}


@pytest.mark.parametrize("info, expected", [
    # manual track in the video's language beats other manual tracks
    ({"language": "pt-BR", "subtitles": {"en": [1], "pt-BR": [2]}}, ("pt-BR", False)),
    # any manual track beats auto-generated
    ({"language": "de", "subtitles": {"en": [1]}, "automatic_captions": AUTO}, ("en", False)),
    # dubbed video: several -orig tracks, the video's language picks the original
    ({"language": "en-US", "automatic_captions": AUTO}, ("en-orig", True)),
    # non-English video: its -orig track, not the English machine translation
    ({"language": "ar", "automatic_captions": {"en": [1], "ar-orig": [2]}}, ("ar-orig", True)),
    # language unknown but exactly one original track: unambiguous
    ({"automatic_captions": {"en": [1], "ja-orig": [2]}}, ("ja-orig", True)),
    # language unknown and several originals: refuse to guess
    ({"automatic_captions": AUTO}, None),
    # live chat is not a caption track
    ({"subtitles": {"live_chat": [1]}}, None),
    ({}, None),
])
def test_choose_caption_track_keeps_original_language(info, expected):
    track = _choose_caption_track(info)
    assert (track[:2] if track else None) == expected


def test_parse_json3_drops_empty_events_and_converts_ms():
    body = json.dumps({"events": [
        {"tStartMs": 0, "dDurationMs": 1500, "segs": [{"utf8": "hello "}, {"utf8": "world"}]},
        {"tStartMs": 1500, "dDurationMs": 10, "aAppend": 1, "segs": [{"utf8": "\n"}]},
        {"tStartMs": 2000},  # window/style event, no text
    ]}).encode()
    segments = _parse_json3(body)
    assert [(s.start, s.duration, s.text) for s in segments] == [(0.0, 1.5, "hello world")]


def _fake_ytdlp(monkeypatch, *, returncode=0, stdout="", stderr="", body=b""):
    def run(cmd, **_kw):
        assert cmd[1] == "-J"
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return body

    monkeypatch.setattr(tf.subprocess, "run", run)
    monkeypatch.setattr(tf.urllib.request, "urlopen", lambda url, timeout: Resp())


def test_fetch_via_ytdlp_success_in_original_language(monkeypatch):
    info = {"language": "ar", "automatic_captions": {
        "en": [{"ext": "json3", "url": "https://x/en"}],
        "ar-orig": [{"ext": "vtt", "url": "v"}, {"ext": "json3", "url": "https://x/ar"}]}}
    body = json.dumps({"events": [{"tStartMs": 0, "dDurationMs": 900,
                                   "segs": [{"utf8": "مرحبا"}]}]}).encode()
    _fake_ytdlp(monkeypatch, stdout=json.dumps(info), body=body)

    data, status = fetch_via_ytdlp("vid", "/usr/bin/yt-dlp")

    assert status == "SUCCESS"
    assert data.language == "ar" and data.auto_generated is True
    assert data.segments[0].text == "مرحبا"


@pytest.mark.parametrize("stderr, expected", [
    ("ERROR: [youtube] vid: Private video. Sign in if you've been granted access", "NOT_AVAILABLE"),
    ("ERROR: [youtube] vid: Video unavailable", "NOT_AVAILABLE"),
    ("ERROR: [youtube] vid: Sign in to confirm you're not a bot", "ERROR: yt-dlp: ERROR: [youtube] vid: Sign in to confirm you're not a bot"),
    ("", "ERROR: yt-dlp: exit code 1"),
])
def test_fetch_via_ytdlp_failure_classification(monkeypatch, stderr, expected):
    _fake_ytdlp(monkeypatch, returncode=1, stderr=stderr)
    assert fetch_via_ytdlp("vid", "/usr/bin/yt-dlp") == (None, expected)


def test_fetch_via_ytdlp_no_captions_is_not_available(monkeypatch):
    _fake_ytdlp(monkeypatch, stdout=json.dumps({"language": "en", "subtitles": {}}))
    assert fetch_via_ytdlp("vid", "/usr/bin/yt-dlp") == (None, "NOT_AVAILABLE")


def test_fetch_via_ytdlp_empty_caption_body_is_transient(monkeypatch):
    info = {"language": "en", "automatic_captions": {"en-orig": [{"ext": "json3", "url": "u"}]}}
    _fake_ytdlp(monkeypatch, stdout=json.dumps(info), body=b"")
    data, status = fetch_via_ytdlp("vid", "/usr/bin/yt-dlp")
    assert data is None and status.startswith("ERROR:")
