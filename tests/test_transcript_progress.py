"""g t on marked videos: a paced background fetch with a progress line, stopped at the first
IP block or by Esc. The real app runs headless; the fetcher is faked (no network), and the
gaps are recorded by conftest's `paused` fixture instead of slept."""
import asyncio

import pytest

from yanger.app import YouTubeRangerApp
from yanger.core.transcript_fetcher import TranscriptData, TranscriptSegment
from yanger.models import Playlist, Video


class _Fetcher:
    """Stands in for TranscriptFetcher: answers by video id, records what was asked."""

    def __init__(self, statuses=None):
        self.statuses, self.asked, self.last_attempts = statuses or {}, [], []

    def fetch_transcript(self, video_id):
        self.asked.append(video_id)
        status = self.statuses.get(video_id, "SUCCESS")
        self.last_attempts = [("api", status), ("yt-dlp", "ERROR: caption download failed: "
                                                          "HTTP Error 429")]
        if status != "SUCCESS":
            return None, status
        return TranscriptData(video_id=video_id, language="en", auto_generated=True,
                              segments=[TranscriptSegment(0.0, 1.0, "hi")], fetched_at="t"), status


@pytest.fixture
async def app_with_marks(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))  # the cache lands in tmp, never the real one

    async def _offline(self):
        self.offline_mode = True
        self.api_client = None

    monkeypatch.setattr(YouTubeRangerApp, "setup_authentication", _offline)
    app = YouTubeRangerApp()
    async with app.run_test() as pilot:
        videos = [Video(id=f"vid{i}", playlist_item_id=f"pi{i}", title=f"Talk {i}",
                        channel_title="Chan") for i in range(4)]
        app.current_playlist = Playlist(id="PL1", title="Talks")
        await app.miller_view.set_videos(videos)
        app.miller_view.focused_column = 1
        progress = []
        real = app.status_bar.update_status
        monkeypatch.setattr(app.status_bar, "update_status",
                            lambda s, q="": (progress.append(s), real(s, q)))
        await pilot.pause()
        yield app, pilot, videos, progress


async def _run(app, pilot, fetcher, monkeypatch):
    monkeypatch.setattr(app, "_new_transcript_fetcher", lambda: fetcher)
    await pilot.press("g", "t")
    await app.workers.wait_for_complete()
    await pilot.pause()


async def test_marked_videos_are_fetched_paced_with_a_progress_line(
        app_with_marks, monkeypatch, paused):
    app, pilot, videos, progress = app_with_marks
    for v in videos[:3]:
        v.is_marked = True
    monkeypatch.setattr("yanger.app.random.uniform", lambda lo, hi: 2.5)
    fetcher = _Fetcher()

    await _run(app, pilot, fetcher, monkeypatch)

    assert fetcher.asked == ["vid0", "vid1", "vid2"]
    assert paused == [1.0, 1.0, 0.5] * 2              # two 2.5 s gaps, counted down per second
    assert any("1/3" in p and "next in 3 s" in p for p in progress)
    assert all("paced 8–40 s apart to avoid an IP block · Esc stops" in p
               for p in progress if p.startswith("Transcripts "))
    assert app._cache.get_transcript("vid2")["fetch_status"] == "SUCCESS"
    assert any(n.message == "Transcripts: 3 fetched" for n in app._notifications)


async def test_cached_videos_are_skipped_without_a_gap(app_with_marks, monkeypatch, paused):
    app, pilot, videos, _ = app_with_marks
    videos[0].is_marked = videos[1].is_marked = True
    app._cache.cache_transcript(video_id="vid0", transcript_text=None, transcript_json=None,
                                language=None, auto_generated=False, fetch_status="NOT_AVAILABLE")
    fetcher = _Fetcher()
    await _run(app, pilot, fetcher, monkeypatch)
    assert fetcher.asked == ["vid1"] and paused == []
    assert any(n.message == "Transcripts: 1 fetched, 1 already cached" for n in app._notifications)


async def test_stops_at_the_first_block_and_names_each_path(app_with_marks, monkeypatch):
    app, pilot, videos, _ = app_with_marks
    for v in videos:
        v.is_marked = True
    fetcher = _Fetcher({"vid1": "IP_BLOCKED"})

    await _run(app, pilot, fetcher, monkeypatch)

    assert fetcher.asked == ["vid0", "vid1"]              # vid2 and vid3 never requested
    [note] = [n for n in app._notifications if n.message.startswith("Transcripts:")]
    assert note.severity == "error"
    assert note.message == (
        "Transcripts: 1 fetched, 1 failed. Stopped after 2 of 4: YouTube is refusing caption "
        "requests from this IP (api: IP_BLOCKED; yt-dlp: ERROR: caption download failed: "
        "HTTP Error 429); the rest were not tried")


async def test_escape_stops_a_running_fetch(app_with_marks, monkeypatch):
    app, pilot, videos, _ = app_with_marks
    for v in videos:
        v.is_marked = True
    gate = asyncio.Event()

    async def _never(seconds):           # the first gap never ends unless cancelled
        await gate.wait()

    monkeypatch.setattr("yanger.app._pace_sleep", _never)
    fetcher = _Fetcher()
    monkeypatch.setattr(app, "_new_transcript_fetcher", lambda: fetcher)
    await pilot.press("g", "t")
    await pilot.pause()
    assert app._transcript_worker.is_running

    await pilot.press("escape")
    await app.workers.wait_for_complete()
    await pilot.pause()

    assert fetcher.asked == ["vid0"]
    assert any(n.message == "Stopped the transcript fetch after 1 of 4"
               for n in app._notifications)


async def test_nothing_marked_keeps_the_single_video_fetch(app_with_marks, monkeypatch):
    app, pilot, _, _ = app_with_marks
    single = []

    async def _single(refetch=False):
        single.append(True)

    monkeypatch.setattr(app, "fetch_transcript_for_current_video", _single)
    await pilot.press("g", "t")
    await pilot.pause()
    assert single == [True] and app._transcript_worker is None


def _cache_success(app, vid):
    app._cache.cache_transcript(video_id=vid, transcript_text=None, transcript_json=None,
                                language="en", auto_generated=True, fetch_status="SUCCESS")


async def test_single_fetch_uses_the_cache_unless_refetch(app_with_marks, monkeypatch):
    app, pilot, videos, _ = app_with_marks
    app.current_video = videos[0]
    _cache_success(app, "vid0")
    fetcher = _Fetcher()
    monkeypatch.setattr(app, "_new_transcript_fetcher", lambda: fetcher)

    await app.fetch_transcript_for_current_video()
    assert fetcher.asked == []
    assert any("Transcript already cached (en)" in n.message for n in app._notifications)

    await app.fetch_transcript_for_current_video(refetch=True)
    assert fetcher.asked == ["vid0"]


async def test_transcript_refetch_option_refetches_marked_videos(app_with_marks, monkeypatch):
    app, pilot, videos, _ = app_with_marks
    videos[0].is_marked = videos[1].is_marked = True
    _cache_success(app, "vid0")
    fetcher = _Fetcher()
    monkeypatch.setattr(app, "_new_transcript_fetcher", lambda: fetcher)

    app.execute_command(":transcript --refetch")
    await pilot.pause()
    await app.workers.wait_for_complete()
    assert fetcher.asked == ["vid0", "vid1"]           # the cached vid0 is asked again


async def test_unknown_transcript_option_is_refused(app_with_marks):
    app, pilot, _, _ = app_with_marks
    app.execute_command(":transcript --force")
    await pilot.pause()
    assert any("Unknown :transcript option '--force'" in n.message for n in app._notifications)
