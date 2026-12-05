"""Roadmap 4.2: `yanger table [videos|watches|channels]`, flat tables over cache views.

Synthetic cache (no network, YANGER_CACHE_DIR in tmp_path):
  aaa  watched twice (watch-event title differs from its virtual title), in History and
       Watch Later, SUCCESS transcript of two segments, duration PT5M
  bbb  watched once, channel Chan2, no channel_id
  ccc  only in History; title has a comma and rich markup
  eee  only in History, channel Chan2, SUCCESS transcript with '' JSON
  fff  only in Watch Later, no channel, SUCCESS transcript with broken JSON '{'
  ddd  an ad impression only (left out everywhere)
"""

import csv
import io
import json
import sqlite3
import subprocess
import sys

import pytest
from click.testing import CliRunner

from yanger import cache as cache_mod
from yanger import table_views as tv
from yanger.cache import PersistentCache
from yanger.cli import cli

DEFAULT_VIDEO_COLUMNS = ["video_id", "title", "channel", "url", "first_watched",
                         "last_watched", "watch_count", "playlists", "transcript_status"]
MARKUP_TITLE = "Comma, title [bold]x[/bold]"
A_FIRST, A_LAST = "2025-01-01T10:00:00+00:00", "2025-03-01T10:00:00+00:00"
B_WATCH, AD_WATCH = "2025-02-01T10:00:00+00:00", "2025-02-02T10:00:00+00:00"
INJECTIONS = [
    "1) UNION SELECT video_id, title FROM watch_events --",
    "1; DROP TABLE watch_events",
    "video_id IN (SELECT video_id FROM watch_events WHERE is_ad=1)",
    "load_extension('x') IS NULL",
    "1) UNION SELECT name, sql FROM sqlite_master --",
    "x' OR 1=1",
]


def _event(video_id, watched_at, title, channel, channel_id=None, is_ad=False):
    return {"video_id": video_id, "watched_at": watched_at, "title": title,
            "channel_title": channel, "channel_id": channel_id, "is_ad": is_ad}


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    d = tmp_path / "cache"
    monkeypatch.setenv("YANGER_CACHE_DIR", str(d))
    return d


@pytest.fixture
def cache(cache_dir):
    c = PersistentCache(cache_dir=cache_dir, auto_cleanup=False)
    c.import_virtual_playlist("History", [
        {"video_id": "aaa", "title": "Virtual A", "channel": "Chan1"},
        {"video_id": "bbb", "title": "B title", "channel": "Chan2"},
        {"video_id": "ccc", "title": MARKUP_TITLE, "channel": "Chan3"},
        {"video_id": "eee", "title": "E title", "channel": "Chan2"},
    ])
    c.import_virtual_playlist("Watch Later", [
        {"video_id": "aaa", "title": "Virtual A", "channel": "Chan1"},
        {"video_id": "fff", "title": "F title", "channel": ""},
    ])
    c.update_virtual_video_metadata("aaa", {"title": "Virtual A", "channel_title": "Chan1",
                                            "duration": "PT5M"})
    c.add_watch_events([
        _event("aaa", A_FIRST, "Watched A", "Chan1", "UC1"),
        _event("aaa", A_LAST, "Watched A", "Chan1", "UC1"),
        _event("bbb", B_WATCH, "B title", "Chan2"),
        _event("ddd", AD_WATCH, "An ad", "Advertiser", "UCad", is_ad=True),
    ])
    c.cache_transcript("aaa", None, json.dumps({"segments": [
        {"start": 0.0, "text": "hello"}, {"start": 1.0, "text": "world"}]}),
        "en", True, "SUCCESS")
    c.cache_transcript("eee", None, "", "en", True, "SUCCESS")
    c.cache_transcript("fff", None, "{", "en", True, "SUCCESS")
    return c


def _q(c, sql):
    conn = sqlite3.connect(c.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def _run(*args):
    return CliRunner().invoke(cli, ["table", *args])


def _tsv(result):
    return list(csv.reader(io.StringIO(result.stdout), delimiter="\t"))


# ----- views ---------------------------------------------------------------------------

def test_views_created_idempotent_and_repaired(cache):
    conn = sqlite3.connect(cache.db_path)
    views = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type='view'"))
    assert set(views) == {"view_videos", "view_watches", "view_channels"}
    schema_before = conn.execute("PRAGMA schema_version").fetchone()[0]
    conn.close()

    PersistentCache(cache_dir=cache.cache_dir, auto_cleanup=False)
    conn = sqlite3.connect(cache.db_path)
    assert dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type='view'")) == views
    assert conn.execute("PRAGMA schema_version").fetchone()[0] == schema_before  # no write
    conn.execute("DROP VIEW view_channels")
    conn.execute("DROP VIEW view_videos")
    conn.execute("CREATE VIEW view_videos AS SELECT 1")
    conn.commit()
    conn.close()

    PersistentCache(cache_dir=cache.cache_dir, auto_cleanup=False)
    conn = sqlite3.connect(cache.db_path)
    assert dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type='view'")) == views
    assert conn.execute("PRAGMA user_version").fetchone()[0] == PersistentCache.SCHEMA_VERSION
    conn.close()


def test_views_do_not_block_a_later_table_rebuild_migration(cache, monkeypatch):
    """A future migration that rebuilds a table a view reads must still run."""
    def rebuild(conn):
        conn.execute("CREATE TABLE watch_events_new AS SELECT * FROM watch_events")
        conn.execute("DROP TABLE watch_events")
        conn.execute("ALTER TABLE watch_events_new RENAME TO watch_events")

    monkeypatch.setattr(cache_mod, "_MIGRATIONS", cache_mod._MIGRATIONS + (rebuild,))
    monkeypatch.setattr(PersistentCache, "SCHEMA_VERSION", len(cache_mod._MIGRATIONS))
    c = PersistentCache(cache_dir=cache.cache_dir, auto_cleanup=False)
    assert _q(c, "PRAGMA user_version")[0]["user_version"] == len(cache_mod._MIGRATIONS)
    assert len(_q(c, "SELECT * FROM view_watches")) == 3


def test_ensure_views_rechecks_under_the_write_lock(cache, monkeypatch):
    """Another process may rebuild the views between the first look and BEGIN IMMEDIATE;
    the re-read inside the transaction then sees them current and changes nothing."""
    real, calls = tv._stored_sql, []

    def stale_once(conn):
        calls.append(1)
        return {} if len(calls) == 1 else real(conn)

    monkeypatch.setattr(tv, "_stored_sql", stale_once)
    conn = sqlite3.connect(cache.db_path)
    try:
        before = conn.execute("PRAGMA schema_version").fetchone()[0]
        tv.ensure_views(conn)
        assert len(calls) == 2
        assert conn.execute("PRAGMA schema_version").fetchone()[0] == before
        assert not conn.in_transaction
    finally:
        conn.close()


def test_view_videos_rows(cache):
    rows = {r["video_id"]: r for r in _q(cache, "SELECT * FROM view_videos")}
    assert set(rows) == {"aaa", "bbb", "ccc", "eee", "fff"}   # ddd is an ad only
    a = rows["aaa"]
    assert (a["title"], a["channel"], a["channel_id"]) == ("Watched A", "Chan1", "UC1")
    assert (a["first_watched"], a["last_watched"], a["watch_count"]) == (A_FIRST, A_LAST, 2)
    assert a["playlists"] == "History; Watch Later"
    assert a["url"] == "https://www.youtube.com/watch?v=aaa"
    assert (a["transcript_status"], a["transcript"], a["duration"]) == (
        "SUCCESS", "hello world", "PT5M")
    c = rows["ccc"]
    assert (c["watch_count"], c["first_watched"], c["transcript_status"]) == (
        0, None, "NOT_FETCHED")
    assert c["title"] == MARKUP_TITLE
    # SUCCESS rows with '' or broken JSON: no transcript text, and no query failure.
    assert (rows["eee"]["transcript_status"], rows["eee"]["transcript"]) == ("SUCCESS", None)
    assert (rows["fff"]["transcript_status"], rows["fff"]["transcript"]) == ("SUCCESS", None)


def test_view_watches_excludes_ads(cache):
    rows = _q(cache, "SELECT * FROM view_watches ORDER BY watched_at")
    assert [(r["video_id"], r["watched_at"]) for r in rows] == [
        ("aaa", A_FIRST), ("bbb", B_WATCH), ("aaa", A_LAST)]
    assert rows[0]["title"] == "Watched A"


def test_view_channels(cache):
    rows = {r["channel"]: r for r in _q(cache, "SELECT * FROM view_channels")}
    assert set(rows) == {"Chan1", "Chan2", "Chan3", None}
    assert (rows["Chan1"]["video_count"], rows["Chan1"]["watch_count"],
            rows["Chan1"]["transcript_count"]) == (1, 2, 1)
    assert rows["Chan1"]["url"] == "https://www.youtube.com/channel/UC1"
    assert (rows["Chan2"]["video_count"], rows["Chan2"]["watch_count"],
            rows["Chan2"]["url"]) == (2, 1, None)
    assert (rows[None]["video_count"], rows[None]["transcript_count"]) == (1, 1)


# ----- columns / where / sort / limit ------------------------------------------------------

def test_csv_header_is_default_columns(cache, tmp_path):
    out = tmp_path / "out.csv"
    r = _run("-o", str(out))
    assert r.exit_code == 0, r.output
    rows = list(csv.reader(out.open(newline="", encoding="utf-8")))
    assert rows[0] == DEFAULT_VIDEO_COLUMNS
    assert [row[0] for row in rows[1:]] == ["aaa", "bbb", "ccc", "eee", "fff"]  # default sort
    assert "Wrote 5 rows to" in r.stderr
    ccc = next(row for row in rows if row[0] == "ccc")
    assert ccc[1] == MARKUP_TITLE and ccc[4] == ""     # comma quoted; NULL written as ''


def test_columns_append_replace_and_errors(cache):
    r = _run("--columns", "+transcript,+duration", "--where", "video_id = 'aaa'")
    rows = _tsv(r)
    assert rows[0] == DEFAULT_VIDEO_COLUMNS + ["transcript", "duration"]
    assert rows[1][-2:] == ["hello world", "PT5M"]

    assert _tsv(_run("--columns", "video_id,title", "-n", "1"))[0] == ["video_id", "title"]

    mixed = _run("--columns", "+transcript,title")
    assert mixed.exit_code == 2 and "mixes" in mixed.output
    unknown = _run("--columns", "nope")
    assert unknown.exit_code == 2
    assert "unknown column nope" in unknown.output and "watch_count" in unknown.output


def test_where_sort_limit(cache):
    assert [row[0] for row in _tsv(_run("--where", "watch_count >= 2"))[1:]] == ["aaa"]
    asc = _tsv(_run("--sort", "last_watched desc", "--where", "watch_count > 0"))
    assert [row[0] for row in asc[1:]] == ["aaa", "bbb"]
    asc = _tsv(_run("--sort", "last_watched asc", "--where", "watch_count > 0"))
    assert [row[0] for row in asc[1:]] == ["bbb", "aaa"]
    bad = _run("--sort", "nope desc")
    assert bad.exit_code == 2 and "unknown sort column" in bad.output
    assert _run("--sort", "title sideways").exit_code == 2
    assert len(_tsv(_run("--limit", "1"))) == 2
    assert _run("--limit", "0").exit_code == 2
    # A keyword inside a string literal is data, not SQL.
    assert _run("--where", "title LIKE '%select%'").exit_code == 0
    chans = _tsv(_run("channels", "--sort", "watch_count desc", "-n", "1"))
    assert chans[1][0] == "Chan1"


@pytest.mark.parametrize("fragment", INJECTIONS)
def test_where_injection_rejected(cache, fragment):
    before = _q(cache, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    r = _run("--where", fragment)
    assert r.exit_code == 2, r.output
    assert "--where" in r.output
    assert _q(cache, "SELECT type, name, sql FROM sqlite_master ORDER BY name") == before
    assert _q(cache, "SELECT COUNT(*) AS n FROM watch_events")[0]["n"] == 4


@pytest.mark.parametrize("sql", [
    "SELECT transcript_text FROM video_transcripts",
    "ATTACH DATABASE ':memory:' AS other",
    "DELETE FROM watch_events",
    "PRAGMA user_version",
    "SELECT name FROM sqlite_master",
])
def test_guarded_connection_denies(cache, sql):
    conn = tv.open_guarded(cache.db_path)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(sql).fetchall()
        assert conn.execute("SELECT COUNT(*) FROM view_videos").fetchone()[0] == 5
        assert len(conn.execute("SELECT * FROM view_channels").fetchall()) == 4
    finally:
        conn.close()


def test_deadline_is_an_error_not_empty_rows(cache):
    with pytest.raises(tv.TableQueryError, match="longer than"):
        tv.query_table(cache.db_path, "videos", columns=["+transcript"], deadline_s=-1)


@pytest.mark.parametrize("table", list(tv.TABLES))
def test_every_column_alone_passes_the_guard(cache, table):
    """The guard allows exactly what the views read, for any projection or sort."""
    view = tv.TABLES[table][0]
    for col in [r["name"] for r in _q(cache, f"PRAGMA table_info({view})")]:
        res = tv.query_table(cache.db_path, table, columns=[col], sort=f"{col} desc",
                             where=f"{col} IS NOT NULL OR {col} IS NULL")
        assert res.columns == [col] and res.rows, col


# ----- output formats ------------------------------------------------------------------

def test_tsv_round_trips_tab_and_newline(cache, tmp_path):
    cache.add_watch_events([_event("ggg", "2025-04-01T00:00:00+00:00", "tab\there\nnew", "C")])
    out = tmp_path / "out.tsv"
    assert _run("--where", "video_id = 'ggg'", "-o", str(out)).exit_code == 0
    rows = list(csv.reader(out.open(newline="", encoding="utf-8"), delimiter="\t"))
    assert rows[1][1] == "tab\there\nnew"


def test_jsonl_null_and_non_ascii(cache, tmp_path):
    cache.add_watch_events([_event("hhh", "2025-04-01T00:00:00+00:00", "Café ☕", "C")])
    out = tmp_path / "out.jsonl"
    assert _run("-o", str(out)).exit_code == 0
    text = out.read_text(encoding="utf-8")
    assert "Café ☕" in text
    rows = {r["video_id"]: r for r in map(json.loads, text.splitlines())}
    assert rows["ccc"]["first_watched"] is None
    assert list(rows["hhh"]) == DEFAULT_VIDEO_COLUMNS


def test_parquet_round_trip(cache, tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    out = tmp_path / "w.parquet"
    r = _run("watches", "-o", str(out))
    assert r.exit_code == 0, r.output
    t = pq.read_table(out)
    assert t.column_names == ["watched_at", "video_id", "title", "channel", "url",
                              "transcript_status"]
    assert t.column("video_id").to_pylist() == ["aaa", "bbb", "aaa"]
    empty = tmp_path / "empty.parquet"
    assert _run("watches", "--where", "1 = 0", "-o", str(empty)).exit_code == 0
    assert pq.read_table(empty).column_names == t.column_names


def test_unsupported_suffix(cache, tmp_path):
    r = _run("-o", str(tmp_path / "x.xlsx"))
    assert r.exit_code == 2 and ".parquet" in r.output


def test_parquet_without_pyarrow(cache, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", None)
    out = tmp_path / "x.parquet"
    r = _run("-o", str(out))
    assert r.exit_code != 0
    assert "pip install 'yanger[parquet]'" in r.output
    assert not out.exists()


# ----- empty watch history ----------------------------------------------------------------

def test_empty_watch_events_warns(cache_dir):
    c = PersistentCache(cache_dir=cache_dir, auto_cleanup=False)
    r = _run("watches")
    assert r.exit_code == 0
    assert tv.WATCH_EVENTS_EMPTY in r.stderr and "0 rows" in r.stderr
    assert _tsv(r) == [["watched_at", "video_id", "title", "channel", "url",
                        "transcript_status"]]

    c.import_virtual_playlist("History", [{"video_id": "vvv", "title": "V", "channel": "C"}])
    r = _run("videos")
    assert r.exit_code == 0 and tv.WATCH_EVENTS_EMPTY in r.stderr
    assert [row[0] for row in _tsv(r)[1:]] == ["vvv"]


def test_ads_only_history_still_warns(cache_dir):
    c = PersistentCache(cache_dir=cache_dir, auto_cleanup=False)
    c.add_watch_events([_event("ddd", AD_WATCH, "An ad", "Advertiser", is_ad=True)])
    r = _run("watches")
    assert r.exit_code == 0 and tv.WATCH_EVENTS_EMPTY in r.stderr


def test_populated_history_does_not_warn(cache):
    assert tv.WATCH_EVENTS_EMPTY not in _run().stderr


# ----- terminal output -------------------------------------------------------------------

def test_terminal_table_prints_markup_literally_and_null_blank(cache, monkeypatch):
    monkeypatch.setattr(tv, "stdout_is_tty", lambda: True)
    monkeypatch.setenv("COLUMNS", "200")
    r = _run("--columns", "video_id,title,first_watched", "--where", "video_id = 'ccc'")
    assert r.exit_code == 0, r.output
    assert MARKUP_TITLE in r.stdout
    assert "None" not in r.stdout
    assert "1 rows" in r.stderr


def test_piped_stdout_holds_only_the_table(cache):
    """In a real process, log lines (the cache's INFO line) must not land in the TSV."""
    proc = subprocess.run([sys.executable, "-m", "yanger", "table", "-n", "2"],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines()[0].split("\t") == DEFAULT_VIDEO_COLUMNS
    assert len(proc.stdout.splitlines()) == 3
    assert "Initialized persistent cache" in proc.stderr


def test_closed_pipe_exits_quietly(cache, cache_dir):
    rows = [{"video_id": f"z{i:05d}", "title": "t" * 100, "channel": "C"} for i in range(3000)]
    cache.import_virtual_playlist("Big", rows)
    proc = subprocess.Popen([sys.executable, "-m", "yanger", "table"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    proc.stdout.readline()
    proc.stdout.close()
    stderr = proc.stderr.read().decode()
    proc.wait(timeout=60)
    assert "Traceback" not in stderr and "BrokenPipe" not in stderr
    assert proc.returncode == 1


# ----- review fixes ----------------------------------------------------------------------

def test_empty_history_watch_count_is_zero_and_the_warning_says_so(cache_dir):
    c = PersistentCache(cache_dir=cache_dir, auto_cleanup=False)
    c.import_virtual_playlist("History", [{"video_id": "vvv", "title": "V", "channel": "C"}])
    r = _run("--columns", "video_id,first_watched,last_watched,watch_count")
    assert _tsv(r)[1] == ["vvv", "", "", "0"]
    assert "watch_count is 0" in r.stderr and "watch_count are blank" not in r.stderr


def test_unwritable_output_is_a_click_error(cache, tmp_path):
    r = _run("-o", str(tmp_path / "no" / "such" / "dir.csv"))
    assert r.exit_code == 1 and isinstance(r.exception, SystemExit)
    assert "dir.csv" in r.output


def test_sqlite_error_without_where_is_a_click_error(cache, monkeypatch):
    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(tv, "query_table", locked)
    r = _run()
    assert r.exit_code == 1 and isinstance(r.exception, SystemExit)
    assert "database is locked" in r.output


@pytest.mark.skipif(not hasattr(sqlite3.Connection, "setlimit"),
                    reason="Connection.setlimit needs Python 3.11+")
def test_where_cannot_allocate_huge_values(cache):
    with pytest.raises(tv.TableQueryError, match="too big"):
        tv.query_table(cache.db_path, "videos", where="length(randomblob(100000000)) > 0")


@pytest.mark.parametrize("fragment", [
    "video_id IN watch_events",
    'video_id IN "cache_metadata"',
    "video_id NOT IN pragma_table_info('watch_events')",
    "video_id in json_each('[1]')",
])
def test_where_rejects_selectless_subqueries(fragment):
    with pytest.raises(tv.TableQueryError, match="IN"):
        tv.check_where(fragment)


@pytest.mark.parametrize("fragment", [
    "video_id IN ('aaa', 'bbb')", "video_id NOT IN('aaa')", "title = 'in watch_events'"])
def test_where_allows_in_lists(fragment):
    tv.check_where(fragment)


@pytest.mark.parametrize("table", list(tv.TABLES))
def test_videos_fallbacks_use_an_index(cache, table):
    """The title/channel/duration/description fallbacks look videos up by id per row."""
    view = tv.TABLES[table][0]
    plan = [r["detail"] for r in _q(cache, f"EXPLAIN QUERY PLAN SELECT * FROM {view}")]
    assert not [d for d in plan if d == "SCAN v" or d.startswith("SCAN v ")], plan
