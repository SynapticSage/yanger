"""The playlist column's "(N)" count follows deletes and pastes.

The count is drawn from Playlist.item_count when the column is built. Deleting or pasting
videos changes the playlist, so the label, the in-memory Playlist and the cached row must all
follow, without a refresh from YouTube. The real app runs headless on the in-memory fake API.
"""
import pytest

from yanger.app import YouTubeRangerApp

from fakes import FakeYouTubeAPIClient


@pytest.fixture
async def online_app(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))  # cache/config -> tmp, never the real cache
    fake = FakeYouTubeAPIClient()
    for pid, title, vids in (("PL1", "Talks", ["a", "b", "c"]), ("PL2", "Later", ["d"])):
        fake.seed_playlist(pid, title, vids).item_count = len(vids)

    async def _online(self):
        self.offline_mode = False
        self.api_client = fake

    monkeypatch.setattr(YouTubeRangerApp, "setup_authentication", _online)
    app = YouTubeRangerApp()
    async with app.run_test() as pilot:
        await app.load_playlists()
        await pilot.pause()
        yield app, pilot, fake


def _label(app, playlist_id):
    for item in app.miller_view.playlist_column.query(".playlist-item"):
        if item.playlist.id == playlist_id:
            return str(item.content)
    raise AssertionError(f"no label for {playlist_id}")


def _cached_count(app, playlist_id):
    return {p.id: p.item_count for p in app._cache.get_playlists()}[playlist_id]


async def test_delete_updates_the_count_and_the_cache(online_app):
    app, pilot, fake = online_app
    talks = next(p for p in app.playlists if p.id == "PL1")
    await app.load_playlist_videos(talks)
    assert _label(app, "PL1") == "Talks (3)"

    await app.execute_delete_videos([app.current_videos[0]])
    await pilot.pause()

    assert fake.video_ids_in("PL1") == ["b", "c"]
    assert talks.item_count == 2
    assert _label(app, "PL1") == "Talks (2)"
    assert _cached_count(app, "PL1") == 2
    # Revisiting from the cache, or clearing a filter, must not bring the video back.
    assert [v.id for v in app._cache.get_videos("PL1")] == ["b", "c"]
    assert [v.id for v in app.unfiltered_videos] == ["b", "c"]


@pytest.mark.parametrize("is_cut", [False, True])
async def test_paste_updates_target_and_on_cut_the_source(online_app, is_cut):
    app, pilot, fake = online_app
    talks = next(p for p in app.playlists if p.id == "PL1")
    later = next(p for p in app.playlists if p.id == "PL2")
    await app.load_playlist_videos(talks)
    video = app.current_videos[0]
    (app._clipboard.cut if is_cut else app._clipboard.copy)([video], "PL1")

    await app.load_playlist_videos(later)
    await app.paste_videos()
    await pilot.pause()

    assert fake.video_ids_in("PL2") == ["d", "a"]
    assert (later.item_count, _label(app, "PL2"), _cached_count(app, "PL2")) == (2, "Later (2)", 2)
    want = 2 if is_cut else 3
    assert (talks.item_count, _label(app, "PL1"), _cached_count(app, "PL1")) == (
        want, f"Talks ({want})", want)


async def test_cut_and_paste_within_one_playlist_keeps_its_count(online_app):
    app, pilot, fake = online_app
    talks = next(p for p in app.playlists if p.id == "PL1")
    await app.load_playlist_videos(talks)
    app._clipboard.cut([app.current_videos[0]], "PL1")
    await app.paste_videos()
    await pilot.pause()

    assert sorted(fake.video_ids_in("PL1")) == ["a", "b", "c"]
    assert (talks.item_count, _label(app, "PL1"), _cached_count(app, "PL1")) == (
        3, "Talks (3)", 3)


async def test_playlists_load_at_startup_without_ctrl_r(monkeypatch, tmp_path):
    """cache.load_on_startup defaults to on: the playlists are listed when the app opens."""
    monkeypatch.setenv("HOME", str(tmp_path))
    fake = FakeYouTubeAPIClient()
    fake.seed_playlist("PL1", "Talks", ["a"]).item_count = 1

    async def _online(self):
        self.offline_mode = False
        self.api_client = fake

    monkeypatch.setattr(YouTubeRangerApp, "setup_authentication", _online)
    app = YouTubeRangerApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.playlists_loaded
        assert _label(app, "PL1") == "Talks (1)"
