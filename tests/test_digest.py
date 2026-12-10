"""Roadmap 4.3 `yanger digest` and 4.16 relative `since` (table_views.parse_since).

Synthetic cache (no network, YANGER_CACHE_DIR in tmp_path); NOW = 2026-03-31T12:00:00Z, so
the default 30d window starts 2026-03-01T12:00:00+00:00:
  vidaaaaaaa1  ChanA, PT10M, watched twice in the window (a rewatch), SUCCESS transcript
  vidbbbbbbb2  ChanA, PT30M, watched once in the window, NOT_AVAILABLE
  vidccccccc3  ChanB, no duration, watched once in the window, no transcript row
  vidddddddd4  ChanC, P0D (a live stream: unknown duration), watched once in the window
  videeeeeee5  ChanB, PT1H, watched only before the window (so ChanB is not new)
  vidfffffff6  ChanD, PT5M, watched once in the window
  vidad000001  an ad impression in the window (left out everywhere)
"""

import json
import re
import sqlite3
from datetime import datetime, timezone

import pytest
from click.testing import CliRunner

from yanger import digest as digest_mod
from yanger import table_views as tv
from yanger.cache import PersistentCache
from yanger.cli import cli

NOW = datetime(2026, 3, 31, 12, 0, 0, tzinfo=timezone.utc)
SINCE_30D = "2026-03-01T12:00:00+00:00"
HOSTILE_TITLE = "a|b [bold]x[/bold]\nnext"


def _event(video_id, watched_at, title, channel, is_ad=False):
    return {"video_id": video_id, "watched_at": watched_at, "title": title,
            "channel_title": channel, "channel_id": None, "is_ad": is_ad}


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    d = tmp_path / "cache"
    monkeypatch.setenv("YANGER_CACHE_DIR", str(d))
    return d


def _video(vid, title, channel, duration):
    return vid, {"video_id": vid, "title": title, "channel": channel}, duration


VIDEOS = [
    _video("vidaaaaaaa1", "Alpha talk", "ChanA", "PT10M"),
    _video("vidbbbbbbb2", "Beta", "ChanA", "PT30M"),
    _video("vidccccccc3", "Gamma", "ChanB", ""),
    _video("vidddddddd4", "Live", "ChanC", "P0D"),
    _video("videeeeeee5", "Old", "ChanB", "PT1H"),
    _video("vidfffffff6", "New chan video", "ChanD", "PT5M"),
]


@pytest.fixture
def cache(cache_dir):
    c = PersistentCache(cache_dir=cache_dir, auto_cleanup=False)
    c.import_virtual_playlist("History", [v[1] for v in VIDEOS])
    for vid, row, duration in VIDEOS:
        c.update_virtual_video_metadata(vid, {"title": row["title"],
                                              "channel_title": row["channel"],
                                              "duration": duration})
    c.add_watch_events([
        _event("vidaaaaaaa1", "2026-03-10T08:00:00+00:00", "Alpha talk", "ChanA"),
        _event("vidaaaaaaa1", "2026-03-20T08:00:00+00:00", "Alpha talk", "ChanA"),
        _event("vidbbbbbbb2", "2026-03-15T08:00:00+00:00", "Beta", "ChanA"),
        _event("vidccccccc3", "2026-03-25T08:00:00+00:00", "Gamma", "ChanB"),
        _event("vidddddddd4", "2026-03-26T08:00:00+00:00", "Live", "ChanC"),
        _event("videeeeeee5", "2026-01-05T08:00:00+00:00", "Old", "ChanB"),
        _event("vidfffffff6", "2026-03-31T08:00:00+00:00", "New chan video", "ChanD"),
        _event("vidad000001", "2026-03-12T08:00:00+00:00", "An ad", "AdCo", is_ad=True),
    ])
    c.cache_transcript("vidaaaaaaa1", None, json.dumps({"segments": [
        {"start": 0.0, "text": "hi"}]}), "en", True, "SUCCESS")
    c.cache_transcript("vidbbbbbbb2", None, None, None, False, "NOT_AVAILABLE")
    return c


def _collect(cache, top=10, since=SINCE_30D, now=NOW):
    return digest_mod.collect_digest(cache.db_path, since, top, now)


# ----- 1-3: parse_since ---------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("30d", "2026-03-01T12:00:00+00:00"),
    ("2w", "2026-03-17T12:00:00+00:00"),
    ("1m", "2026-02-28T12:00:00+00:00"),    # Mar 31 - 1 month clamps to Feb 28
    ("1y", "2025-03-31T12:00:00+00:00"),
    ("6M", "2025-09-30T12:00:00+00:00"),    # case-insensitive; Sep has 30 days
    (" 3 d ", "2026-03-28T12:00:00+00:00"),
])
def test_parse_since_relative(value, expected):
    assert tv.parse_since(value, now=NOW) == expected


def test_parse_since_leap_year_clamp():
    leap_now = datetime(2024, 3, 31, 0, 0, 0, tzinfo=timezone.utc)
    assert tv.parse_since("1m", now=leap_now) == "2024-02-29T00:00:00+00:00"
    assert tv.parse_since("13m", now=leap_now) == "2023-02-28T00:00:00+00:00"


def test_parse_since_default_now_is_utc_now():
    before = datetime.now(timezone.utc).replace(microsecond=0)
    got = datetime.fromisoformat(tv.parse_since("1d"))
    after = datetime.now(timezone.utc)
    assert before.timestamp() - 86400 <= got.timestamp() <= after.timestamp() - 86400


@pytest.mark.parametrize("value, expected", [
    ("2025-02-01", "2025-02-01T00:00:00+00:00"),
    ("2025-02-01T05:00:00+05:00", "2025-02-01T00:00:00+00:00"),
    ("2025-02-01T00:00:01Z", "2025-02-01T00:00:01+00:00"),
    ("2025-02-01T00:00:00", "2025-02-01T00:00:00+00:00"),
])
def test_parse_since_iso_passthrough(value, expected):
    assert tv.parse_since(value, now=NOW) == expected


@pytest.mark.parametrize("value", ["0d", "30x", "30 days", "", "  ", 5, None, "yesterday",
                                   "999999y", "99999999999d",
                                   pytest.param("9" * 5000 + "d", id="5000-digit-N"),
                                   "0001-01-01T00:00:00+01:00", "9999-12-31T23:00:00-05:00"])
def test_parse_since_rejects(value):
    with pytest.raises(tv.TableQueryError) as e:
        tv.parse_since(value, now=NOW)
    assert "relative span N d|w|m|y (30d, 2w, 6m, 1y)" in str(e.value)


def test_one_parser():
    """The MCP tool delegates to table_views.parse_since; no second relative-span parser."""
    import inspect
    from yanger import mcp_server
    src = inspect.getsource(mcp_server.normalise_since)
    assert "table_views.parse_since" in src and "fromisoformat" not in src


# ----- 4-8: collect / render ----------------------------------------------------------

def test_counts_window_ads_rewatch_and_durations(cache):
    d = _collect(cache)
    assert d["watches"] == 6                 # ad and the January watch left out
    assert d["videos"] == 5                  # the rewatch counts once
    assert d["channels"] == 4
    assert d["seconds"] == (10 + 10 + 30 + 5) * 60
    assert d["unknown_duration"] == 2        # no duration, and P0D
    assert d["watch_event_count"] == 7       # all non-ad history
    md = digest_mod.render_markdown(d)
    assert "| Watches | 6 |" in md
    assert "| Videos | 5 |" in md
    assert "| Estimated hours | 0.9 |" in md
    assert ("2 of 6 watches have no known duration and are not counted; run "
            "`yanger fetch-metadata` to fill durations") in md


def test_top_channels_order_and_cut(cache):
    d = _collect(cache, top=2)
    assert [(c["channel"], c["watches"], c["videos"], c["seconds"])
            for c in d["top_channels"]] == [("ChanA", 3, 2, 3000), ("ChanD", 1, 1, 300)]
    assert d["top_channels_total"] == 4
    md = digest_mod.render_markdown(d)
    assert "Showing 2 of 4 channels." in md
    full = _collect(cache)
    assert [c["channel"] for c in full["top_channels"]] == ["ChanA", "ChanD", "ChanB", "ChanC"]


def test_most_watched_videos(cache):
    d = _collect(cache)
    assert [(v["video_id"], v["watches"]) for v in d["rewatched"]] == [("vidaaaaaaa1", 2)]
    md = digest_mod.render_markdown(d)
    assert "[Alpha talk](https://www.youtube.com/watch?v=vidaaaaaaa1)" in md


def test_new_channels_exclude_earlier_first_watch(cache):
    d = _collect(cache)
    assert [c["channel"] for c in d["new_channels"]] == ["ChanD", "ChanC", "ChanA"]
    assert d["new_channels_total"] == 3
    cut = _collect(cache, top=1)
    assert [c["channel"] for c in cut["new_channels"]] == ["ChanD"]
    assert "Showing 1 of 3 new channels." in digest_mod.render_markdown(cut)


def test_new_channels_use_the_per_watch_channel_like_top_channels(cache):
    """One video watched under two channel names (a rename): both sections group the same way."""
    cache.add_watch_events([
        _event("vidggggggg7", "2026-03-05T08:00:00+00:00", "Renamed", "OldName"),
        _event("vidggggggg7", "2026-03-06T08:00:00+00:00", "Renamed", "NewName"),
    ])
    d = _collect(cache)
    top = {c["channel"]: c["watches"] for c in d["top_channels"]}
    new = {c["channel"]: c["watch_count"] for c in d["new_channels"]}
    assert new["OldName"] == top["OldName"] == 1
    assert new["NewName"] == top["NewName"] == 1
    assert set(new) <= set(top)
    assert "grouped by the channel name recorded on each watch" in (
        digest_mod.render_markdown(d))


def test_stale_warning_says_one_day(cache):
    later = datetime(2026, 4, 1, 20, 0, 0, tzinfo=timezone.utc)   # 1 day 12 h after newest
    d = _collect(cache, now=later)
    assert any("1 day before" in w for w in d["warnings"]), d["warnings"]


def test_transcript_coverage_per_distinct_video(cache):
    d = _collect(cache)
    assert d["transcripts"] == {"SUCCESS": 1, "NOT_AVAILABLE": 1, "NOT_FETCHED": 3}
    md = digest_mod.render_markdown(d)
    assert "1 of 5 videos have a transcript." in md


def test_states_the_4_6_gap(cache):
    md = digest_mod.render_markdown(_collect(cache))
    assert "## Not in this digest yet" in md
    assert "Topic clusters, notable claims and questions to revisit" in md
    assert "roadmap 4.6" in md


def test_header_and_window(cache):
    md = digest_mod.render_markdown(_collect(cache))
    assert md.startswith("# YouTube digest: 2026-03-01 to 2026-03-31\n")
    assert SINCE_30D in md and "2026-03-31T12:00:00+00:00" in md


# ----- 9: hostile titles -------------------------------------------------------------

def _cells(line):
    return re.split(r"(?<!\\)\|", line)


def test_hostile_title_escaped(cache, cache_dir):
    cache.add_watch_events([
        _event("vidhostile1", "2026-03-29T08:00:00+00:00", HOSTILE_TITLE, "Ch|an"),
        _event("vidhostile1", "2026-03-30T08:00:00+00:00", HOSTILE_TITLE, "Ch|an"),
    ])
    md = digest_mod.render_markdown(_collect(cache))
    escaped = r"a\|b \[bold\]x\[/bold\] next"
    assert escaped in md
    row = next(line for line in md.splitlines() if escaped in line)
    header = next(line for line in md.splitlines() if line.startswith("| Video |"))
    assert len(_cells(row)) == len(_cells(header))
    chan_row = next(line for line in md.splitlines() if line.startswith(r"| Ch\|an |"))
    chan_header = next(line for line in md.splitlines() if line.startswith("| Channel | Watches"))
    assert len(_cells(chan_row)) == len(_cells(chan_header))

    result = CliRunner().invoke(cli, ["digest", "--since", "2026-03-01"])
    assert result.exit_code == 0, result.output
    assert escaped in result.stdout          # printed as written, not consumed as markup


def test_md_escape_and_unknowns():
    assert digest_mod._md("a\r\nb_*`<>\\") == r"a b\_\*\`\<\>\\"
    d = {"since": SINCE_30D, "now": "2026-03-31T12:00:00+00:00", "watch_event_count": 1,
         "newest_watch": "2026-03-31T00:00:00+00:00", "watches": 1, "videos": 1,
         "channels": 1, "seconds": 0, "unknown_duration": 1,
         "top_channels": [{"channel": None, "watches": 1, "videos": 1, "seconds": 0}],
         "top_channels_total": 1,
         "rewatched": [{"video_id": "vid0000000x", "title": None, "watches": 2}],
         "rewatched_total": 1, "new_channels": [], "new_channels_total": 0,
         "transcripts": {"NOT_FETCHED": 1}, "warnings": []}
    md = digest_mod.render_markdown(d)
    assert "(unknown channel)" in md
    assert "[vid0000000x](https://www.youtube.com/watch?v=vid0000000x)" in md


# ----- 10: empty and stale history -------------------------------------------------------

def test_empty_watch_events(cache_dir):
    PersistentCache(cache_dir=cache_dir, auto_cleanup=False)
    result = CliRunner().invoke(cli, ["digest"])
    assert result.exit_code == 0, result.output
    assert tv.WATCH_EVENTS_EMPTY in result.stdout
    assert tv.WATCH_EVENTS_EMPTY in result.stderr


def test_history_but_no_watch_in_window(cache):
    d = _collect(cache, since="2026-03-31T10:00:00+00:00")
    assert d["watches"] == 0
    md = digest_mod.render_markdown(d)
    assert ("No watches in this window; the newest watch in the cache is "
            "2026-03-31T08:00:00+00:00") in md


def test_stale_history_warns_even_with_watches(cache):
    later = datetime(2026, 4, 20, 12, 0, 0, tzinfo=timezone.utc)
    d = _collect(cache, since=tv.parse_since("30d", now=later), now=later)
    assert d["watches"] > 0
    assert any("2026-03-31T08:00:00+00:00" in w and "20 days" in w and "yanger takeout" in w
               for w in d["warnings"])
    assert d["warnings"][0] in digest_mod.render_markdown(d)
    fresh = _collect(cache)
    assert fresh["warnings"] == []
    assert "History in the cache runs to 2026-03-31T08:00:00+00:00" in (
        digest_mod.render_markdown(fresh))


# ----- 11: CLI ------------------------------------------------------------------------

def test_cli_writes_file(cache, tmp_path, monkeypatch):
    monkeypatch.setattr(digest_mod, "_utc_now", lambda: NOW)
    out = tmp_path / "out.md"
    result = CliRunner().invoke(cli, ["digest", "--since", "30d", "-o", str(out)])
    assert result.exit_code == 0, result.output
    text = out.read_text(encoding="utf-8")
    assert text.startswith("# YouTube digest: 2026-03-01 to 2026-03-31")
    assert f"Wrote digest (6 watches in the window) to {out}" in result.stderr
    assert result.stdout == ""


def test_cli_stdout_default(cache, monkeypatch):
    monkeypatch.setattr(digest_mod, "_utc_now", lambda: NOW)
    result = CliRunner().invoke(cli, ["digest", "-n", "1"])
    assert result.exit_code == 0, result.output
    assert "Showing 1 of 4 channels." in result.stdout


def test_cli_bad_since(cache):
    result = CliRunner().invoke(cli, ["digest", "--since", "3x"])
    assert result.exit_code == 2
    assert "relative span N d|w|m|y" in result.stderr


@pytest.mark.parametrize("since", [pytest.param("9" * 5000 + "d", id="5000-digit-N"),
                                   "0001-01-01T00:00:00+01:00"])
def test_cli_since_out_of_range_is_usage_error(cache, since):
    result = CliRunner().invoke(cli, ["digest", "--since", since])
    assert result.exit_code == 2, result.output
    assert "relative span N d|w|m|y" in result.stderr


def test_cli_bad_top(cache):
    result = CliRunner().invoke(cli, ["digest", "--top", "0"])
    assert result.exit_code == 2


def test_cli_unwritable_output(cache, tmp_path):
    out = tmp_path / "missing-dir" / "out.md"
    result = CliRunner().invoke(cli, ["digest", "-o", str(out)])
    assert result.exit_code == 1
    assert "cannot write" in result.stderr


def test_cli_sqlite_error(cache, monkeypatch):
    def locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(digest_mod, "collect_digest", locked)
    result = CliRunner().invoke(cli, ["digest"])
    assert result.exit_code == 1
    assert "cache query failed: database is locked" in result.stderr
