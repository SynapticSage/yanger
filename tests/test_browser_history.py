"""history-add and the youtube.com/feed/history scrape reader (browser_history.py).

Invented data in tmp_path; conftest pins YANGER_CACHE_DIR to a temp folder per test.
"""
import json
from datetime import date

import pytest
from click.testing import CliRunner

from yanger.browser_history import HISTORY_PLAYLIST, resolve_day_label, scrape_to_videos
from yanger.cache import PersistentCache
from yanger.cli import cli

SAT = date(2026, 12, 12)   # a Saturday


@pytest.mark.parametrize("label, expected", [
    ("Today", SAT),
    ("Yesterday", date(2026, 12, 11)),
    ("Monday", date(2026, 12, 7)),
    ("Saturday", date(2026, 12, 5)),          # its own weekday is a week back, not today
    ("Dec 3", date(2026, 12, 3)),
    ("December 3", date(2026, 12, 3)),
    ("Dec 25", date(2025, 12, 25)),           # still ahead this year: last year's
    ("Mar 4, 2024", date(2024, 3, 4)),
    ("  today ", SAT),
])
def test_resolve_day_label(label, expected):
    assert resolve_day_label(label, SAT) == expected


@pytest.mark.parametrize("label", ["Hoy", "Last week", "Dec", "Foo 3"])
def test_resolve_day_label_rejects_unknown(label):
    with pytest.raises(ValueError, match="unrecognized history heading"):
        resolve_day_label(label, SAT)


def scrape(**extra):
    return {"scraped_at": "2026-12-12T21:00:00-05:00", "sections": [
        {"label": "Today", "videos": [
            {"video_id": "aaaaaaaaaaa", "title": "A", "channel": "Chan A"},
            {"video_id": "bbbbbbbbbbb", "title": "B", "channel": "Chan B"}]},
        {"label": "Dec 3", "videos": [
            {"video_id": "ccccccccccc", "title": "", "channel": ""},
            {"video_id": "aaaaaaaaaaa", "title": "A", "channel": "Chan A"}]},
    ], **extra}


def test_scrape_rows_keep_page_order_and_local_days():
    rows, counts = scrape_to_videos(scrape(shorts_skipped=2))
    assert [r["video_id"] for r in rows] == ["aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"]
    # Local midnight Dec 12 (UTC-5) is 05:00Z; the top video gets the most seconds.
    assert rows[0]["added_at"] == "2026-12-12T05:00:02+00:00"
    assert rows[1]["added_at"] == "2026-12-12T05:00:01+00:00"
    assert rows[2]["added_at"] == "2026-12-03T05:00:02+00:00"
    assert rows[2]["title"] is None and rows[2]["channel"] is None
    assert counts == {"repeated": 1, "shorts_skipped": 2}


def test_scrape_with_bad_heading_or_id_raises_whole():
    bad = scrape()
    bad["sections"][1]["label"] = "Hoy"
    bad["sections"][0]["videos"][1]["video_id"] = "short"
    with pytest.raises(ValueError) as e:
        scrape_to_videos(bad)
    assert "Hoy" in str(e.value) and "'short'" in str(e.value)


def test_scrape_without_offset_raises():
    with pytest.raises(ValueError, match="offset"):
        scrape_to_videos({**scrape(), "scraped_at": "2026-12-12T21:00:00"})


def history(cache):
    playlist = cache.get_virtual_playlist_by_name(HISTORY_PLAYLIST)
    return sorted(cache.get_virtual_videos(playlist["id"]), key=lambda v: v["position"])


def test_cli_adds_scrape_and_url_to_top_of_existing_history(tmp_path):
    cache = PersistentCache()
    # An older Takeout History: no dates, and one video the scrape will see again.
    cache.import_virtual_playlist(name=HISTORY_PLAYLIST, source="takeout",
                                  description="Watch History imported from Google Takeout",
                                  videos=[{"video_id": "zzzzzzzzzzz", "title": "Z"},
                                          {"video_id": "ccccccccccc", "title": "Old C"}])
    path = tmp_path / "scrape.json"
    path.write_text(json.dumps(scrape(shorts_skipped=3)))

    result = CliRunner().invoke(cli, ["history-add", "--from-json", str(path),
                                      "https://www.youtube.com/watch?v=drOg1MMECHI&t=5"])
    assert result.exit_code == 0, result.output
    assert "3 new, 1 already there" in result.output
    assert "3 Shorts" in result.output

    rows = history(cache)
    assert [r["video_id"] for r in rows] == [
        "drOg1MMECHI", "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "zzzzzzzzzzz"]
    assert rows[3]["title"] == "Old C"                 # a known title is kept
    assert rows[3]["added_at"] == "2026-12-03T05:00:02+00:00"
    playlist = cache.get_virtual_playlist_by_name(HISTORY_PLAYLIST)
    assert playlist["description"] == "Watch History imported from Google Takeout"
    assert PersistentCache()._connect().execute(
        "SELECT COUNT(*) FROM watch_events").fetchone()[0] == 0


def test_cli_bad_scrape_writes_nothing(tmp_path):
    bad = scrape()
    bad["sections"][0]["label"] = "Hoy"
    path = tmp_path / "scrape.json"
    path.write_text(json.dumps(bad))
    result = CliRunner().invoke(cli, ["history-add", "--from-json", str(path)])
    assert result.exit_code == 1
    assert "nothing written" in result.output
    assert PersistentCache().get_virtual_playlist_by_name(HISTORY_PLAYLIST) is None


def test_cli_rejects_bad_id_and_no_input():
    assert CliRunner().invoke(cli, ["history-add", "not-an-id"]).exit_code == 1
    assert CliRunner().invoke(cli, ["history-add"]).exit_code == 2
