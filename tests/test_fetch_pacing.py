"""batch_fetch_transcripts paces its fetches and stops at the first IP block.

Between two fetches of one call it pauses a random time in
[transcripts.fetch_gap_min_seconds, fetch_gap_max_seconds]; the first fetch does not wait.
When a fetch ends IP_BLOCKED the call stops: every further request would only extend the
block. The pause is recorded, never slept (the `paused` fixture in conftest.py).
"""
import pytest

from yanger.config.settings import Settings
from yanger.core.transcript_fetcher import TranscriptData, TranscriptSegment

from test_backfill_queue import fetch, fetched, ids, make_server


def _with_gaps(srv, lo, hi):
    srv._settings = Settings()
    srv._settings.transcripts.fetch_gap_min_seconds = lo
    srv._settings.transcripts.fetch_gap_max_seconds = hi


def _statuses(srv, by_name):
    """Fetcher returning SUCCESS except for the names given in by_name."""
    def fake(v):
        status = by_name.get(v.rstrip("_"), "SUCCESS")
        if status != "SUCCESS":
            return None, status
        return TranscriptData(video_id=v, language="en", auto_generated=True,
                              segments=[TranscriptSegment(0.0, 1.0, "x")], fetched_at="t"), status
    srv.transcript_fetcher.fetch_transcript.side_effect = fake


@pytest.mark.asyncio
async def test_random_gap_between_fetches_not_before_the_first(tmp_path, paused, monkeypatch):
    srv, pid = make_server(tmp_path, [(n, n.upper(), "C") for n in "abc"])
    _with_gaps(srv, 8, 40)
    draws = iter([11.0, 29.5])
    monkeypatch.setattr("yanger.mcp_server.random.uniform",
                        lambda lo, hi: (lo, hi) == (8, 40) and next(draws))

    res = await fetch(srv, pid)

    assert fetched(res) == ids("a", "b", "c")
    assert paused == [11.0, 29.5]                       # two gaps for three fetches
    assert res["pacing"] == {"gap_seconds": [8, 40], "paused_seconds": 40.5}
    assert "stopped" not in res


@pytest.mark.asyncio
async def test_cached_videos_cost_no_gap(tmp_path, paused):
    srv, pid = make_server(tmp_path, [(n, n.upper(), "C") for n in "ab"])
    _with_gaps(srv, 5, 5)
    await fetch(srv, pid)
    paused.clear()
    res = await fetch(srv, pid)                         # both cached now: no request at all
    assert res["skipped_count"] == 2 and paused == []


@pytest.mark.asyncio
async def test_stops_at_the_first_ip_block(tmp_path, paused):
    srv, pid = make_server(tmp_path, [(n, n.upper(), "C") for n in "abcd"])
    _with_gaps(srv, 0, 0)
    _statuses(srv, {"b": "IP_BLOCKED"})

    res = await fetch(srv, pid)

    asked = [c.args[0] for c in srv.transcript_fetcher.fetch_transcript.call_args_list]
    assert asked == ids("a", "b")                        # c and d were never requested
    assert res["stopped"] == "ip_blocked"
    assert res["failed"] == [{"video_id": ids("b")[0], "reason": "IP_BLOCKED"}]
    assert "stopped at the first IP_BLOCKED" in res["message"]
    assert res["remaining_count"] == 3                   # b, c, d wait for a later run


@pytest.mark.asyncio
async def test_other_failures_do_not_stop_the_batch(tmp_path, paused):
    srv, pid = make_server(tmp_path, [(n, n.upper(), "C") for n in "abc"])
    _with_gaps(srv, 0, 0)
    _statuses(srv, {"a": "NOT_AVAILABLE", "b": "ERROR: boom"})
    res = await fetch(srv, pid)
    assert fetched(res) == ids("c") and "stopped" not in res


@pytest.mark.asyncio
@pytest.mark.parametrize("lo, hi", [(-1, 5), (10, 5)])
async def test_bad_gap_settings_fetch_nothing(tmp_path, paused, lo, hi):
    srv, pid = make_server(tmp_path, [("a", "A", "C")])
    _with_gaps(srv, lo, hi)
    res = await fetch(srv, pid)
    assert res["error"] == "bad_config"
    assert "fetch_gap_min_seconds" in res["message"]
    srv.transcript_fetcher.fetch_transcript.assert_not_called()
