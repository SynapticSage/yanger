"""Roadmap 4.1: read everything Takeout's watch-history.html holds, and keep rewatches.

The HTML parser used to regex bare `watch?v=` ids and dedupe them, so History rows had no
title, channel or watched-at time, and rewatches vanished. Now each watch becomes a row in
the `watch_events` table (one per watch, keyed on video_id + watched-at in UTC seconds), and
the History virtual playlist keeps one row per video carrying its most recent watch.
Also pins the first clause of proposal S16: a merge-mode re-import backfills title, channel
and added_at on History rows an older import left empty.

The fixture is synthetic, written in the real Takeout markup (one outer-cell div per record,
U+00A0 after "Watched", U+202F before AM/PM, and, as in a real export, every row stamped
with the export-time zone label, January rows included). Rows, newest first:
  R1 VID_A titled, channel   R2 ad VID_AD, two "Watched at" lines   R3 removed VID_R
  R4 rewatch of VID_A        R5 ad with an empty watch?v=           R6 a "Viewed" post
  R7 music.youtube.com VID_M R8 VID_T stamped with an unknown zone (XYZ)
"""

import json
import logging
import sqlite3
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from click.testing import CliRunner

from yanger.cache import PersistentCache
from yanger.cli import cli
from yanger.takeout import TakeoutParser

FIXTURE = (Path(__file__).parent / "fixtures" / "watch_history_sample.html").read_text(encoding="utf-8")
VID_A, VID_AD, VID_R, VID_M, VID_T = "vidA0000001", "vidAD000002", "vidR0000003", "vidM0000007", "vidT0000008"
CH_A = "UCaaaaaaaaaaaaaaaaaaaaaa"
YT = "Takeout/YouTube and YouTube Music"
HISTORY = "History (Imported)"
A_LATEST = datetime(2025, 8, 13, 23, 50, 23, tzinfo=timezone.utc)    # 7:50:23 PM EDT
A_REWATCH = datetime(2025, 1, 5, 14, 0, 0, tzinfo=timezone.utc)      # 10:00:00 AM EDT (fixed -4)


def _events(content=FIXTURE):
    p = TakeoutParser()
    return p, p._parse_watch_history_events_content(content)


def _zip(path, files):
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return path


def _rows(db_path, sql):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


# ----- parser ----------------------------------------------------------------------

def test_html_events_keep_every_watch_with_title_channel_and_utc_time():
    p, events = _events()
    assert [e.video_id for e in events] == [VID_A, VID_AD, VID_R, VID_A, VID_M, VID_T]
    a, a_old = events[0], events[3]
    assert a.added_at == A_LATEST and a.added_at.utcoffset().total_seconds() == 0
    assert a_old.added_at == A_REWATCH
    assert a.title == "Title & A"                       # HTML-unescaped
    assert (a.channel, a.channel_id) == ("Chan A", CH_A)
    m = events[4]
    assert (m.title, m.channel, m.channel_id) == ("Music 'M'", "Chan M", "UCmmmmmmmmmmmmmmmmmmmmmm")
    assert not any(e.is_ad for e in (a, a_old, m))


def test_removed_video_row_has_no_title_and_no_channel():
    _, events = _events()
    r = events[2]
    assert r.video_id == VID_R
    assert (r.title, r.channel, r.channel_id) == (None, None, None)
    assert r.added_at == datetime(2025, 8, 12, 19, 0, 0, tzinfo=timezone.utc)


def test_ad_row_is_flagged_and_watched_at_line_is_not_a_channel():
    _, events = _events()
    ad = events[1]
    assert ad.video_id == VID_AD
    assert ad.is_ad is True
    assert ad.channel is None and ad.channel_id is None
    assert ad.title == "Ad Spot"


def test_skips_are_counted_by_kind_and_posts_are_not_counted():
    p, events = _events()
    t = events[5]
    assert t.video_id == VID_T and t.added_at is None    # kept, but no parseable time
    # R5: empty watch?v=; R8: zone XYZ; R2: its second "Watched at" impression is not stored.
    assert p.history_skipped == {"no_video_id": 1, "unparsed_time": 1, "extra_ad_impression": 1}


def test_layout_drift_is_counted_and_logged_as_error(caplog):
    caplog.set_level(logging.WARNING, logger="yanger.takeout")
    p, events = _events(f'<a href="https://www.youtube.com/watch?v={VID_A}">x</a>')
    assert events == []
    assert p.history_skipped["unrecognized_row"] == 1
    assert any(r.levelno == logging.ERROR and "unrecognized_row" in r.getMessage()
               for r in caplog.records)


def test_deduped_history_keeps_latest_watch_per_video():
    videos = TakeoutParser()._parse_watch_history_content(FIXTURE)
    assert [v.video_id for v in videos] == [VID_A, VID_AD, VID_R, VID_M, VID_T]
    assert videos[0].added_at == A_LATEST
    assert videos[0].channel_id == CH_A


def _assert_history(playlists):
    hist = playlists[HISTORY]
    ids = [v.video_id for v in hist.videos]
    assert len(ids) == len(set(ids)) == 5
    assert hist.videos[0].video_id == VID_A and hist.videos[0].added_at == A_LATEST
    assert len(hist.watches) == 6


def test_process_path_directory_and_zip_carry_watches(tmp_path):
    d = tmp_path / "dir" / "YouTube and YouTube Music" / "history"
    d.mkdir(parents=True)
    (d / "watch-history.html").write_text(FIXTURE, encoding="utf-8")
    _assert_history(TakeoutParser().process_path(tmp_path / "dir"))

    z = _zip(tmp_path / "t.zip", {f"{YT}/history/watch-history.html": FIXTURE})
    _assert_history(TakeoutParser().process_path(z))


def test_json_and_html_give_the_same_watch_key():
    record = {
        "header": "YouTube", "title": "Watched Title & A",
        "titleUrl": f"https://www.youtube.com/watch?v={VID_A}",
        "subtitles": [{"name": "Chan A", "url": f"https://www.youtube.com/channel/{CH_A}"}],
        "time": "2025-08-13T23:50:23.456Z",
        "details": [{"name": "From Google Ads"}],
    }
    [j] = TakeoutParser()._parse_watch_history_json_events_content(json.dumps([record]))
    _, html_events = _events()
    h = html_events[0]

    def key(e):
        return (e.video_id, e.added_at.replace(microsecond=0).isoformat(), e.channel_id)

    assert key(j) == key(h) == (VID_A, "2025-08-13T23:50:23+00:00", CH_A)
    assert j.is_ad is True and h.is_ad is False


def test_process_multiple_unions_watches_and_recomputes_latest(tmp_path):
    rows = FIXTURE.split('<div class="outer-cell')
    head, cells = rows[0], rows[1:]
    older = head + "".join('<div class="outer-cell' + c for c in cells[2:])    # R3..R8
    newer = head + "".join('<div class="outer-cell' + c for c in cells[:4])    # R1..R4
    z_old = _zip(tmp_path / "old.zip", {f"{YT}/history/watch-history.html": older})
    z_new = _zip(tmp_path / "new.zip", {f"{YT}/history/watch-history.html": newer})

    hist = TakeoutParser().process_multiple([z_old, z_new])[HISTORY]

    assert len(hist.watches) == 6                          # R3, R4 overlap: deduped
    assert [w.video_id for w in hist.watches] == [VID_A, VID_AD, VID_R, VID_A, VID_M, VID_T]
    assert hist.videos[0].video_id == VID_A and hist.videos[0].added_at == A_LATEST


# ----- cache -----------------------------------------------------------------------

def _event_dicts(events):
    return [{
        "video_id": e.video_id,
        "watched_at": e.added_at.replace(microsecond=0).isoformat() if e.added_at else None,
        "title": e.title, "channel_title": e.channel, "channel_id": e.channel_id,
        "is_ad": e.is_ad,
    } for e in events]


def test_add_watch_events_is_idempotent_and_fills_gaps(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)
    _, events = _events()
    dicts = _event_dicts(events)
    dicts[0]["channel_title"] = None                       # first import lacks A's channel

    assert cache.add_watch_events(dicts) == {
        "new": 5, "existing": 0, "duplicate_in_batch": 0, "no_watched_at": 1}
    assert cache.add_watch_events(dicts) == {
        "new": 0, "existing": 5, "duplicate_in_batch": 0, "no_watched_at": 1}
    assert _rows(cache.db_path, "SELECT COUNT(*) FROM watch_events") == [(5,)]

    richer = _event_dicts(events[:1])
    assert cache.add_watch_events(richer) == {
        "new": 0, "existing": 1, "duplicate_in_batch": 0, "no_watched_at": 0}
    assert _rows(cache.db_path,
                 f"SELECT channel_title, is_ad FROM watch_events WHERE video_id='{VID_A}' "
                 "AND watched_at='2025-08-13T23:50:23+00:00'") == [("Chan A", 0)]
    assert _rows(cache.db_path, f"SELECT is_ad FROM watch_events WHERE video_id='{VID_AD}'") == [(1,)]


def test_merge_backfills_empty_fields_and_never_moves_backward(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)
    # The old HTML importer stored id-only rows.
    pid = cache.import_virtual_playlist(HISTORY, [
        {"video_id": VID_A, "title": None, "channel": None, "added_at": None},
        {"video_id": VID_M, "title": None, "channel": None, "added_at": None},
        {"video_id": VID_R, "title": None, "channel": None, "added_at": "2025-09-01T00:00:00+00:00"},
    ])
    cache.update_virtual_video_metadata(VID_M, {"title": "Fetched Title", "channel_title": "Fetched Ch"})

    cache.update_or_create_virtual_playlist(HISTORY, [
        {"video_id": VID_A, "title": "Title & A", "channel": "Chan A", "added_at": A_LATEST.isoformat()},
        {"video_id": VID_M, "title": "Music 'M'", "channel": "Chan M", "added_at": "2025-01-02T04:15:00+00:00"},
        {"video_id": VID_R, "title": None, "channel": None, "added_at": "2025-08-12T19:00:00+00:00"},
    ], merge=True)

    rows = {r["video_id"]: r for r in cache.get_virtual_videos(pid)}
    assert (rows[VID_A]["title"], rows[VID_A]["channel_title"], rows[VID_A]["added_at"]) == \
        ("Title & A", "Chan A", A_LATEST.isoformat())
    # A fetch-metadata title is kept; its empty added_at is still filled.
    assert (rows[VID_M]["title"], rows[VID_M]["channel_title"]) == ("Fetched Title", "Fetched Ch")
    assert rows[VID_M]["added_at"] == "2025-01-02T04:15:00+00:00"
    # added_at only moves forward.
    assert rows[VID_R]["added_at"] == "2025-09-01T00:00:00+00:00"
    assert len(rows) == 3


# ----- CLI end to end ----------------------------------------------------------------

def _history_rows(cache_dir):
    return {r[0]: r[1:] for r in _rows(
        cache_dir / "cache.db",
        "SELECT v.video_id, v.title, v.channel_title, v.added_at FROM virtual_videos v "
        f"JOIN virtual_playlists p ON p.id = v.playlist_id WHERE p.title = '{HISTORY}'")}


def test_cli_imports_history_rows_and_watch_events(monkeypatch, tmp_path):
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("YANGER_CACHE_DIR", str(cache_dir))
    z = _zip(tmp_path / "t.zip", {f"{YT}/history/watch-history.html": FIXTURE})

    result = CliRunner().invoke(cli, ["takeout", str(z)])

    assert result.exit_code == 0, result.output
    rows = _history_rows(cache_dir)
    assert rows[VID_A] == ("Title & A", "Chan A", A_LATEST.isoformat())
    assert len(rows) == 5
    assert _rows(cache_dir / "cache.db", "SELECT COUNT(*) FROM watch_events") == [(5,)]
    assert "no_video_id=1" in result.output
    assert "unparsed_time=1" in result.output
    assert "5 new" in result.output
    assert "6 watches" in result.output


def test_cli_merge_reimport_backfills_and_does_not_duplicate_events(monkeypatch, tmp_path):
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("YANGER_CACHE_DIR", str(cache_dir))
    legacy = PersistentCache(cache_dir=cache_dir, auto_cleanup=False)
    legacy.import_virtual_playlist(HISTORY, [
        {"video_id": v, "title": None, "channel": None, "added_at": None}
        for v in (VID_A, VID_AD, VID_R, VID_M, VID_T)])
    z = _zip(tmp_path / "t.zip", {f"{YT}/history/watch-history.html": FIXTURE})

    first = CliRunner().invoke(cli, ["takeout", str(z)])
    assert first.exit_code == 0, first.output
    assert _history_rows(cache_dir)[VID_A] == ("Title & A", "Chan A", A_LATEST.isoformat())

    again = CliRunner().invoke(cli, ["takeout", str(z)])
    assert again.exit_code == 0, again.output
    assert "0 new" in again.output
    assert _rows(cache_dir / "cache.db", "SELECT COUNT(*) FROM watch_events") == [(5,)]

    replaced = CliRunner().invoke(cli, ["takeout", "--replace", str(z)])
    assert replaced.exit_code == 0, replaced.output
    assert _rows(cache_dir / "cache.db", "SELECT COUNT(*) FROM watch_events") == [(5,)]


# ----- review fixes -------------------------------------------------------------------

def _cell(body):
    """One synthetic record in the real Takeout markup."""
    return ('<div class="outer-cell mdl-cell"><div class="mdl-grid">'
            f'<div class="content-cell mdl-cell mdl-typography--body-1">{body}</div>'
            '</div></div>')


def _watch(video_id, stamp):
    return _cell(f'Watched\xa0<a href="https://www.youtube.com/watch?v={video_id}">T</a>'
                 f'<br>{stamp}')


def test_winter_rows_use_the_fixed_offset_of_their_label():
    # A real export stamps every row with the export-time label ("EDT" in winter too), as
    # a fixed offset, not New York local time (see the note above _HTML_ZONE_OFFSETS).
    _, [e] = _events(_watch(VID_A, 'Dec 14, 2022, 3:26:26\u202fPM EDT'))
    assert e.added_at == datetime(2022, 12, 14, 19, 26, 26, tzinfo=timezone.utc)


def test_watched_row_without_a_watch_link_is_counted():
    p, events = _events(_cell('Watched\xa0<a href="https://tv.youtube.com/watch/abc">T</a>'
                              '<br>Dec 14, 2022, 3:26:26\u202fPM EDT')
                        + _cell('Viewed\xa0<a href="https://www.youtube.com/post/x">P</a>'
                                '<br>Dec 14, 2022, 3:00:00\u202fPM EDT'))
    assert events == []
    assert p.history_skipped == {"no_video_id": 1}      # the "Viewed" post stays uncounted


def test_json_record_with_a_bad_watch_id_is_counted():
    p = TakeoutParser()
    records = [{"title": "Watched x", "titleUrl": "https://www.youtube.com/watch?v=",
                "time": "2025-08-13T23:50:23Z"},
               {"title": "Searched for x", "titleUrl": "https://www.youtube.com/results?q=x",
                "time": "2025-08-13T23:50:23Z"}]
    assert p._parse_watch_history_json_events_content(json.dumps(records)) == []
    assert p.history_skipped == {"no_video_id": 1}      # the search stays uncounted


def test_history_row_falls_back_to_the_newest_parseable_watch():
    p = TakeoutParser()
    content = (_watch(VID_A, 'Aug 13, 2025, 7:50:23\u202fPM CEST')
               + _watch(VID_A, 'Aug 12, 2025, 7:50:23\u202fPM EDT'))
    hist = p._history_playlist(p._parse_watch_history_events_content(content))
    assert [v.added_at for v in hist.videos] == [datetime(2025, 8, 12, 23, 50, 23, tzinfo=timezone.utc)]
    assert p.history_skipped == {"unparsed_time": 1}


def test_add_watch_events_counts_in_batch_key_collisions(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path, auto_cleanup=False)
    _, events = _events()
    twice = _event_dicts(events[:1]) * 2
    assert cache.add_watch_events(twice) == {
        "new": 1, "existing": 0, "duplicate_in_batch": 1, "no_watched_at": 0}
    assert cache.add_watch_events(twice) == {
        "new": 0, "existing": 1, "duplicate_in_batch": 1, "no_watched_at": 0}


def test_cli_reports_a_repeated_row_as_a_duplicate_not_as_stored(monkeypatch, tmp_path):
    monkeypatch.setenv("YANGER_CACHE_DIR", str(tmp_path / "cache"))
    row = _watch(VID_A, 'Aug 13, 2025, 7:50:23\u202fPM EDT')
    z = _zip(tmp_path / "t.zip", {f"{YT}/history/watch-history.html": row + row})
    result = CliRunner().invoke(cli, ["takeout", str(z)])
    assert result.exit_code == 0, result.output
    assert "1 new, 0 already stored" in result.output
    assert "1 repeated" in result.output


def test_cli_stores_json_history_as_watch_events(monkeypatch, tmp_path):
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("YANGER_CACHE_DIR", str(cache_dir))
    records = [
        {"title": "Watched Title & A", "titleUrl": f"https://www.youtube.com/watch?v={VID_A}",
         "subtitles": [{"name": "Chan A", "url": f"https://www.youtube.com/channel/{CH_A}"}],
         "time": "2025-08-13T23:50:23.456Z"},
        {"title": "Watched Title & A", "titleUrl": f"https://www.youtube.com/watch?v={VID_A}",
         "time": "2025-01-05T14:00:00Z"},
    ]
    z = _zip(tmp_path / "t.zip", {f"{YT}/history/watch-history.json": json.dumps(records)})

    result = CliRunner().invoke(cli, ["takeout", str(z)])

    assert result.exit_code == 0, result.output
    assert _rows(cache_dir / "cache.db",
                 "SELECT video_id, watched_at, title, channel_title, channel_id FROM watch_events "
                 "ORDER BY watched_at DESC") == [
        (VID_A, "2025-08-13T23:50:23+00:00", "Title & A", "Chan A", CH_A),
        (VID_A, "2025-01-05T14:00:00+00:00", "Title & A", None, None)]
    assert _history_rows(cache_dir)[VID_A] == (
        "Title & A", "Chan A", "2025-08-13T23:50:23.456000+00:00")


def test_cli_fails_when_history_rows_are_unrecognized(monkeypatch, tmp_path):
    monkeypatch.setenv("YANGER_CACHE_DIR", str(tmp_path / "cache"))
    drifted = FIXTURE.replace("mdl-typography--body-1", "mdl-typography--body-2")
    csv = "Video ID,Playlist Video Creation Timestamp\nvidW0000009,2025-08-13T23:50:23+00:00\n"
    z = _zip(tmp_path / "t.zip", {f"{YT}/history/watch-history.html": drifted,
                                  f"{YT}/playlists/Watch later-videos.csv": csv})
    result = CliRunner().invoke(cli, ["takeout", str(z)])
    assert result.exit_code != 0, result.output
    assert "unrecognized_row=7" in result.output

    only_history = _zip(tmp_path / "h.zip", {f"{YT}/history/watch-history.html": drifted})
    result = CliRunner().invoke(cli, ["takeout", str(only_history)])
    assert result.exit_code != 0, result.output
    assert "unrecognized_row=7" in result.output
