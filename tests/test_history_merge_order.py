"""Roadmap 4.11: History is newest-first after a merge re-import.

"History (Imported)" is the virtual playlist built from a Google Takeout export: one
row per video, carrying its latest watch in virtual_videos.added_at. A merge re-import
used to append new rows at MAX(position)+1, so the newest watches sat at the end.
A merge with newest_first=True now re-sequences position by added_at, newest first.
Other playlists (Watch Later, named playlists) keep their Takeout CSV order, the
person's own order.

All data is invented.
"""

import json
import zipfile

from click.testing import CliRunner

from yanger.cache import PersistentCache
from yanger.cli import cli

HISTORY = "History (Imported)"
WATCH_LATER = "Watch Later (Imported)"
YT = "Takeout/YouTube and YouTube Music"
A, B, C, D, N = ("vidA0000011", "vidB0000022", "vidC0000033", "vidD0000044",
                 "vidN0000055")


def _v(video_id, added_at=None):
    return {"video_id": video_id, "title": "", "channel": "", "added_at": added_at}


def _order(cache, name):
    pid = cache.get_virtual_playlist_by_name(name)["id"]
    videos = cache.get_virtual_videos(pid)
    return [v["video_id"] for v in videos], [v["position"] for v in videos]


def _positions(cache, name):
    pid = cache.get_virtual_playlist_by_name(name)["id"]
    with cache._connect() as conn:
        return dict(conn.execute(
            "SELECT video_id, position FROM virtual_videos WHERE playlist_id = ?",
            (pid,)))


def test_merge_puts_new_watches_first(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)
    cache.import_virtual_playlist(HISTORY, [_v(B, "2025-02-01T00:00:00+00:00"),
                                            _v(A, "2025-01-01T00:00:00+00:00")])

    cache.update_or_create_virtual_playlist(
        HISTORY, [_v(N, "2025-04-01T00:00:00+00:00"),
                  _v(A, "2025-03-01T00:00:00+00:00"),
                  _v(B, "2025-02-01T00:00:00+00:00")],
        merge=True, newest_first=True)

    # N is new; A was rewatched, so its added_at moved past B's.
    assert _order(cache, HISTORY) == ([N, A, B], [0, 1, 2])


def test_rows_without_added_at_go_last_in_prior_order(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)
    # Legacy id-only rows (D, C) and two rows sharing one added_at (A before B).
    cache.import_virtual_playlist(HISTORY, [_v(D), _v(A, "2025-01-01T00:00:00+00:00"),
                                            _v(C), _v(B, "2025-01-01T00:00:00+00:00")])

    cache.update_or_create_virtual_playlist(
        HISTORY, [_v(N, "2025-04-01T00:00:00+00:00")], merge=True, newest_first=True)

    assert _order(cache, HISTORY) == ([N, A, B, D, C], [0, 1, 2, 3, 4])


def test_merge_without_newest_first_keeps_append_order(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)
    cache.import_virtual_playlist(WATCH_LATER, [_v(A, "2025-01-01T00:00:00+00:00"),
                                                _v(B, "2025-02-01T00:00:00+00:00")])

    cache.update_or_create_virtual_playlist(
        WATCH_LATER, [_v(N, "2025-04-01T00:00:00+00:00"),
                      _v(A, "2025-03-01T00:00:00+00:00")],
        merge=True)

    assert _order(cache, WATCH_LATER) == ([A, B, N], [0, 1, 2])


def test_append_after_single_row_does_not_reuse_position_0(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)
    cache.import_virtual_playlist(WATCH_LATER, [_v(A)])

    cache.update_or_create_virtual_playlist(WATCH_LATER, [_v(N)], merge=True)

    assert _positions(cache, WATCH_LATER) == {A: 0, N: 1}


# ----- end to end through `yanger takeout` ---------------------------------------

def _zip(path, files):
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return path


def _watch(video_id, time):
    return {"title": f"Watched Video {video_id}",
            "titleUrl": f"https://www.youtube.com/watch?v={video_id}", "time": time}


def _watch_later_csv(rows):
    lines = ["Video ID,Playlist Video Creation Timestamp"]
    lines += [f"{vid},{ts}" for vid, ts in rows]
    return "\n".join(lines) + "\n"


def test_cli_merge_reimport_orders_history_newest_first(monkeypatch, tmp_path):
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("YANGER_CACHE_DIR", str(cache_dir))
    # Watch Later's CSV order disagrees with its timestamps, so a re-sort would show.
    wl_old = [(B, "2025-01-01T00:00:00+00:00"), (A, "2025-02-01T00:00:00+00:00")]
    older = _zip(tmp_path / "older.zip", {
        f"{YT}/history/watch-history.json": json.dumps([
            _watch(B, "2025-02-01T00:00:00Z"), _watch(A, "2025-01-01T00:00:00Z")]),
        f"{YT}/playlists/Watch later-videos.csv": _watch_later_csv(wl_old),
    })
    newer = _zip(tmp_path / "newer.zip", {
        f"{YT}/history/watch-history.json": json.dumps([
            _watch(N, "2025-04-01T00:00:00Z"), _watch(A, "2025-03-01T00:00:00Z"),
            _watch(B, "2025-02-01T00:00:00Z"), _watch(A, "2025-01-01T00:00:00Z")]),
        f"{YT}/playlists/Watch later-videos.csv": _watch_later_csv(
            wl_old + [(C, "2024-06-01T00:00:00+00:00")]),
    })

    first = CliRunner().invoke(cli, ["takeout", str(older)])
    assert first.exit_code == 0, first.output
    second = CliRunner().invoke(cli, ["takeout", str(newer)])  # merge is the default
    assert second.exit_code == 0, second.output

    cache = PersistentCache(cache_dir=cache_dir, auto_cleanup=False)
    pid = cache.get_virtual_playlist_by_name(HISTORY)["id"]
    history = cache.get_virtual_videos(pid)
    assert [v["video_id"] for v in history] == [N, A, B]
    added = [v["added_at"] for v in history]
    assert added == sorted(added, reverse=True)
    # Watch Later keeps its CSV order; the new video is appended, not sorted by date.
    assert _order(cache, WATCH_LATER) == ([B, A, C], [0, 1, 2])
