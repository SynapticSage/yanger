"""Roadmap 4.7: batch_fetch_transcripts' priority-aware backfill queue (order_by / filter /
pin_channel), against a REAL SQLite cache with synthetic rows and a fake fetcher (no network).

Without the new arguments the tool keeps playlist order and never reads the queue views.
"""

import sqlite3
from unittest.mock import MagicMock

import pytest

from yanger import table_views
from yanger.cache import PersistentCache
from yanger.core.transcript_fetcher import TranscriptData, TranscriptSegment
from yanger.mcp_server import YangerMCPServer, parse_iso8601_duration


def vid(name: str) -> str:
    """An 11-character synthetic video id."""
    return name.ljust(11, "_")[:11]


def watch(name, when, channel=None, channel_id=None, title=None):
    return {"video_id": vid(name), "watched_at": f"{when}T12:00:00+00:00", "title": title,
            "channel_title": channel, "channel_id": channel_id, "is_ad": False}


def make_server(tmp_path, videos, watches=(), durations=None):
    """videos: (name, title, channel) in playlist order; durations: name -> ISO 8601."""
    cache = PersistentCache(cache_dir=tmp_path)
    cache.import_virtual_playlist("History (Imported)", [
        {"video_id": vid(n), "title": t, "channel": c} for n, t, c in videos])
    if watches:
        cache.add_watch_events(list(watches))
    for n, t, c in videos:
        if durations and n in durations:
            # title and channel_title too: the UPDATE blanks whatever it is not given.
            cache.update_virtual_video_metadata(
                vid(n), {"title": t, "channel_title": c, "duration": durations[n]})
    srv = YangerMCPServer()
    srv.cache = cache
    srv.api_client = MagicMock()
    srv.api_client.get_playlist_items.side_effect = AssertionError("virtual id sent to the API")
    srv._authenticated = True
    fetcher = MagicMock()
    fetcher.fetch_transcript.side_effect = lambda v: (TranscriptData(
        video_id=v, language="en", auto_generated=True,
        segments=[TranscriptSegment(0.0, 1.0, f"text of {v}")], fetched_at="t"), "SUCCESS")
    srv.transcript_fetcher = fetcher
    [pl] = cache.get_virtual_playlists()
    return srv, f"virtual_{pl['id']}"


async def fetch(srv, pid, **kw):
    return await srv._batch_fetch_transcripts({"playlist_id": pid, "limit": 50, **kw})


def fetched(result):
    return [f["video_id"] for f in result["fetched"]]


def ids(*names):
    return [vid(n) for n in names]


@pytest.mark.asyncio
async def test_default_order_unchanged_and_db_untouched(tmp_path, monkeypatch):
    srv, pid = make_server(tmp_path, [("b", "B", "X"), ("a", "A", "Y"), ("c", "C", "Z")],
                           [watch("c", "2025-06-01", "Z")])

    def boom(*a, **k):
        raise AssertionError("default path must not read the queue views")

    monkeypatch.setattr("yanger.mcp_server.backfill_order", boom)
    res = await fetch(srv, pid)
    assert fetched(res) == ids("b", "a", "c") and "queue" not in res

    # Spelling out the defaults is still the default path.
    srv2, pid2 = make_server(tmp_path / "2", [("b", "B", "X"), ("a", "A", "Y")])
    res2 = await fetch(srv2, pid2, order_by="playlist", filter=[])
    assert fetched(res2) == ids("b", "a") and "queue" not in res2


@pytest.mark.asyncio
async def test_score_orders_by_recency_rewatch_affinity(tmp_path):
    srv, pid = make_server(tmp_path, [
        ("old", "Old", "Rare"), ("mid", "Mid", "Fav"), ("top", "Top", "Fav"),
        ("t1", "T1", None), ("t2", "T2", None)], [
        watch("old", "2025-01-01", "Rare"),
        watch("mid", "2025-03-01", "Fav"),
        watch("top", "2025-05-01", "Fav"), watch("top", "2025-06-01", "Fav"),
    ])
    res = await fetch(srv, pid, order_by="score")
    # top: recent, rewatched, favourite channel; mid: older, same channel; old: oldest, rarer
    # channel; t1/t2 never watched (score 0) keep playlist order.
    assert fetched(res) == ids("top", "mid", "old", "t1", "t2")
    q = res["queue"]
    assert q["order_by"] == "score" and q["warnings"] == []
    assert q["eligible_remaining"] == 0 and "score" in q["detection"]


@pytest.mark.asyncio
async def test_affinity_counts_distinct_videos_not_rewatches(tmp_path):
    # Channel "Loop" has 2 videos, one replayed 4 times (5 watches); "Wide" has 3 videos
    # watched once each. x (Loop) and y (Wide) are watched once, at the same newest time.
    # Distinct videos: y's affinity 1 beats x's log1p(2)/log1p(3), so y first. Summing
    # watch_count would count the replays again (Loop 5 > Wide 3) and put x first.
    # Only x and y are queued; the other videos are watch history (in view_videos) only.
    srv, pid = make_server(tmp_path, [("x", "X", "Loop"), ("y", "Y", "Wide")], [
        *(watch("loop", d, "Loop") for d in ("2025-01-01", "2025-01-02", "2025-01-03",
                                             "2025-01-04")),
        watch("w2", "2025-01-01", "Wide"), watch("w3", "2025-01-01", "Wide"),
        watch("x", "2025-02-01", "Loop"), watch("y", "2025-02-01", "Wide")])
    res = await fetch(srv, pid, order_by="score", limit=2)
    assert fetched(res) == ids("y", "x")


@pytest.mark.asyncio
async def test_recent_orders_newest_watch_first_unwatched_last(tmp_path):
    # Playlist order deliberately differs from watch order.
    srv, pid = make_server(tmp_path, [
        ("a", "A", "C"), ("b", "B", "C"), ("c", "C", "C"), ("d", "D", "C"), ("e", "E", "C")], [
        watch("a", "2025-01-01"), watch("c", "2025-06-01"), watch("d", "2025-03-01")])
    res = await fetch(srv, pid, order_by="recent")
    assert fetched(res) == ids("c", "d", "a", "b", "e")


@pytest.mark.asyncio
async def test_skip_shorts_by_duration_and_tag(tmp_path):
    srv, pid = make_server(tmp_path, [
        ("s1", "Quick one", "C"), ("s2", "Fun #Shorts", "C"), ("long", "Long", "C"),
        ("live", "Live", "C"), ("unk", "Unknown length", "C")],
        durations={"s1": "PT45S", "long": "PT10M", "live": "P0D"})
    res = await fetch(srv, pid, filter=["skip_shorts"])
    assert fetched(res) == ids("long", "live", "unk")
    q = res["queue"]
    assert q["excluded"] == {"shorts": 2, "music": 0}
    assert q["unknown"] == {"duration": 2}
    assert any("yanger fetch-metadata" in w for w in q["warnings"])
    assert "60" in q["detection"]["shorts"]
    assert "2 Shorts" in res["message"]


@pytest.mark.asyncio
async def test_skip_music_by_topic_and_vevo_channel(tmp_path):
    srv, pid = make_server(tmp_path, [
        ("m1", "Song", "Artist - Topic"), ("m2", "Video", "ArtistVEVO"),
        ("n", "Talk", "Normal"), ("x", "No channel", None)])
    res = await fetch(srv, pid, filter=["skip_music"])
    assert fetched(res) == ids("n", "x")
    q = res["queue"]
    assert q["excluded"] == {"shorts": 0, "music": 2}
    assert q["unknown"] == {"channel": 1}
    assert "categoryId" in q["detection"]["music"]


@pytest.mark.asyncio
async def test_pin_channel_goes_first_case_insensitive_and_by_id(tmp_path):
    videos = [("a", "A", "Other"), ("b", "B", "Pinned Chan"), ("c", "C", "pinned chan"),
              ("d", "D", "Other")]
    watches = [watch("b", "2025-01-01", "Pinned Chan", "UCpin")]
    srv, pid = make_server(tmp_path, videos, watches)
    res = await fetch(srv, pid, pin_channel="PINNED CHAN")
    assert fetched(res) == ids("b", "c", "a", "d")
    assert res["queue"]["pinned"] == 2

    srv2, pid2 = make_server(tmp_path / "2", videos, watches)
    res2 = await fetch(srv2, pid2, pin_channel="UCpin")
    assert fetched(res2) == ids("b", "a", "c", "d")


@pytest.mark.asyncio
async def test_pin_channel_no_match_warns(tmp_path):
    srv, pid = make_server(tmp_path, [("a", "A", "X"), ("b", "B", "Y")])
    res = await fetch(srv, pid, pin_channel="Nobody")
    assert fetched(res) == ids("a", "b")
    assert res["queue"]["pinned"] == 0
    assert any("Nobody" in w and "matched no" in w for w in res["queue"]["warnings"])


@pytest.mark.asyncio
async def test_empty_watch_events_score_falls_back_visibly(tmp_path):
    srv, pid = make_server(tmp_path, [("b", "B", "X"), ("a", "A", "X"), ("c", "C", "Y")])
    res = await fetch(srv, pid, order_by="score")
    assert fetched(res) == ids("b", "a", "c")
    warnings = res["queue"]["warnings"]
    assert any(table_views.WATCH_EVENTS_EMPTY in w and "playlist order" in w for w in warnings)


@pytest.mark.asyncio
async def test_excluded_videos_never_fetched_and_remaining_count_unchanged(tmp_path):
    srv, pid = make_server(tmp_path, [
        ("short", "S", "C"), ("song", "Song", "Band - Topic"), ("keep", "K", "C")],
        durations={"short": "PT30S"})
    res = await fetch(srv, pid, filter=["skip_shorts", "skip_music"])
    called = [c.args[0] for c in srv.transcript_fetcher.fetch_transcript.call_args_list]
    assert called == ids("keep")
    # remaining_count / total_videos still mean the whole playlist, as run.sh counts it.
    assert res["remaining_count"] == 2 and res["total_videos"] == 3
    assert res["queue"]["eligible_remaining"] == 0
    assert res["queue"]["excluded"] == {"shorts": 1, "music": 1}

    # A second call: excluded videos still counted, still not fetched.
    res2 = await fetch(srv, pid, filter=["skip_shorts", "skip_music"])
    assert res2["fetched_count"] == 0 and res2["queue"]["excluded"] == {"shorts": 1, "music": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"order_by": "random"}, {"order_by": 3}, {"filter": ["skip_cats"]},
    {"filter": "skip_shorts"}, {"pin_channel": ""}, {"pin_channel": "  "},
    {"pin_channel": 5}])
async def test_bad_args_return_bad_query(tmp_path, bad):
    srv, pid = make_server(tmp_path, [("a", "A", "X")])
    res = await fetch(srv, pid, **bad)
    assert res["error"] == "bad_query"
    srv.transcript_fetcher.fetch_transcript.assert_not_called()


@pytest.mark.asyncio
async def test_queue_read_error_is_named_not_a_silent_fallback(tmp_path, monkeypatch):
    srv, pid = make_server(tmp_path, [("a", "A", "X")])

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("yanger.mcp_server.backfill_order", locked)
    res = await fetch(srv, pid, order_by="score")
    assert res["error"] == "queue_unavailable" and "database is locked" in res["message"]
    srv.transcript_fetcher.fetch_transcript.assert_not_called()


@pytest.mark.asyncio
async def test_real_playlist_videos_outside_views_use_playlist_metadata(tmp_path):
    """A never-watched video in a real playlist is not in view_videos; its own playlist
    item still supplies the channel, so the music filter is not blind to it."""
    from yanger.models import Video
    srv, _ = make_server(tmp_path, [("w", "Watched", "C")])
    items = [Video(id=vid("song"), playlist_item_id="pi1", title="Song",
                   channel_title="Band - Topic", playlist_id="PLreal"),
             Video(id=vid("talk"), playlist_item_id="pi2", title="Talk",
                   channel_title="Unknown", playlist_id="PLreal")]
    srv.api_client.get_playlist_items.side_effect = None
    srv.api_client.get_playlist_items.return_value = items
    srv.cache.get_videos = MagicMock(return_value=None)
    res = await fetch(srv, "PLreal", filter=["skip_music"])
    assert fetched(res) == ids("talk")
    q = res["queue"]
    assert q["excluded"]["music"] == 1
    assert q["unknown"] == {"channel": 1}  # 'Unknown' is the playlist cache's placeholder
    assert any("not in watch history" in w for w in q["warnings"])


def test_parse_iso8601_duration():
    assert parse_iso8601_duration("PT1H2M3S") == 3723
    assert parse_iso8601_duration("P1DT1S") == 86401
    assert parse_iso8601_duration("PT45S") == 45
    for none in ("P0D", "PT0S", "", "P", "PT", "garbage", "PT1.5S", None):
        assert parse_iso8601_duration(none) is None
