"""yn / yp: copy video titles or links to the system clipboard (core/system_clipboard.py).

No test touches the real clipboard: the clipboard command is faked at subprocess.run.
"""
import subprocess

import pytest

import yanger.core.system_clipboard as sc
from yanger.app import YouTubeRangerApp
from yanger.models import Playlist, Video


class _FakeRun:
    """Stands in for subprocess.run; records what each clipboard command was given."""

    def __init__(self, returncode=0, stderr=""):
        self.calls, self.returncode, self.stderr = [], returncode, stderr

    def __call__(self, cmd, input, **kw):
        self.calls.append((cmd, input))
        return subprocess.CompletedProcess(cmd, self.returncode, "", self.stderr)


@pytest.fixture
def fake_run(monkeypatch):
    run = _FakeRun()
    monkeypatch.setattr(sc.subprocess, "run", run)
    return run


def _only(monkeypatch, *names):
    monkeypatch.setattr(sc.shutil, "which", lambda n: f"/bin/{n}" if n in names else None)


# ----- system_clipboard ----------------------------------------------------------------

def test_macos_uses_pbcopy(monkeypatch, fake_run):
    monkeypatch.setattr(sc.sys, "platform", "darwin")
    _only(monkeypatch, "pbcopy", "xclip")
    assert sc.copy_text("hi") == "pbcopy"
    assert fake_run.calls == [(["pbcopy"], "hi")]


def test_linux_takes_the_first_installed_command(monkeypatch, fake_run):
    monkeypatch.setattr(sc.sys, "platform", "linux")
    _only(monkeypatch, "xclip", "xsel")
    assert sc.copy_text("hi") == "xclip"
    assert fake_run.calls == [(["xclip", "-selection", "clipboard"], "hi")]


def test_no_command_is_unavailable_and_a_failing_one_raises(monkeypatch):
    monkeypatch.setattr(sc.sys, "platform", "linux")
    _only(monkeypatch)
    with pytest.raises(sc.ClipboardUnavailable):
        sc.copy_text("hi")
    _only(monkeypatch, "wl-copy")
    monkeypatch.setattr(sc.subprocess, "run", _FakeRun(returncode=1, stderr="no display"))
    with pytest.raises(RuntimeError, match="wl-copy exited 1: no display"):
        sc.copy_text("hi")


# ----- the real app, headless: keys typed into the real video column --------------------

@pytest.fixture
async def app_with_videos(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))

    async def _offline(self):
        self.offline_mode = True
        self.api_client = None

    monkeypatch.setattr(YouTubeRangerApp, "setup_authentication", _offline)
    app = YouTubeRangerApp()
    async with app.run_test() as pilot:
        videos = [Video(id=f"vid{i}", playlist_item_id=f"pi{i}", title=f"Talk [{i}]",
                        channel_title="Chan") for i in range(3)]
        app.current_playlist = Playlist(id="PL1", title="Talks")
        await app.miller_view.set_videos(videos)
        app.miller_view.focused_column = 1
        await pilot.pause()
        yield app, pilot, videos


async def test_yn_copies_the_current_title(app_with_videos, monkeypatch, fake_run):
    app, pilot, _ = app_with_videos
    monkeypatch.setattr(sc.sys, "platform", "darwin")
    _only(monkeypatch, "pbcopy")
    await pilot.press("y", "n")
    await pilot.pause()
    assert fake_run.calls == [(["pbcopy"], "Talk [0]")]
    assert any(n.message == "Copied Talk \\[0] via pbcopy" for n in app._notifications)


async def test_yp_copies_marked_links_one_per_line(app_with_videos, monkeypatch, fake_run):
    app, pilot, videos = app_with_videos
    monkeypatch.setattr(sc.sys, "platform", "darwin")
    _only(monkeypatch, "pbcopy")
    videos[0].is_marked = videos[2].is_marked = True
    await pilot.press("y", "p")
    await pilot.pause()
    assert fake_run.calls == [(["pbcopy"], "https://www.youtube.com/watch?v=vid0\n"
                                          "https://www.youtube.com/watch?v=vid2")]


async def test_without_a_clipboard_command_it_falls_back_to_osc52_and_says_so(
        app_with_videos, monkeypatch):
    app, pilot, _ = app_with_videos
    monkeypatch.setattr(sc.sys, "platform", "linux")
    _only(monkeypatch)
    sent = []
    monkeypatch.setattr(app, "copy_to_clipboard", sent.append)
    await pilot.press("y", "p")
    await pilot.pause()
    assert sent == ["https://www.youtube.com/watch?v=vid0"]
    assert any("OSC 52" in n.message for n in app._notifications)


async def test_yy_still_yanks_into_the_app_clipboard(app_with_videos, fake_run):
    app, pilot, _ = app_with_videos
    await pilot.press("y", "y")
    await pilot.pause()
    assert fake_run.calls == []  # the system clipboard is untouched by yy
    assert [i.video.id for i in app._clipboard.items] == ["vid0"]


# ----- yt: the transcript, from the cache --------------------------------------------------

def _cache_text(app, video_id, text):
    from yanger.core.transcript_fetcher import TranscriptFetcher
    app._cache.cache_transcript(video_id, TranscriptFetcher.compress_transcript(text), "[]",
                                "en", False, "SUCCESS")


async def test_yt_copies_the_cached_transcript_without_fetching(
        app_with_videos, monkeypatch, fake_run):
    app, pilot, videos = app_with_videos
    monkeypatch.setattr(sc.sys, "platform", "darwin")
    _only(monkeypatch, "pbcopy")
    app.current_video = videos[0]
    _cache_text(app, "vid0", "hello there")

    async def _no_fetch(*a, **k):
        raise AssertionError("a cached transcript must not be fetched")
    monkeypatch.setattr(app, "fetch_transcript_for_current_video", _no_fetch)
    await pilot.press("y", "t")
    await pilot.pause()
    assert fake_run.calls == [(["pbcopy"], "hello there")]
    assert any(n.message == "Copied transcript of Talk \\[0] via pbcopy"
               for n in app._notifications)


async def test_yt_fetches_when_nothing_is_cached_and_says_so_when_that_fails(
        app_with_videos, monkeypatch, fake_run):
    app, pilot, videos = app_with_videos
    monkeypatch.setattr(sc.sys, "platform", "darwin")
    _only(monkeypatch, "pbcopy")
    app.current_video = videos[1]
    fetched = []

    async def _fetch_ok(*a, **k):
        fetched.append(app.current_video.id)
        _cache_text(app, "vid1", "fetched text")
    monkeypatch.setattr(app, "fetch_transcript_for_current_video", _fetch_ok)
    await pilot.press("y", "t")
    await pilot.pause()
    assert fetched == ["vid1"]
    assert fake_run.calls == [(["pbcopy"], "fetched text")]

    app.current_video = videos[2]

    async def _fetch_blocked(*a, **k):
        pass  # the real method notifies why (blocked, not available) and caches nothing
    monkeypatch.setattr(app, "fetch_transcript_for_current_video", _fetch_blocked)
    await pilot.press("y", "t")
    await pilot.pause()
    assert len(fake_run.calls) == 1  # nothing more was copied
    assert any(n.message == "No transcript copied" for n in app._notifications)


async def test_yt_on_marked_copies_the_cached_ones_and_counts_the_rest(
        app_with_videos, monkeypatch, fake_run):
    app, pilot, videos = app_with_videos
    monkeypatch.setattr(sc.sys, "platform", "darwin")
    _only(monkeypatch, "pbcopy")
    for v in videos:
        v.is_marked = True
    _cache_text(app, "vid0", "zero")
    _cache_text(app, "vid2", "two")

    async def _no_fetch(*a, **k):
        raise AssertionError("marked videos are copied from the cache only")
    monkeypatch.setattr(app, "fetch_transcript_for_current_video", _no_fetch)
    await pilot.press("y", "t")
    await pilot.pause()
    assert fake_run.calls == [(["pbcopy"],
                               "# Talk [0]\nhttps://www.youtube.com/watch?v=vid0\n\nzero\n\n"
                               "# Talk [2]\nhttps://www.youtube.com/watch?v=vid2\n\ntwo")]
    assert any("2 transcripts (1 marked had none cached; g t fetches them)" in n.message
               for n in app._notifications)
