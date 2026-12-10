"""Roadmap 4.9: corpus-level MCP tools (corpus_stats, get_transcript_segment,
list_watch_events, get_video). They read the 4.2 table views and the transcript tables from
the local cache only: no auth, no network, every list capped and flagged when cut.
"""

import json
import sqlite3
from collections import Counter

import pytest

pytest.importorskip("mcp")

from yanger import table_views as tv
from yanger.cache import PersistentCache
from yanger.mcp_server import YangerMCPServer
from yanger.models import Video

IDS = [f"corpusvid{i:02d}" for i in range(5)]   # 11 characters: valid video ids
OUTSIDE = "outsidevid1"                         # a transcript, but in no playlist / watch
PLAYLIST_ONLY = "playlistonl"                   # only in the playlist cache (videos table)
SEGMENTS = [{"start": s, "duration": 2.0, "text": f"seg{s}"} for s in (0, 2, 4)]


def _watch(video_id, watched_at, channel, channel_id, is_ad=False):
    return {"video_id": video_id, "watched_at": watched_at, "title": f"T {video_id}",
            "channel_title": channel, "channel_id": channel_id, "is_ad": is_ad}


def _server(cache, monkeypatch):
    server = YangerMCPServer()
    server.cache = cache

    def no_auth():
        raise AssertionError("corpus tools must not authenticate")

    monkeypatch.setattr(server, "_ensure_auth", no_auth)
    return server


@pytest.fixture
def cache(tmp_path):
    c = PersistentCache(cache_dir=tmp_path / "cache", auto_cleanup=False)
    c.import_virtual_playlist("History (Imported)", [
        {"video_id": v, "title": f"Title {v}", "channel": "ChanA"} for v in IDS[:3]])
    c.import_virtual_playlist("Watch Later (Imported)", [
        {"video_id": v, "title": f"Title {v}", "channel": "ChanB"} for v in IDS[3:]])
    c.add_watch_events([
        _watch(IDS[0], "2025-01-01T00:00:00+00:00", "ChanA", "UCa"),
        _watch(IDS[0], "2025-02-01T00:00:00+00:00", "ChanA", "UCa"),
        _watch(IDS[1], "2025-03-01T00:00:00+00:00", "ChanB", "UCb"),
        _watch("adadadadad0", "2025-04-01T00:00:00+00:00", "AdCo", "UCad", is_ad=True),
    ])
    c.cache_transcript(IDS[0], None, json.dumps({"segments": SEGMENTS}), "en", True, "SUCCESS")
    c.cache_transcript(IDS[1], None, None, None, False, "NOT_AVAILABLE")
    c.cache_transcript(IDS[2], None, None, None, False, "ERROR")   # legacy transient row
    return c


@pytest.fixture
def server(cache, monkeypatch):
    return _server(cache, monkeypatch)


@pytest.fixture
def empty_server(tmp_path, monkeypatch):
    return _server(PersistentCache(cache_dir=tmp_path / "empty", auto_cleanup=False),
                   monkeypatch)


TOOLS = ("corpus_stats", "get_transcript_segment", "list_watch_events", "get_video")


async def test_tools_listed(server):
    import mcp.types as t
    handler = server.server.request_handlers[t.ListToolsRequest]
    tools = (await handler(t.ListToolsRequest(method="tools/list"))).root.tools
    names = {x.name for x in tools}
    assert set(TOOLS) <= names
    get_video = next(x for x in tools if x.name == "get_video")
    assert "4.6" in get_video.description   # analyses are announced, not invented


# ----- corpus_stats ---------------------------------------------------------------------

async def test_corpus_stats_counts_match_views(server, cache):
    res = await server._handle_tool("corpus_stats", {})
    rows = tv.query_table(cache.db_path, "videos", columns=["transcript_status"]).rows
    assert res["by_transcript_status"] == dict(Counter(r[0] for r in rows))
    assert res["by_transcript_status"] == {
        "SUCCESS": 1, "NOT_AVAILABLE": 1, "ERROR": 1, "NOT_FETCHED": 2}
    assert res["videos_total"] == 5 == len(rows)
    assert res["coverage"] == {"success": 1, "final": 2, "success_pct": 20.0}
    assert res["watch_events"] == {
        "watches": 3, "ad_impressions": 1, "first": "2025-01-01T00:00:00+00:00",
        "last": "2025-03-01T00:00:00+00:00", "channels_watched": 2}
    assert res["warnings"] == []


async def test_corpus_stats_agrees_with_query_table_tool(server):
    stats = await server._handle_tool("corpus_stats", {})
    table = await server._handle_tool("query_table", {"table": "videos",
                                                      "columns": ["transcript_status"]})
    assert stats["by_transcript_status"] == dict(
        Counter(r["transcript_status"] for r in table["rows"]))


async def test_queue_depth_corpus_and_history(server, cache):
    res = await server._handle_tool("corpus_stats", {})
    # corpus: the legacy ERROR row and the two NOT_FETCHED Watch Later videos.
    # history: scripts/daily-transcripts/run.sh's count (History only, no final status).
    assert res["queue_depth"] == {"corpus": 3, "history": 1}
    with sqlite3.connect(cache.db_path) as conn:   # the daily job's exact SQL
        run_sh = conn.execute("""SELECT count(*) FROM virtual_videos v
            JOIN virtual_playlists p ON p.id = v.playlist_id
            LEFT JOIN video_transcripts t ON t.video_id = v.video_id
                 AND t.fetch_status IN ('SUCCESS','NOT_AVAILABLE')
            WHERE p.title = 'History (Imported)' AND t.video_id IS NULL""").fetchone()[0]
    assert res["queue_depth"]["history"] == run_sh
    assert any("run.sh" in n for n in res["notes"])


async def test_failures_by_kind_and_index_state(server, cache):
    cache.cache_transcript(OUTSIDE, None, "{not json", "en", False, "SUCCESS")
    res = await server._handle_tool("corpus_stats", {})
    assert res["failures_by_kind"] == {"NOT_AVAILABLE": 1, "ERROR": 1}
    assert res["transcripts_outside_corpus"] == 1
    # Nothing indexed yet: both SUCCESS transcripts are pending, none has an error yet.
    assert res["index"] == {"errors": {}, "pending": 2}

    cache.search_transcript_segments("seg0")   # the first search indexes what is pending
    res = await server._handle_tool("corpus_stats", {})
    assert res["index"] == {"errors": {"bad_json": 1}, "pending": 0}
    assert any("transient" in n.lower() and "legacy" in n for n in res["notes"])


async def test_legacy_error_messages_share_one_kind(server, cache):
    # Before transient failures stopped being cached, each row stored 'ERROR: <message>';
    # one kind per message would make the status dicts grow with the corpus.
    cache.cache_transcript(IDS[3], None, None, None, False,
                           f"ERROR: Could not retrieve https://youtu.be/{IDS[3]}")
    cache.cache_transcript(IDS[4], None, None, None, False, "ERROR: timed out")
    res = await server._handle_tool("corpus_stats", {})
    assert res["failures_by_kind"] == {"NOT_AVAILABLE": 1, "ERROR": 3}
    assert res["by_transcript_status"] == {"SUCCESS": 1, "NOT_AVAILABLE": 1, "ERROR": 3}
    assert res["queue_depth"]["corpus"] == 3
    assert any("ERROR: <message>" in n for n in res["notes"])


def test_corpus_reads_share_one_snapshot(cache):
    # corpus_stats and get_video run several SELECTs; a write between them (the daily
    # transcript job) must not make one response disagree with itself.
    from contextlib import closing
    from yanger.mcp_server import _corpus_connect
    with closing(_corpus_connect(cache.db_path)) as conn:
        before = conn.execute("SELECT COUNT(*) FROM video_transcripts").fetchone()[0]
        cache.cache_transcript(OUTSIDE, None, None, None, False, "NOT_AVAILABLE")
        after = conn.execute("SELECT COUNT(*) FROM video_transcripts").fetchone()[0]
    assert after == before
    with closing(_corpus_connect(cache.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM video_transcripts").fetchone()[0] == before + 1


async def test_corpus_stats_empty_cache_is_visible(empty_server):
    res = await empty_server._handle_tool("corpus_stats", {})
    assert res["videos_total"] == 0 and res["by_transcript_status"] == {}
    assert res["coverage"] == {"success": 0, "final": 0, "success_pct": None}
    assert res["queue_depth"] == {"corpus": 0, "history": 0}
    assert res["watch_events"]["watches"] == 0
    assert res["warnings"] == [tv.WATCH_EVENTS_EMPTY]
    assert any("transient" in n.lower() for n in res["notes"])


# ----- get_transcript_segment -------------------------------------------------------------

async def _segment(server, **args):
    return await server._handle_tool("get_transcript_segment", {"video_id": IDS[0], **args})


async def test_segment_overlap_boundaries(server):
    res = await _segment(server, start=2, end=4)
    assert [s["start"] for s in res["segments"]] == [2]
    res = await _segment(server, start=1, end=3)
    assert [s["start"] for s in res["segments"]] == [0, 2]
    assert res["segments"][0] == {"start": 0, "duration": 2.0, "text": "seg0"}
    assert res["count"] == 2 and res["truncated"] is False and res["truncated_reason"] is None
    assert res["url"] == f"https://youtu.be/{IDS[0]}?t=0"
    assert res["transcript_end"] == 6.0
    assert "text" not in res   # the capped text is sent once, in the segments
    assert server.transcript_fetcher is None   # cache only: no fetcher was built


async def test_segment_without_duration_matches_its_start(server, cache):
    cache.cache_transcript(IDS[0], None, json.dumps(
        {"segments": [{"start": 5, "text": "a"}, {"start": 7, "text": "b"}]}),
        "en", True, "SUCCESS")
    res = await _segment(server, start=5, end=7)
    assert [s["text"] for s in res["segments"]] == ["a"]


async def test_segment_errors(server, cache):
    res = await server._handle_tool("get_transcript_segment",
                                    {"video_id": IDS[3], "start": 0, "end": 5})
    assert res["error"] == "not_cached" and "get_transcript" in res["message"]
    res = await server._handle_tool("get_transcript_segment",
                                    {"video_id": IDS[1], "start": 0, "end": 5})
    assert res["error"] == "not_available"
    res = await server._handle_tool("get_transcript_segment",
                                    {"video_id": IDS[2], "start": 0, "end": 5})
    assert res["error"] == "fetch_failed" and res["status"] == "ERROR"
    cache.cache_transcript(OUTSIDE, None, '{"segments": [{"text": "no start"}]}',
                           "en", False, "SUCCESS")
    res = await server._handle_tool("get_transcript_segment",
                                    {"video_id": OUTSIDE, "start": 0, "end": 5})
    assert res["error"] == "bad_json"
    assert server.transcript_fetcher is None


@pytest.mark.parametrize("args", [
    {"start": 4, "end": 4}, {"start": 5, "end": 1}, {"start": -1, "end": 3},
    {"start": True, "end": 3}, {"start": 0, "end": float("inf")}, {"start": "0", "end": 3},
    {"start": 0, "end": 3, "video_id": "bad id"}, {"start": 0, "end": 3, "max_segments": 0},
    {"end": 3}, {"start": 0}, {"start": 10**400, "end": 3}, {"start": 0, "end": -10**400},
])
async def test_segment_bad_args(server, args):
    res = await server._handle_tool("get_transcript_segment", {"video_id": IDS[0], **args})
    assert res["error"] == "bad_query"


@pytest.mark.parametrize("tool,args", [
    ("get_transcript_segment", {"start": 0, "end": 3}), ("get_video", {})])
async def test_missing_video_id_is_bad_query(server, tool, args):
    res = await server._handle_tool(tool, args)
    assert res["error"] == "bad_query" and "video_id" in res["message"]


async def test_segment_empty_transcript_says_no_segments(server, cache):
    cache.cache_transcript(OUTSIDE, None, '{"segments": []}', "en", False, "SUCCESS")
    res = await server._handle_tool("get_transcript_segment",
                                    {"video_id": OUTSIDE, "start": 0, "end": 5})
    assert res["error"] == "no_segments" and res["video_id"] == OUTSIDE


async def test_segment_limit_and_response_caps(server, monkeypatch):
    res = await _segment(server, start=0, end=6, max_segments=1)
    assert res["count"] == 1 and res["matched"] == 3
    assert res["truncated"] is True and res["truncated_reason"] == "limit"

    monkeypatch.setattr("yanger.mcp_server.SEGMENT_MAX", 2)
    res = await _segment(server, start=0, end=6, max_segments=50)
    assert res["count"] == 2 and res["max_segments_clamped"] is True

    monkeypatch.setattr("yanger.mcp_server.CORPUS_MAX_RESPONSE_CHARS", 120)
    res = await _segment(server, start=0, end=6)
    assert 1 <= res["count"] < 3
    assert res["truncated"] is True and res["truncated_reason"] == "response_chars"


# ----- list_watch_events ----------------------------------------------------------------------

async def _watches(server, **args):
    return await server._handle_tool("list_watch_events", args)


async def test_watch_events_newest_first_without_ads(server):
    res = await _watches(server)
    assert [(r["video_id"], r["watched_at"]) for r in res["rows"]] == [
        (IDS[1], "2025-03-01T00:00:00+00:00"), (IDS[0], "2025-02-01T00:00:00+00:00"),
        (IDS[0], "2025-01-01T00:00:00+00:00")]
    assert set(res["rows"][0]) == {"watched_at", "video_id", "title", "channel",
                                   "channel_id", "url", "transcript_status"}
    assert res["rows"][0]["transcript_status"] == "NOT_AVAILABLE"
    assert res["count"] == 3 and res["truncated"] is False and res["warnings"] == []


@pytest.mark.parametrize("since, expected", [
    ("2025-02-01", 2),
    ("2025-02-01T05:00:00+05:00", 2),   # = 2025-02-01T00:00:00 UTC, inclusive
    ("2025-02-01T00:00:01Z", 1),        # 'Z' works on Python 3.10 too
    ("2025-02-01T00:00:00", 2),         # naive is read as UTC
])
async def test_watch_events_since(server, since, expected):
    res = await _watches(server, since=since)
    assert res["count"] == expected
    assert res["since"].endswith("+00:00")


async def test_watch_events_since_normalised(server):
    res = await _watches(server, since="2025-02-01T05:00:00+05:00")
    assert res["since"] == "2025-02-01T00:00:00+00:00"


@pytest.mark.parametrize("since", ["yesterday", "0d", "30x", "30 days", 5, ""])
async def test_watch_events_bad_since(server, since):
    res = await _watches(server, since=since)
    assert res["error"] == "bad_query"


async def test_watch_events_relative_since(server):
    """Roadmap 4.16: a relative span counts back from now (UTC); the echo is absolute."""
    from datetime import datetime, timezone
    res = await _watches(server, since="100y")
    assert res["count"] == 3
    assert res["since"].endswith("+00:00")
    assert res["since"][:4] == str(datetime.now(timezone.utc).year - 100)
    res = await _watches(server, since="1d")   # the fixture watches are from 2025
    assert res["count"] == 0 and "error" not in res


async def test_watch_events_channel_filter(server):
    res = await _watches(server, channel="chana")
    assert [r["video_id"] for r in res["rows"]] == [IDS[0], IDS[0]]
    res = await _watches(server, channel="UCb")
    assert [r["video_id"] for r in res["rows"]] == [IDS[1]]
    res = await _watches(server, channel="Chan")   # no substring match
    assert res["count"] == 0


async def test_watch_events_limit_clamp_and_budget(server, monkeypatch):
    res = await _watches(server, limit=1)
    assert res["count"] == 1 and res["truncated"] is True and res["truncated_reason"] == "limit"
    res = await _watches(server, limit=True)
    assert res["error"] == "bad_query"

    monkeypatch.setattr("yanger.mcp_server.CORPUS_MAX_ROWS", 2)
    res = await _watches(server, limit=10)
    assert res["count"] == 2 and res["limit_clamped"] is True and res["truncated"] is True

    monkeypatch.setattr("yanger.mcp_server.CORPUS_MAX_RESPONSE_CHARS", 300)
    res = await _watches(server)
    assert 1 <= res["count"] < 2 and res["truncated_reason"] == "response_chars"


async def test_watch_events_empty_history_warns(empty_server):
    res = await _watches(empty_server)
    assert res["count"] == 0 and res["watch_event_count"] == 0
    assert res["warnings"] == [tv.WATCH_EVENTS_EMPTY]


# ----- get_video -----------------------------------------------------------------------------

async def test_get_video_metadata_matches_view(server, cache):
    res = await server._handle_tool("get_video", {"video_id": IDS[0]})
    with sqlite3.connect(cache.db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute("SELECT * FROM view_videos WHERE video_id = ?",
                                (IDS[0],)).fetchone())
    del row["transcript"]
    assert res["metadata_source"] == "view_videos"
    assert {k: v for k, v in res["metadata"].items() if k != "description_truncated"} == row
    assert res["transcript"]["status"] == "SUCCESS"
    assert res["transcript"]["segment_count"] == 3
    assert res["transcript"]["duration_s"] == 6.0
    assert res["transcript"]["char_count"] == len("seg0seg2seg4")
    assert res["transcript"]["language"] == "en"
    assert "fetched_at_local" in res["transcript"]
    assert res["watch_count"] == 2
    assert res["watches"] == ["2025-02-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00"]
    assert res["watches_truncated"] is False
    assert "analyses" not in res
    assert res["warnings"] == []


async def test_get_video_caps_watches_and_description(server, cache, monkeypatch):
    monkeypatch.setattr("yanger.mcp_server.GET_VIDEO_MAX_WATCHES", 1)
    monkeypatch.setattr("yanger.mcp_server.QUERY_TABLE_MAX_CELL_CHARS", 3)
    with sqlite3.connect(cache.db_path) as conn:
        conn.execute("UPDATE virtual_videos SET description = 'long text' WHERE video_id = ?",
                     (IDS[0],))
    res = await server._handle_tool("get_video", {"video_id": IDS[0]})
    assert res["watches"] == ["2025-02-01T00:00:00+00:00"] and res["watches_truncated"] is True
    assert res["watch_count"] == 2
    assert res["metadata"]["description"] == "lon"
    assert res["metadata"]["description_truncated"] is True


async def test_get_video_not_cached_transcript(server):
    res = await server._handle_tool("get_video", {"video_id": IDS[3]})
    assert res["transcript"] == {"status": "NOT_FETCHED"}
    assert res["watch_count"] == 0 and res["watches"] == []


async def test_get_video_not_found_and_bad_id(server):
    res = await server._handle_tool("get_video", {"video_id": "unknownvid1"})
    assert res["error"] == "not_found"
    res = await server._handle_tool("get_video", {"video_id": "x; drop"})
    assert res["error"] == "bad_query"


async def test_get_video_transcript_only(server, cache):
    cache.cache_transcript(OUTSIDE, None, json.dumps({"segments": SEGMENTS}), "en", True,
                           "SUCCESS")
    res = await server._handle_tool("get_video", {"video_id": OUTSIDE})
    assert res["metadata"] is None and res["metadata_source"] is None
    assert res["transcript"]["segment_count"] == 3
    assert any("not in watch history or imported playlists" in w for w in res["warnings"])


async def test_get_video_playlist_cache_fallback(server, cache):
    cache.set_videos("PLx", [Video(id=PLAYLIST_ONLY, playlist_item_id="pi1", title="Cached",
                                   channel_title="ChanC", description="d", duration="PT1M")])
    res = await server._handle_tool("get_video", {"video_id": PLAYLIST_ONLY})
    assert res["metadata_source"] == "playlist_cache"
    assert res["metadata"]["title"] == "Cached" and res["metadata"]["channel"] == "ChanC"
    assert res["metadata"]["playlist_id"] == "PLx"
    assert any("playlist cache" in w for w in res["warnings"])


async def test_get_video_empty_history_warns(empty_server):
    empty_server.cache.import_virtual_playlist("History", [{"video_id": IDS[0]}])
    res = await empty_server._handle_tool("get_video", {"video_id": IDS[0]})
    assert res["watches"] == [] and tv.WATCH_EVENTS_EMPTY in res["warnings"]
