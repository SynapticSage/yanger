"""Roadmap 4.15: Shorts and music from YouTube's own data.

- categoryId (snippet.categoryId of videos.list; Music is "10") is cached on virtual_videos
  by `yanger fetch-metadata` (migration 6, after 4.12's migration 5).
- Takeout's YouTube Music marker (the record header "YouTube Music", or a music.youtube.com
  watch URL) is stored per watch as watch_events.is_music.
- The backfill queue's skip_music uses both; skip_shorts' cutoff is 180 s (ruled 2026-12-10).

All data is invented and built in tmp_path; nothing touches the network.
"""

import json
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import mcp.types as mcp_types
import pytest
from click.testing import CliRunner

from yanger import cache as cache_mod
from yanger.cache import PersistentCache
from yanger.core.transcript_fetcher import TranscriptData, TranscriptSegment
from yanger.mcp_server import MUSIC_RULE, SHORTS_RULE, YangerMCPServer
from yanger.takeout import TakeoutParser

FIXTURE_HTML = Path(__file__).parent / "fixtures" / "watch_history_sample.html"


def _sql(db_path, query, params=()):
    with sqlite3.connect(db_path) as conn:
        return conn.execute(query, params).fetchall()


def _cols(db_path, table):
    return {r[1] for r in _sql(db_path, f"PRAGMA table_info({table})")}


def vid(name: str) -> str:
    """An 11-character synthetic video id."""
    return name.ljust(11, "_")[:11]


def _event(video_id, when="2025-01-01T12:00:00+00:00", **extra):
    return {"video_id": video_id, "watched_at": when, "title": "T", "channel_title": "C",
            "channel_id": None, "is_ad": False, **extra}


# ----- cache: migration 6 -------------------------------------------------------------

def test_v5_db_migrates_in_place(tmp_path, monkeypatch):
    # Build the db the previous code built: the base schema plus migrations 1-5 only.
    with monkeypatch.context() as m:
        m.setattr(cache_mod, "_MIGRATIONS", cache_mod._MIGRATIONS[:5])
        m.setattr(PersistentCache, "SCHEMA_VERSION", 5)
        v5 = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)
        v5.import_virtual_playlist("History (Imported)", [
            {"video_id": "vidFETCHED1", "title": "Old", "channel": "Ch"}])
    with sqlite3.connect(v5.db_path) as conn:   # rows as the v5 code wrote them
        conn.execute("UPDATE virtual_videos SET duration = 'PT4M', "
                     "metadata_fetched_at = '2025-05-05 05:05:05'")   # already fetched
        conn.execute("INSERT INTO watch_events (video_id, watched_at, title, channel_title, "
                     "channel_id, is_ad) VALUES ('vidFETCHED1', '2025-01-01T12:00:00+00:00', "
                     "'Old', 'Ch', NULL, 0)")
        conn.commit()
    assert _sql(v5.db_path, "PRAGMA user_version") == [(5,)]
    assert "category_id" not in _cols(v5.db_path, "virtual_videos")
    assert "is_music" not in _cols(v5.db_path, "watch_events")
    old_vv = _sql(v5.db_path, "SELECT video_id, title, duration, metadata_fetched_at "
                              "FROM virtual_videos")
    old_we = _sql(v5.db_path, "SELECT video_id, watched_at, title, is_ad FROM watch_events")

    reopened = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)

    version = _sql(reopened.db_path, "PRAGMA user_version")[0][0]
    assert version == PersistentCache.SCHEMA_VERSION and version >= 6
    assert "category_id" in _cols(reopened.db_path, "virtual_videos")
    assert "is_music" in _cols(reopened.db_path, "watch_events")
    assert _sql(reopened.db_path, "SELECT video_id, title, duration, metadata_fetched_at "
                                  "FROM virtual_videos") == old_vv
    assert _sql(reopened.db_path,
                "SELECT video_id, watched_at, title, is_ad FROM watch_events") == old_we
    assert _sql(reopened.db_path, "SELECT category_id FROM virtual_videos") == [(None,)]
    assert _sql(reopened.db_path, "SELECT is_music FROM watch_events") == [(None,)]
    # Fetched before 4.15, so it has no category: fetch-metadata offers it once more.
    assert reopened.get_virtual_videos_without_metadata() == ["vidFETCHED1"]

    PersistentCache(cache_dir=tmp_path, auto_cleanup=False)   # re-open: no-op
    assert _sql(reopened.db_path, "PRAGMA user_version")[0][0] == version
    with sqlite3.connect(reopened.db_path) as conn:
        cache_mod._migration_6_music_signals(conn)   # columns present: no error


def test_update_metadata_stores_category(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)
    cache.import_virtual_playlist("P", [{"video_id": "vidMUSIC001"},
                                        {"video_id": "vidNOCAT001"}])
    assert set(cache.get_virtual_videos_without_metadata()) == {"vidMUSIC001", "vidNOCAT001"}

    cache.update_virtual_video_metadata("vidMUSIC001", {"title": "Song", "category_id": "10"})
    cache.update_virtual_video_metadata("vidNOCAT001", {"title": "Talk"})

    rows = dict(_sql(cache.db_path, "SELECT video_id, category_id FROM virtual_videos"))
    assert rows == {"vidMUSIC001": "10", "vidNOCAT001": ""}
    assert cache.get_virtual_videos_without_metadata() == []


def test_mark_category_unavailable_stops_reselection(tmp_path):
    # A video fetched before 4.15 that YouTube no longer returns (deleted / private) would
    # otherwise be re-requested by every fetch-metadata run.
    cache = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)
    cache.import_virtual_playlist("P", [{"video_id": "vidGONE0001"},
                                        {"video_id": "vidKEPT0001"}])
    cache.update_virtual_video_metadata("vidKEPT0001", {"title": "K", "category_id": "22"})
    with sqlite3.connect(cache.db_path) as conn:   # fetched before 4.15
        conn.execute("UPDATE virtual_videos SET title = 'G', category_id = NULL, "
                     "metadata_fetched_at = '2025-01-01' WHERE video_id = 'vidGONE0001'")
        conn.commit()
    assert cache.get_virtual_videos_without_metadata() == ["vidGONE0001"]

    assert cache.mark_category_unavailable(["vidGONE0001", "vidKEPT0001"]) == 1

    assert cache.get_virtual_videos_without_metadata() == []
    rows = dict(_sql(cache.db_path, "SELECT video_id, category_id FROM virtual_videos"))
    assert rows == {"vidGONE0001": "", "vidKEPT0001": "22"}   # a known category is kept


# ----- api client ---------------------------------------------------------------------

def test_api_client_maps_category_id():
    from yanger.api_client import YouTubeAPIClient
    auth = MagicMock()
    client = YouTubeAPIClient(auth=auth)
    auth.get_youtube_service.return_value.videos.return_value.list.return_value \
        .execute.return_value = {"items": [
            {"id": "vidMUSIC001", "snippet": {"title": "Song", "categoryId": "10"},
             "contentDetails": {"duration": "PT3M"}},
            {"id": "vidNOCAT001", "snippet": {"title": "Talk"},
             "contentDetails": {"duration": "PT9M"}},
        ]}
    got = {v["video_id"]: v["category_id"]
           for v in client.get_videos_by_ids(["vidMUSIC001", "vidNOCAT001"])}
    assert got == {"vidMUSIC001": "10", "vidNOCAT001": None}


def test_api_client_raises_on_api_error():
    # An API error must not look like a batch YouTube answered with no items: fetch-metadata
    # marks ids missing from an answered batch as having no category, so [] must mean that.
    from googleapiclient.errors import HttpError
    from yanger.api_client import YouTubeAPIClient

    class _Resp(dict):
        status = 500
        reason = "backendError"

    auth = MagicMock()
    client = YouTubeAPIClient(auth=auth)
    auth.get_youtube_service.return_value.videos.return_value.list.return_value \
        .execute.side_effect = HttpError(resp=_Resp(), content=b'{"error": "backend"}')
    with pytest.raises(HttpError):
        client.get_videos_by_ids(["vidERROR001"])


# ----- Takeout: the YouTube Music marker ----------------------------------------------

def test_takeout_html_marks_youtube_music():
    watches = TakeoutParser()._parse_watch_history_events_content(FIXTURE_HTML.read_text())
    marks = {w.video_id: w.is_music for w in watches}
    assert marks["vidM0000007"] is True   # header "YouTube Music", music.youtube.com link
    assert marks["vidA0000001"] is False
    assert not any(m for v, m in marks.items() if v != "vidM0000007")


def test_takeout_html_marker_by_header_or_url_alone():
    cell = ('<div class="outer-cell mdl-cell"><div class="mdl-grid"><div class="header-cell">'
            '<p class="mdl-typography--title">{header}<br></p></div>'
            '<div class="content-cell mdl-cell mdl-cell--6-col mdl-typography--body-1">Watched '
            '<a href="https://{host}/watch?v={vid}">T</a><br>Jan 3, 2025, 12:15:00 AM EDT'
            '</div></div></div>')
    content = "<html>" + "".join(cell.format(header=h, host=host, vid=v) for h, host, v in (
        ("YouTube Music", "www.youtube.com", "vidHEADER01"),
        ("YouTube", "music.youtube.com", "vidURLONLY1"),
        ("YouTube", "www.youtube.com", "vidPLAIN001"))) + "</html>"
    marks = {w.video_id: w.is_music
             for w in TakeoutParser()._parse_watch_history_events_content(content)}
    assert marks == {"vidHEADER01": True, "vidURLONLY1": True, "vidPLAIN001": False}


def test_takeout_json_marks_youtube_music():
    def rec(v, header, host="www.youtube.com"):
        r = {"title": f"Watched {v}", "titleUrl": f"https://{host}/watch?v={v}",
             "time": "2025-01-01T12:00:00.000Z"}
        if header is not None:
            r["header"] = header
        return r

    content = json.dumps([rec("vidHEADER01", "YouTube Music"),
                          rec("vidURLONLY1", "YouTube", host="music.youtube.com"),
                          rec("vidPLAIN001", "YouTube"),
                          rec("vidNOHEAD01", None)])
    marks = {w.video_id: w.is_music
             for w in TakeoutParser()._parse_watch_history_json_events_content(content)}
    assert marks == {"vidHEADER01": True, "vidURLONLY1": True, "vidPLAIN001": False,
                     "vidNOHEAD01": False}


def test_add_watch_events_is_music_and_reimport_fills_null(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)

    def stored():
        return _sql(cache.db_path, "SELECT is_music FROM watch_events")[0][0]

    cache.add_watch_events([_event("vidM0000007")])          # recorded before 4.15
    assert stored() is None
    cache.add_watch_events([_event("vidM0000007", is_music=True)])   # a re-import fills it
    assert stored() == 1
    cache.add_watch_events([_event("vidM0000007", is_music=False)])  # never flips it
    assert stored() == 1
    cache.add_watch_events([_event("vidPLAIN001", is_music=False)])
    assert _sql(cache.db_path, "SELECT is_music FROM watch_events "
                               "WHERE video_id = 'vidPLAIN001'") == [(0,)]


def test_cli_takeout_import_records_is_music(tmp_path, monkeypatch):
    from yanger.cli import cli
    monkeypatch.setenv("YANGER_CACHE_DIR", str(tmp_path / "cache"))
    zpath = tmp_path / "takeout-20250101T000000Z-001.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.write(FIXTURE_HTML,
                 "Takeout/YouTube and YouTube Music/history/watch-history.html")

    result = CliRunner().invoke(cli, ["takeout", str(zpath)])
    assert result.exit_code == 0, result.output

    rows = dict(_sql(PersistentCache().db_path,
                     "SELECT video_id, MAX(is_music) FROM watch_events GROUP BY video_id"))
    assert rows["vidM0000007"] == 1
    assert rows["vidA0000001"] == 0


def test_cli_fetch_metadata_caches_category_and_marks_missing(tmp_path, monkeypatch):
    from yanger import api_client as api_mod, auth as auth_mod
    from yanger.cli import cli
    monkeypatch.setenv("YANGER_CACHE_DIR", str(tmp_path / "cache"))
    cache = PersistentCache()
    cache.import_virtual_playlist("P", [{"video_id": "vidMUSIC001"},
                                        {"video_id": "vidGONE0001"}])
    monkeypatch.setattr(auth_mod, "YouTubeAuth", MagicMock())
    client = MagicMock()
    client.get_videos_by_ids.return_value = [
        {"video_id": "vidMUSIC001", "title": "Song", "category_id": "10"}]
    client.get_quota_remaining.return_value = 9999
    monkeypatch.setattr(api_mod, "YouTubeAPIClient", MagicMock(return_value=client))

    result = CliRunner().invoke(cli, ["fetch-metadata"], input="y\n")
    assert result.exit_code == 0, result.output
    assert "without metadata or a YouTube category" in result.output

    rows = dict(_sql(cache.db_path, "SELECT video_id, category_id FROM virtual_videos"))
    assert rows == {"vidMUSIC001": "10", "vidGONE0001": ""}
    assert "Failed/not found: 1" in result.output
    assert "Marked 1 videos as having no YouTube category" in result.output


def test_cli_fetch_metadata_answered_empty_batch_marks_all(tmp_path, monkeypatch):
    # A batch YouTube answered with no items (every id deleted or private) is marked, so it
    # is not re-requested, at 1 quota unit, by every run.
    from yanger import api_client as api_mod, auth as auth_mod
    from yanger.cli import cli
    monkeypatch.setenv("YANGER_CACHE_DIR", str(tmp_path / "cache"))
    cache = PersistentCache()
    cache.import_virtual_playlist("P", [{"video_id": "vidGONE0001"},
                                        {"video_id": "vidGONE0002"}])
    monkeypatch.setattr(auth_mod, "YouTubeAuth", MagicMock())
    client = MagicMock()
    client.get_videos_by_ids.return_value = []
    client.get_quota_remaining.return_value = 9999
    monkeypatch.setattr(api_mod, "YouTubeAPIClient", MagicMock(return_value=client))

    result = CliRunner().invoke(cli, ["fetch-metadata"], input="y\n")
    assert result.exit_code == 0, result.output
    assert "Failed/not found: 2" in result.output
    assert "Marked 2 videos as having no YouTube category" in result.output
    assert _sql(cache.db_path, "SELECT DISTINCT category_id FROM virtual_videos") == [("",)]


def test_cli_fetch_metadata_api_error_marks_nothing(tmp_path, monkeypatch):
    # get_videos_by_ids raises on an API error: that is a failure to ask, not YouTube saying
    # the videos have no category.
    from googleapiclient.errors import HttpError
    from yanger import api_client as api_mod, auth as auth_mod
    from yanger.cli import cli

    class _Resp(dict):
        status = 500
        reason = "backendError"

    monkeypatch.setenv("YANGER_CACHE_DIR", str(tmp_path / "cache"))
    cache = PersistentCache()
    cache.import_virtual_playlist("P", [{"video_id": "vidERROR001"}])
    monkeypatch.setattr(auth_mod, "YouTubeAuth", MagicMock())
    client = MagicMock()
    client.get_videos_by_ids.side_effect = HttpError(resp=_Resp(), content=b"{}")
    client.get_quota_remaining.return_value = 9999
    monkeypatch.setattr(api_mod, "YouTubeAPIClient", MagicMock(return_value=client))

    result = CliRunner().invoke(cli, ["fetch-metadata"], input="y\n")
    assert result.exit_code == 0, result.output
    assert "Error fetching batch" in result.output
    assert "Failed/not found: 1" in result.output
    assert "Marked" not in result.output
    assert _sql(cache.db_path, "SELECT category_id FROM virtual_videos") == [(None,)]
    assert cache.get_virtual_videos_without_metadata() == ["vidERROR001"]


# ----- backfill queue -----------------------------------------------------------------

def make_server(tmp_path, videos, categories=None, watches=(), durations=None):
    """videos: (name, title, channel) in playlist order; categories: name -> categoryId as
    fetch-metadata caches it; durations: name -> ISO 8601."""
    cache = PersistentCache(cache_dir=tmp_path)
    cache.import_virtual_playlist("History (Imported)", [
        {"video_id": vid(n), "title": t, "channel": c} for n, t, c in videos])
    if watches:
        cache.add_watch_events(list(watches))
    for n, t, c in videos:
        meta = {}
        if categories and n in categories:
            meta["category_id"] = categories[n]
        if durations and n in durations:
            meta["duration"] = durations[n]
        if meta:
            # title and channel_title too: the UPDATE blanks whatever it is not given.
            cache.update_virtual_video_metadata(
                vid(n), {"title": t, "channel_title": c, **meta})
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
async def test_skip_music_by_category_and_marker(tmp_path):
    srv, pid = make_server(
        tmp_path,
        [("cat10", "Song", "Normal"), ("marked", "Tune", "Normal"),
         ("cat22", "Vlog", "Normal"), ("nocat", "Talk", "Normal")],
        categories={"cat10": "10", "cat22": "22"},
        watches=[_event(vid("marked"), is_music=True)])
    res = await fetch(srv, pid, filter=["skip_music"])
    assert fetched(res) == ids("cat22", "nocat")
    q = res["queue"]
    assert q["excluded"] == {"shorts": 0, "music": 2}
    assert q["unknown"] == {"channel": 0, "category": 1}
    [warning] = [w for w in q["warnings"] if "no cached YouTube category" in w]
    assert warning.startswith("1 queued videos have no cached YouTube category")
    assert "1 were never fetched" in warning and "yanger fetch-metadata" in warning
    assert q["detection"]["music"] == MUSIC_RULE
    assert "10" in MUSIC_RULE and "YouTube Music" in MUSIC_RULE and "categoryId" in MUSIC_RULE


@pytest.mark.asyncio
async def test_cached_category_decides_over_marker_and_channel(tmp_path):
    # YouTube Music also plays podcasts and ordinary videos, and the channel rule is a guess:
    # a cached non-Music category wins over both. A Music category wins over a plain channel.
    srv, pid = make_server(
        tmp_path,
        [("podcast", "Ep 1", "Show"), ("topic22", "Interview", "Band - Topic"),
         ("song", "Song", "Plain Name")],
        categories={"podcast": "22", "topic22": "22", "song": "10"},
        watches=[_event(vid("podcast"), is_music=True)])
    res = await fetch(srv, pid, filter=["skip_music"])
    assert fetched(res) == ids("podcast", "topic22")
    assert res["queue"]["excluded"]["music"] == 1
    assert res["queue"]["unknown"] == {"channel": 0, "category": 0}


@pytest.mark.asyncio
async def test_ad_marker_and_fetched_without_category(tmp_path):
    # An ad impression on YouTube Music says nothing about the video; '' means fetch-metadata
    # ran and YouTube gave no category, which a re-run cannot fix, so the warning says so.
    srv, pid = make_server(
        tmp_path, [("ad", "Ad", "Brand"), ("gone", "Gone", None)],
        categories={"gone": ""},
        watches=[_event(vid("ad"), is_music=True, is_ad=True)])
    res = await fetch(srv, pid, filter=["skip_music"])
    assert fetched(res) == ids("ad", "gone")
    q = res["queue"]
    assert q["unknown"] == {"channel": 1, "category": 2}
    [warning] = [w for w in q["warnings"] if "no cached YouTube category" in w]
    assert "1 were never fetched" in warning
    assert "1 were fetched but YouTube gave no category" in warning


@pytest.mark.asyncio
async def test_real_playlist_category_unknown_is_not_sent_to_fetch_metadata(tmp_path):
    """A real-playlist video outside every imported playlist gets no cached category from
    fetch-metadata, so the warning must not promise that it would."""
    from yanger.models import Video
    srv, _ = make_server(tmp_path, [("w", "Watched", "C")])
    items = [Video(id=vid("talk"), playlist_item_id="pi1", title="Talk",
                   channel_title="Some Channel", playlist_id="PLreal")]
    srv.api_client.get_playlist_items.side_effect = None
    srv.api_client.get_playlist_items.return_value = items
    srv.cache.get_videos = MagicMock(return_value=None)
    res = await fetch(srv, "PLreal", filter=["skip_music"])
    assert fetched(res) == ids("talk")
    q = res["queue"]
    assert q["unknown"] == {"channel": 0, "category": 1}
    [warning] = [w for w in q["warnings"] if "no cached YouTube category" in w]
    assert "1 are in no imported playlist" in warning
    assert "fetch-metadata" not in warning


@pytest.mark.asyncio
async def test_watched_video_outside_every_playlist_is_not_called_unwatched(tmp_path):
    """watch_events has no foreign key to virtual_videos: a watched video whose History
    playlist was removed has watches but no cached-category row. The warning must not say
    it is not in watch history."""
    from yanger.models import Video
    srv, _ = make_server(tmp_path, [("w", "Watched", "C")],
                         watches=[_event(vid("orphan"))])
    items = [Video(id=vid("orphan"), playlist_item_id="pi1", title="Orphan",
                   channel_title="Some Channel", playlist_id="PLreal")]
    srv.api_client.get_playlist_items.side_effect = None
    srv.api_client.get_playlist_items.return_value = items
    srv.cache.get_videos = MagicMock(return_value=None)
    res = await fetch(srv, "PLreal", filter=["skip_music"])
    assert fetched(res) == ids("orphan")
    [warning] = [w for w in res["queue"]["warnings"] if "no cached YouTube category" in w]
    assert "not in watch history" not in warning
    assert "1 are in no imported playlist" in warning


@pytest.mark.asyncio
async def test_shorts_cutoff_is_180(tmp_path):
    srv, pid = make_server(
        tmp_path,
        [("s259", "A", "C"), ("s300", "B", "C"), ("s301", "D", "C"), ("live", "E", "C")],
        durations={"s259": "PT2M59S", "s300": "PT3M", "s301": "PT3M1S", "live": "P0D"})
    res = await fetch(srv, pid, filter=["skip_shorts"])
    assert fetched(res) == ids("s301", "live")
    assert res["queue"]["excluded"] == {"shorts": 2, "music": 0}
    assert "180" in SHORTS_RULE and "180" in res["queue"]["detection"]["shorts"]

    handler = YangerMCPServer().server.request_handlers[mcp_types.ListToolsRequest]
    tools = (await handler(mcp_types.ListToolsRequest(method="tools/list"))).root.tools
    [batch] = [x for x in tools if x.name == "batch_fetch_transcripts"]
    description = batch.inputSchema["properties"]["filter"]["description"]
    assert "180" in description and "60 s" not in description
    assert "YouTube Music" in description
