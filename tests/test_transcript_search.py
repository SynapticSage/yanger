"""Full-text transcript search (roadmap 4.4) against a REAL temp SQLite cache.

The search indexes one FTS5 row per caption segment (TranscriptSegment: start, duration,
text), so a hit carries the time it was said and a youtu.be/<id>?t=<s> link. These tests
cover the migration and backfill, the write in fetch_and_cache_transcript, error
counting (no silent drops), ranking, title/channel resolution, scope, the MCP tool and the
TUI :grep. No network: fetchers are fakes.
"""

import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from textual.content import Content

from yanger.app import GREP_VIDEO_LIMIT, YouTubeRangerApp
from yanger.cache import PersistentCache
from yanger.core.transcript_fetcher import (
    TranscriptData, TranscriptFetcher, TranscriptSegment, fetch_and_cache_transcript,
)
from yanger.mcp_server import YangerMCPServer
from yanger.models import Video


def _data(video_id, texts, step=10.0):
    """TranscriptData with one segment per text, `step` seconds apart."""
    return TranscriptData(
        video_id=video_id, language="en", auto_generated=True, fetched_at="t",
        segments=[TranscriptSegment(start=i * step + 0.5, duration=step, text=t)
                  for i, t in enumerate(texts)],
    )


def _fetcher(*datas):
    by_id = {d.video_id: d for d in datas}
    return SimpleNamespace(fetch_transcript=lambda vid: (by_id[vid], "SUCCESS"))


def _store(cache, video_id, texts, step=10.0):
    """Fetch-and-cache a transcript through the real write path."""
    data = _data(video_id, texts, step)
    fetch_and_cache_transcript(_fetcher(data), cache, video_id)
    return data


def _cache_raw(cache, video_id, transcript_json):
    """A SUCCESS row written directly, bypassing the index (legacy / damaged rows)."""
    cache.cache_transcript(video_id=video_id, transcript_text=None,
                           transcript_json=transcript_json, language="en",
                           auto_generated=True, fetch_status="SUCCESS")


def _tables(db_path):
    with sqlite3.connect(db_path) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}


def _user_version(db_path):
    with sqlite3.connect(db_path) as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


@pytest.fixture
def cache(tmp_path):
    return PersistentCache(cache_dir=tmp_path, auto_cleanup=False)


# ----- 1. migration and backfill -----------------------------------------------------

def test_fresh_cache_has_fts_tables_at_latest(tmp_path, cache):
    assert {"transcript_fts", "transcript_fts_state"} <= _tables(cache.db_path)
    assert _user_version(cache.db_path) == PersistentCache.SCHEMA_VERSION
    PersistentCache(cache_dir=tmp_path, auto_cleanup=False)  # re-open is a no-op
    assert _user_version(cache.db_path) == PersistentCache.SCHEMA_VERSION


def test_v3_db_with_cached_transcript_migrates_and_first_search_backfills(tmp_path, cache):
    data = _data("legacyvid01", ["hello world", "the legacy transcript"])
    _cache_raw(cache, "legacyvid01", TranscriptFetcher.format_as_json(data))
    # Roll the db back to v3: no FTS tables, as a db written before this unit.
    with sqlite3.connect(cache.db_path) as conn:
        conn.execute("DROP TABLE transcript_fts")
        conn.execute("DROP TABLE transcript_fts_state")
        conn.execute("PRAGMA user_version = 3")

    reopened = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)
    assert _user_version(reopened.db_path) == PersistentCache.SCHEMA_VERSION

    first = reopened.search_transcript_segments("legacy transcript")
    assert first["indexed_now"] == 1
    assert [h["video_id"] for h in first["hits"]] == ["legacyvid01"]
    assert first["hits"][0]["start"] == data.segments[1].start
    assert reopened.search_transcript_segments("legacy")["indexed_now"] == 0


# ----- 2. rows written in fetch_and_cache_transcript ---------------------------------

def test_fetch_and_cache_indexes_segments_with_timestamp_link(cache):
    data = _store(cache, "abcdefghijk", ["intro to the course",
                                         "gradient descent minimises the loss",
                                         "thanks for watching"], step=61.0)
    result = cache.search_transcript_segments("gradient descent")
    assert result["indexed_now"] == 0  # the fetch already indexed it
    assert result["errors"] == {}
    [hit] = result["hits"]
    seg = data.segments[1]
    assert hit["start"] == seg.start
    assert hit["url"] == f"https://youtu.be/abcdefghijk?t={int(seg.start)}"
    assert hit["snippet"] == "**gradient descent** minimises the loss"
    assert hit["language"] == "en"


# ----- 3. errors are counted, not swallowed ------------------------------------------

def test_unindexable_transcripts_are_counted_on_every_search(cache):
    good = _data("goodvideo01", ["a searchable sentence"])
    _cache_raw(cache, "goodvideo01", TranscriptFetcher.format_as_json(good))
    _cache_raw(cache, "nojsonvid01", None)
    _cache_raw(cache, "badjsonvid1", '{"x": 1}')
    _cache_raw(cache, "notjsonvid1", "not json at all")

    first = cache.search_transcript_segments("searchable")
    assert [h["video_id"] for h in first["hits"]] == ["goodvideo01"]
    assert first["errors"] == {"no_json": 1, "bad_json": 2}
    assert first["indexed_now"] == 1

    again = cache.search_transcript_segments("searchable")
    assert again["indexed_now"] == 0
    assert again["errors"] == {"no_json": 1, "bad_json": 2}


def test_refetch_whose_index_write_failed_is_repaired_by_next_search(cache, monkeypatch):
    _store(cache, "refetchvid1", ["the old words"])
    # Re-fetch: the transcript row is replaced, but the index write fails.
    monkeypatch.setattr(cache, "index_transcript_segments",
                        MagicMock(side_effect=sqlite3.OperationalError("disk I/O error")))
    with pytest.raises(sqlite3.OperationalError):
        _store(cache, "refetchvid1", ["the new words"])
    monkeypatch.undo()

    result = cache.search_transcript_segments("new words")
    assert result["indexed_now"] == 1
    assert [h["video_id"] for h in result["hits"]] == ["refetchvid1"]
    assert cache.search_transcript_segments("old words")["hits"] == []


def test_success_transcript_with_no_segments_is_counted(cache):
    _cache_raw(cache, "textonly001", '{"segments": []}')
    result = cache.search_transcript_segments("anything")
    assert result["errors"] == {"no_segments": 1}
    assert result["indexed_now"] == 0


# ----- 3b. two writers on one cache (two processes, or two MCP calls) ----------------

class _HookedConn:
    """A real connection that runs `hook` once, right after the first execute whose SQL
    contains `marker` (rows already fetched), to interleave another writer there."""

    def __init__(self, conn, marker, hook):
        self._conn, self._marker, self._hook, self._fired = conn, marker, hook, False

    def execute(self, sql, *args):
        cur = self._conn.execute(sql, *args)
        if self._fired or self._marker not in sql:
            return cur
        self._fired = True
        rows = cur.fetchall()
        self._hook()
        return SimpleNamespace(fetchall=lambda: rows,
                               fetchone=lambda: rows[0] if rows else None)

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, *exc):
        return self._conn.__exit__(*exc)


def _hook_connect(monkeypatch, cache, marker, hook):
    real = cache._connect
    hooked = []

    def connect():
        conn = real()
        if hooked:  # only the first connection is hooked
            return conn
        hooked.append(True)
        return _HookedConn(conn, marker, hook)

    monkeypatch.setattr(cache, "_connect", connect)


def _fts_rows(cache, video_id):
    with sqlite3.connect(cache.db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM transcript_fts WHERE video_id = ?",
                            (video_id,)).fetchone()[0]


def test_two_writers_indexing_one_video_leave_no_duplicate_rows(tmp_path, cache, monkeypatch):
    segments = [(0.0, "zebra crossing"), (4.0, "second line")]
    _cache_raw(cache, "racevideo01", '{"segments": []}')
    other = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)
    errors = []

    def other_writer():
        try:
            other.index_transcript_segments("racevideo01", segments)
        except Exception as e:  # surfaced by the assert below
            errors.append(e)

    thread = threading.Thread(target=other_writer)

    def interleave():
        # The other writer runs while this one sits between its "already indexed?" check
        # and its insert. It must wait for this writer's transaction, not slip in.
        thread.start()
        thread.join(timeout=1.0)

    _hook_connect(monkeypatch, cache, "FROM transcript_fts_state WHERE video_id", interleave)
    cache.index_transcript_segments("racevideo01", segments)
    thread.join()

    assert errors == []
    assert _fts_rows(cache, "racevideo01") == len(segments)
    hits = cache.search_transcript_segments("zebra")["hits"]
    assert [(h["video_id"], h["start"]) for h in hits] == [("racevideo01", 0.0)]


def test_backfill_skips_a_video_another_writer_changed_meanwhile(tmp_path, cache, monkeypatch):
    for vid in ("deletedvid1", "indexedvid1", "pendingvid1"):
        _cache_raw(cache, vid, TranscriptFetcher.format_as_json(_data(vid, ["shared words"])))
    other = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)

    def meanwhile():
        # After the pending list is read: one row is cleared, another indexed elsewhere.
        with sqlite3.connect(cache.db_path) as conn:
            conn.execute("DELETE FROM video_transcripts WHERE video_id = 'deletedvid1'")
        other.index_transcript_segments("indexedvid1", [(0.5, "shared words")])

    _hook_connect(monkeypatch, cache, "LEFT JOIN transcript_fts_state", meanwhile)
    counts = cache.index_pending_transcripts()

    assert counts["indexed"] == 1  # pendingvid1 only
    assert _fts_rows(cache, "indexedvid1") == 1
    assert _fts_rows(cache, "deletedvid1") == 0


# ----- 4. ranking, stemming, per-video cap -------------------------------------------

def test_stemming_matches_inflections(cache):
    _store(cache, "stemvideo01", ["we run every morning"])
    assert [h["video_id"] for h in cache.search_transcript_segments("running")["hits"]] \
        == ["stemvideo01"]


def test_denser_match_ranks_first(cache):
    _store(cache, "sparsevid01", ["after a long day of work we finally went out to run"])
    _store(cache, "densevideo1", ["run run run"])
    hits = cache.search_transcript_segments("run")["hits"]
    assert [h["video_id"] for h in hits] == ["densevideo1", "sparsevid01"]


def test_limit_counts_videos_and_hits_per_video_are_capped(cache):
    # One dense video must not crowd out the others (limit used to count videos).
    _store(cache, "densevideo1", ["run run"] * 20)
    _store(cache, "othervideo1", ["we run"])
    result = cache.search_transcript_segments("run", limit=10)
    per_video = {}
    for h in result["hits"]:
        per_video[h["video_id"]] = per_video.get(h["video_id"], 0) + 1
    assert per_video == {"densevideo1": PersistentCache.SEARCH_HITS_PER_VIDEO,
                         "othervideo1": 1}
    assert result["video_count"] == 2

    only_one = cache.search_transcript_segments("run", limit=1)
    assert {h["video_id"] for h in only_one["hits"]} == {"densevideo1"}
    assert only_one["video_count"] == 1


def test_cjk_partial_word_is_not_matched(cache):
    # Pinned limitation of the unicode61 tokenizer: CJK runs are one token, so a part of
    # the run does not match (the old substring search did). Whole tokens still match.
    _store(cache, "cjkvideo001", ["日本語の文章です"])
    assert cache.search_transcript_segments("日本語")["hits"] == []
    assert len(cache.search_transcript_segments("日本語の文章です")["hits"]) == 1


# ----- 5. title / channel resolution -------------------------------------------------

def test_title_and_channel_resolve_from_videos_then_virtual_then_watch_events(cache):
    for vid in ("fromvideos1", "fromvirtual", "fromwatches", "fromnothing"):
        _store(cache, vid, ["shared phrase here"])
    cache.set_videos("PLreal", [Video(id="fromvideos1", playlist_item_id="pi1",
                                      title="Videos Title", channel_title="Videos Chan")])
    cache.import_virtual_playlist("Hist", [
        {"video_id": "fromvirtual", "title": "Virtual Title", "channel": "Virtual Chan"},
    ])
    cache.add_watch_events([
        {"video_id": "fromwatches", "watched_at": "2025-01-01T00:00:00+00:00",
         "title": "Old Watch Title", "channel_title": "Old Chan", "channel_id": None,
         "is_ad": False},
        {"video_id": "fromwatches", "watched_at": "2025-06-01T00:00:00+00:00",
         "title": "New Watch Title", "channel_title": "New Chan", "channel_id": None,
         "is_ad": False},
        # A watch event never overrides a better source.
        {"video_id": "fromvideos1", "watched_at": "2025-06-01T00:00:00+00:00",
         "title": "Watch Title", "channel_title": "Watch Chan", "channel_id": None,
         "is_ad": False},
    ])
    hits = {h["video_id"]: h for h in cache.search_transcript_segments("shared phrase")["hits"]}
    assert (hits["fromvideos1"]["title"], hits["fromvideos1"]["channel"]) == \
        ("Videos Title", "Videos Chan")
    assert (hits["fromvirtual"]["title"], hits["fromvirtual"]["channel"]) == \
        ("Virtual Title", "Virtual Chan")
    assert (hits["fromwatches"]["title"], hits["fromwatches"]["channel"]) == \
        ("New Watch Title", "New Chan")
    assert (hits["fromnothing"]["title"], hits["fromnothing"]["channel"]) == (None, None)


# ----- 6. scope ----------------------------------------------------------------------

def test_playlist_scope_restricts_hits(cache):
    for vid in ("realvideo01", "virtvideo01", "loosevideo1"):
        _store(cache, vid, ["common words"])
    cache.set_videos("PLreal", [Video(id="realvideo01", playlist_item_id="pi1",
                                      title="R", channel_title="C")])
    vpid = cache.import_virtual_playlist("Hist", [{"video_id": "virtvideo01"}])

    def ids(scope):
        return {h["video_id"] for h in
                cache.search_transcript_segments("common", playlist_id=scope)["hits"]}

    assert ids("PLreal") == {"realvideo01"}
    assert ids(f"virtual_{vpid}") == {"virtvideo01"}
    assert ids(None) == {"realvideo01", "virtvideo01", "loosevideo1"}


# ----- 7. re-fetch replaces, clear empties -------------------------------------------

def test_refetch_replaces_segments_and_clear_empties_index(cache):
    _store(cache, "replacevid1", ["first version words"])
    _store(cache, "replacevid1", ["second version words"])
    hits = cache.search_transcript_segments("version words")["hits"]
    assert len(hits) == 1 and "second" in hits[0]["snippet"]

    cache.clear_transcript_cache()
    with sqlite3.connect(cache.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM transcript_fts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM transcript_fts_state").fetchone()[0] == 0
    assert cache.search_transcript_segments("version")["hits"] == []


def test_transcript_no_longer_success_is_not_returned(cache):
    _store(cache, "flippedvid1", ["some words"])
    cache.cache_transcript(video_id="flippedvid1", transcript_text=None, transcript_json=None,
                           language=None, auto_generated=False, fetch_status="NOT_AVAILABLE")
    assert cache.search_transcript_segments("words")["hits"] == []


# ----- 8. query syntax is inert ------------------------------------------------------

@pytest.mark.parametrize("query", ['say "hi', "a-b", "this AND that", "wild*", "col:umn",
                                   "NEAR(a b", "-", '"', "say\x00hi"])
def test_fts_syntax_in_query_does_not_raise(cache, query):
    _store(cache, "syntaxvid01", ["say hi to a b and this and that"])
    cache.search_transcript_segments(query)


@pytest.mark.parametrize("query", ["", "   ", "\x00"])
def test_empty_query_raises(cache, query):
    with pytest.raises(ValueError):
        cache.search_transcript_segments(query)


@pytest.mark.parametrize("limit", [0, -1, 2.5, None, True, "3"])
def test_limit_must_be_a_positive_integer(cache, limit):
    _store(cache, "limitvideo1", ["we run"])
    with pytest.raises(ValueError):
        cache.search_transcript_segments("run", limit=limit)


# ----- 9. MCP tool -------------------------------------------------------------------

@pytest.fixture
def server(cache):
    srv = YangerMCPServer()
    srv.cache = cache
    return srv


@pytest.mark.asyncio
async def test_mcp_search_transcripts_result_shape(server, cache):
    for i in range(3):
        _store(cache, f"mcpvideo{i:03d}", ["intro", "Gradient descent step"])
    _cache_raw(cache, "brokenvid01", "{")

    result = await server._search_transcripts({"query": "Gradient Descent", "limit": 2})
    assert set(result) == {"results", "count", "video_count", "query", "scope",
                           "error_count", "errors", "indexed_now"}
    assert result["query"] == "Gradient Descent"
    assert result["scope"] == "all_cached"
    assert result["video_count"] == 2 and result["count"] == len(result["results"]) == 2
    assert result["error_count"] == 1 and result["errors"] == {"bad_json": 1}
    hit = result["results"][0]
    assert set(hit) == {"video_id", "title", "channel", "snippet", "start", "url", "language"}
    assert hit["url"] == f"https://youtu.be/{hit['video_id']}?t=10"


@pytest.mark.asyncio
async def test_mcp_search_transcripts_empty_query_is_an_error(server):
    result = await server._search_transcripts({"query": "  "})
    assert "error" in result


@pytest.mark.asyncio
async def test_mcp_empty_playlist_id_searches_all_cached(server, cache):
    _store(cache, "mcpvideo001", ["we run"])
    result = await server._search_transcripts({"query": "run", "playlist_id": ""})
    assert result["scope"] == "all_cached"
    assert [h["video_id"] for h in result["results"]] == ["mcpvideo001"]


@pytest.mark.asyncio
async def test_mcp_null_limit_uses_default_and_bad_limit_is_an_error(server, cache):
    _store(cache, "mcpvideo001", ["we run"])
    assert (await server._search_transcripts({"query": "run", "limit": None}))["count"] == 1
    for limit in (-1, 0, 2.5):
        result = await server._search_transcripts({"query": "run", "limit": limit})
        assert "positive integer" in result["error"]


# ----- 10. TUI :grep -----------------------------------------------------------------

def _fake_app(cache):
    app = SimpleNamespace(_cache=cache, status_bar=None, notes=[], toasts=[])
    app._notify_status = lambda msg, error=False: app.notes.append((msg, error))
    app.notify = lambda msg, **kw: app.toasts.append((msg, kw))
    return app


def _plain(markup):
    """What the toast shows: the markup parsed as Textual does (raises on bad markup)."""
    return Content.from_markup(markup).plain


async def test_grep_shows_hits_in_mmss_form(cache):
    _store(cache, "grepvideo01", ["intro", "[Music] so we run", "a [/] b run"], step=65.0)
    cache.set_videos("PL", [Video(id="grepvideo01", playlist_item_id="pi",
                                  title="My [b]Title[/b]", channel_title="C")])
    app = _fake_app(cache)
    await YouTubeRangerApp.grep_transcripts(app, "run")
    [(msg, kw)] = app.toasts
    assert kw["timeout"] == 15
    lines = _plain(msg).splitlines()
    assert "01:05  My [b]Title[/b]: [Music] so we **run**" in lines
    assert "02:10  My [b]Title[/b]: a [/] b **run**" in lines


async def test_grep_keeps_one_line_per_hit_and_few_videos(cache):
    _store(cache, "grepvideo01", ["line one\nline two run\nline three"])
    for i in range(2, 9):  # longer captions, so bm25 ranks grepvideo01 first
        _store(cache, f"grepvideo{i:02d}",
               ["a much longer caption in which we run on past every other caption"])
    app = _fake_app(cache)
    await YouTubeRangerApp.grep_transcripts(app, "run")
    lines = _plain(app.toasts[-1][0]).splitlines()
    assert "00:00  grepvideo01: line one line two **run** line three" in lines
    assert lines[0] == f"{GREP_VIDEO_LIMIT} transcript hits in {GREP_VIDEO_LIMIT} videos"
    assert GREP_VIDEO_LIMIT < 8


async def test_grep_no_match(cache):
    _store(cache, "grepvideo01", ["nothing relevant"])
    app = _fake_app(cache)
    await YouTubeRangerApp.grep_transcripts(app, "absent")
    assert any("No transcript matches" in _plain(m) for m, _ in app.toasts)


async def test_grep_empty_query_shows_usage(cache):
    app = _fake_app(cache)
    await YouTubeRangerApp.grep_transcripts(app, " ")
    assert app.notes == [("Usage: :grep <text>", True)]


async def test_grep_reports_unsearchable_transcripts(cache):
    _store(cache, "grepvideo01", ["we run"])
    _cache_raw(cache, "nojsonvid01", None)
    app = _fake_app(cache)
    await YouTubeRangerApp.grep_transcripts(app, "run")
    text = _plain(app.toasts[-1][0])
    assert "1 transcripts not searchable (no_json: 1)" in text


async def test_grep_surfaces_sqlite_errors(cache, monkeypatch):
    monkeypatch.setattr(cache, "search_transcript_segments",
                        MagicMock(side_effect=sqlite3.OperationalError("database is locked")))
    app = _fake_app(cache)
    await YouTubeRangerApp.grep_transcripts(app, "run")
    assert app.notes and app.notes[-1][1] is True and "database is locked" in app.notes[-1][0]
