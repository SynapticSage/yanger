"""Metadata fetches stop asking for videos YouTube no longer returns.

On 2026-12-13 opening History in the TUI looped: each auto-fetch round asked for the first
20 untitled videos, all deleted or private, got 0 back, reloaded the playlist, and the
reload started the next round ("Auto-fetched metadata for 0 videos", over and over).
A temp cache per test (conftest); the YouTube API is a fake.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

from yanger.app import YouTubeRangerApp
from yanger.cache import PersistentCache
from yanger.models import Playlist


def history_cache():
    cache = PersistentCache(auto_cleanup=False)
    pid = cache.import_virtual_playlist("History (Imported)", [
        {"video_id": "goneAAAAAAA"},                      # deleted: never returned
        {"video_id": "goneBBBBBBB", "title": "Takeout title"},   # private, titled by Takeout
        {"video_id": "liveCCCCCCC"},
    ])
    return cache, pid.removeprefix("virtual_")


def test_marked_videos_are_not_selected_again_title_kept():
    cache, pid = history_cache()
    assert set(cache.get_virtual_videos_without_metadata(pid)) == {
        "goneAAAAAAA", "goneBBBBBBB", "liveCCCCCCC"}

    assert cache.mark_category_unavailable(["goneAAAAAAA", "goneBBBBBBB"]) == 2

    assert cache.get_virtual_videos_without_metadata(pid) == ["liveCCCCCCC"]
    titles = {v["video_id"]: v["title"] for v in cache.get_virtual_videos(pid)}
    assert titles["goneBBBBBBB"] == "Takeout title"
    assert cache.mark_category_unavailable(["goneAAAAAAA"]) == 0     # already recorded


def fake_app(cache, returned):
    """Just what the virtual branch of load_playlist_videos and the batch read."""
    app = SimpleNamespace(
        _cache=cache, current_playlist=None, current_videos=[], unfiltered_videos=[],
        miller_view=None, status_bar=None, notify=MagicMock(), scheduled=[],
        settings=SimpleNamespace(cache=SimpleNamespace(auto_fetch_metadata=True,
                                                       auto_fetch_batch_size=20)),
        api_client=SimpleNamespace(get_videos_by_ids=lambda ids: [
            {"video_id": v, "title": f"T {v}", "channel_title": "C"}
            for v in ids if v in returned]),
    )
    app._auto_fetch_metadata_batch = object()     # only handed to call_later
    app.call_later = lambda _fn, *args: app.scheduled.append(args)
    app._mark_not_returned = lambda asked, answered: YouTubeRangerApp._mark_not_returned(
        app, asked, answered)

    async def load(playlist, force_refresh=False, auto_fetch=True):
        await YouTubeRangerApp.load_playlist_videos(app, playlist, force_refresh, auto_fetch)
    app.load_playlist_videos = load
    return app


async def test_open_fetches_one_batch_and_never_repeats_dead_videos():
    cache, pid = history_cache()
    app = fake_app(cache, returned={"liveCCCCCCC"})
    playlist = Playlist(id=f"virtual_{pid}", title="History (Imported)", is_virtual=True)

    await YouTubeRangerApp.load_playlist_videos(app, playlist)        # open History
    [(batch, _)] = app.scheduled
    assert set(batch) == {"goneAAAAAAA", "goneBBBBBBB", "liveCCCCCCC"}

    await YouTubeRangerApp._auto_fetch_metadata_batch(app, batch, pid)
    assert len(app.scheduled) == 1             # the reload did not start a second round
    app.notify.assert_called_with("Auto-fetched metadata for 1 videos; 2 no longer on "
                                  "YouTube", severity="success", timeout=2)

    await YouTubeRangerApp.load_playlist_videos(app, playlist)        # open it again
    assert len(app.scheduled) == 1             # nothing left to ask: no round, no loop
    assert cache.get_virtual_videos_without_metadata(pid) == []


async def test_without_api_nothing_is_promised():
    cache, pid = history_cache()
    app = fake_app(cache, returned=set())
    app.api_client = None
    await YouTubeRangerApp.load_playlist_videos(
        app, Playlist(id=f"virtual_{pid}", title="History (Imported)", is_virtual=True))
    assert app.scheduled == []
    assert not any("Auto-fetching" in str(c) for c in app.notify.call_args_list)
