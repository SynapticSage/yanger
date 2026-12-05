"""MCP tools on imported (virtual) playlists, against a REAL SQLite cache.

Regressions: list_playlists showed the bare id, which other tools routed to the
YouTube API; list_videos / batch_fetch_transcripts passed the displayed
"virtual_<id>" to the cache and silently got an empty playlist; and
batch_fetch_transcripts applied `limit` before skipping cached videos, so a daily
"fetch 15" re-checked the same first 15 forever. The mock-cache tests could not
see any of this (a MagicMock ignores the ids it is given).
"""

from unittest.mock import MagicMock

import pytest

from yanger.cache import PersistentCache
from yanger.core.transcript_fetcher import TranscriptData, TranscriptSegment
from yanger.mcp_server import YangerMCPServer

IDS = [f"vid{i:08d}" for i in range(6)]  # playlist order = newest watched first


@pytest.fixture
def server(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path)
    cache.import_virtual_playlist("History (Imported)",
                                  [{"video_id": v, "title": v} for v in IDS])
    srv = YangerMCPServer()
    srv.cache = cache
    srv.api_client = MagicMock()
    srv.api_client.get_playlists.return_value = []  # the account's real playlists
    # A virtual id routed to YouTube as if it were a real playlist would land here.
    srv.api_client.get_playlist_items.side_effect = AssertionError("virtual id sent to the API")
    srv._authenticated = True
    fetcher = MagicMock()
    fetcher.fetch_transcript.side_effect = lambda vid: (TranscriptData(
        video_id=vid, language="en", auto_generated=True,
        segments=[TranscriptSegment(0.0, 1.0, f"text of {vid}")], fetched_at="t"), "SUCCESS")
    srv.transcript_fetcher = fetcher
    return srv


async def _history_id(server):
    listed = await server._list_playlists({"include_virtual": True})
    [hist] = [p for p in listed["playlists"] if p["title"] == "History (Imported)"]
    return hist["id"]


@pytest.mark.asyncio
async def test_virtual_ids_round_trip_through_every_tool(server):
    pid = await _history_id(server)
    assert pid.startswith("virtual_")

    got = await server._get_playlist({"playlist_id": pid})
    assert got["id"] == pid and got["video_count"] == len(IDS)

    listed = await server._list_videos({"playlist_id": pid, "limit": 2, "offset": 1})
    assert [v["video_id"] for v in listed["videos"]] == IDS[1:3]
    assert listed["total"] == len(IDS)
    assert all(v["transcript_status"] is None for v in listed["videos"])


@pytest.mark.asyncio
async def test_batch_limit_counts_only_new_fetches_so_daily_runs_advance(server):
    pid = await _history_id(server)

    day1 = await server._batch_fetch_transcripts({"playlist_id": pid, "limit": 2})
    day2 = await server._batch_fetch_transcripts({"playlist_id": pid, "limit": 2})

    assert [f["video_id"] for f in day1["fetched"]] == IDS[0:2]
    assert [f["video_id"] for f in day2["fetched"]] == IDS[2:4]  # advanced, newest first
    assert day2["skipped_count"] == 2
    assert day2["remaining_count"] == 2 and day2["total_videos"] == len(IDS)

    listed = await server._list_videos({"playlist_id": pid})
    assert [v["transcript_status"] for v in listed["videos"]] == ["SUCCESS"] * 4 + [None] * 2


@pytest.mark.asyncio
async def test_transient_failure_counts_toward_limit_and_stays_remaining(server):
    pid = await _history_id(server)
    # A transient ERROR (an IP_BLOCKED stops the batch at once: tests/test_fetch_pacing.py).
    server.transcript_fetcher.fetch_transcript.side_effect = lambda vid: (None, "ERROR: x")

    result = await server._batch_fetch_transcripts({"playlist_id": pid, "limit": 3})

    assert result["failed_count"] == 3  # bounded: failures can't burn the whole list
    assert result["remaining_count"] == len(IDS)  # nothing cached, all retried later


def test_cache_get_virtual_videos_accepts_displayed_id(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path)
    raw = cache.import_virtual_playlist("P", [{"video_id": "abcdefghijk"}])
    assert cache.get_virtual_videos(f"virtual_{raw}") == cache.get_virtual_videos(raw)
    assert len(cache.get_virtual_videos(raw)) == 1


def test_get_transcript_statuses_reports_only_fetched(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path)
    cache.cache_transcript("a", None, None, None, False, "NOT_AVAILABLE")
    ids = ["a"] + [f"x{i}" for i in range(1200)]  # crosses the 500-id chunking
    assert cache.get_transcript_statuses(ids) == {"a": "NOT_AVAILABLE"}
