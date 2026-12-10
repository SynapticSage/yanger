"""Roadmap 4.12: record which path fetched each cached transcript.

TranscriptFetcher.fetch_transcript tries youtube-transcript-api ('api') first, then the
yt-dlp fallback ('yt-dlp'). The winning path travels on TranscriptData.source (not in
to_dict, so the JSON and its sha256 are unchanged), is stored in video_transcripts.source
(cache migration 5; NULL = not recorded), and is written to data/manifest.jsonl rows and
read back by `yanger import-transcripts`. All data is invented; no network.
"""

import importlib.util
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from yanger import cache as cache_mod
from yanger.cache import PersistentCache
from yanger.cli import cli
from yanger.core import transcript_fetcher as tf
from yanger.core.transcript_fetcher import (
    TranscriptData, TranscriptFetcher, TranscriptSegment, fetch_and_cache_transcript,
)

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts" / "daily-transcripts"
VID_API, VID_YT, VID_OLD, VID_OLD2, VID_NA = (
    "srcApi00001", "srcYtd00002", "srcOld00003", "srcOld00004", "srcNav00005")


def _load_export_new():
    # The directory name has a hyphen, so it cannot be imported as a package.
    spec = importlib.util.spec_from_file_location("export_new", SCRIPTS / "export_new.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


export_new = _load_export_new()


def _data(video_id, text="invented caption", source=None):
    return TranscriptData(video_id=video_id, language="en", auto_generated=True,
                          segments=[TranscriptSegment(0.5, 2.0, text)],
                          fetched_at="2026-01-01T00:00:00Z", source=source)


def _store(cache, video_id, source, status="SUCCESS"):
    data = _data(video_id, f"caption of {video_id}", source) if status == "SUCCESS" else None
    fetcher = SimpleNamespace(fetch_transcript=lambda vid: (data, status))
    return fetch_and_cache_transcript(fetcher, cache, video_id)


def _sql(db_path, sql, params=()):
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
    return rows


def _sources(cache):
    rows, _ = cache.transcript_manifest_rows()
    return {r["video_id"]: r["source"] for r in rows}


def _export(cache, data_dir):
    return export_new.main(cache.db_path, data_dir / "transcripts",
                           data_dir / "manifest.jsonl")


def _import(target_dir, data_dir, *args):
    return CliRunner().invoke(cli, ["import-transcripts", str(data_dir), *args],
                              env={"YANGER_CACHE_DIR": str(target_dir)})


@pytest.fixture
def cache(tmp_path):
    return PersistentCache(cache_dir=tmp_path / "src", auto_cleanup=False)


# ----- the fetcher marks the path that won -------------------------------------------

def test_api_success_marks_source_api(monkeypatch):
    fetcher = TranscriptFetcher()
    fetcher.ytdlp_path = "/usr/bin/yt-dlp"
    monkeypatch.setattr(fetcher, "_fetch_via_api", lambda vid: (_data(vid), "SUCCESS"))
    monkeypatch.setattr(tf, "fetch_via_ytdlp", lambda *a: pytest.fail("must not run"))

    result, status = fetcher.fetch_transcript("v")

    assert (status, result.source) == ("SUCCESS", "api")


@pytest.mark.parametrize("api_status", ["ERROR: x", "NOT_AVAILABLE", "IP_BLOCKED"])
def test_ytdlp_rescue_marks_source_ytdlp(monkeypatch, api_status):
    fetcher = TranscriptFetcher()
    fetcher.ytdlp_path = "/usr/bin/yt-dlp"
    monkeypatch.setattr(fetcher, "_fetch_via_api", lambda vid: (None, api_status))
    monkeypatch.setattr(tf, "fetch_via_ytdlp", lambda vid, path: (_data(vid), "SUCCESS"))

    result, status = fetcher.fetch_transcript("v")

    assert (status, result.source) == ("SUCCESS", "yt-dlp")


def test_source_not_in_transcript_json():
    plain = TranscriptFetcher.format_as_json(_data("v"))
    marked = TranscriptFetcher.format_as_json(_data("v", source="yt-dlp"))
    assert plain == marked
    assert "source" not in json.loads(marked)


# ----- the cache stores it and the manifest writes it --------------------------------

def test_fetch_and_cache_records_source_and_manifest_writes_it(cache):
    _store(cache, VID_API, "api")
    _store(cache, VID_YT, "yt-dlp")
    _store(cache, VID_NA, None, status="NOT_AVAILABLE")

    assert cache.get_transcript(VID_API)["source"] == "api"
    assert cache.get_transcript(VID_YT)["source"] == "yt-dlp"
    assert _sources(cache) == {VID_API: "api", VID_YT: "yt-dlp"}
    assert _sql(cache.db_path, "SELECT fetch_status, source FROM video_transcripts "
                               "WHERE video_id = ?", (VID_NA,)) == [("NOT_AVAILABLE", None)]


def test_v4_db_migrates_in_place_old_rows_stay_null(tmp_path, monkeypatch):
    # Build the db the previous code built: the base schema plus migrations 1-4 only.
    with monkeypatch.context() as m:
        m.setattr(cache_mod, "_MIGRATIONS", cache_mod._MIGRATIONS[:4])
        m.setattr(PersistentCache, "SCHEMA_VERSION", 4)
        v4 = PersistentCache(cache_dir=tmp_path / "src", auto_cleanup=False)
    assert _sql(v4.db_path, "PRAGMA user_version") == [(4,)]
    assert "source" not in {r[1] for r in
                            _sql(v4.db_path, "PRAGMA table_info(video_transcripts)")}
    with sqlite3.connect(v4.db_path) as conn:   # rows as the v4 code wrote them
        for vid, lang in ((VID_OLD, "en"), (VID_OLD2, "de")):
            conn.execute(
                "INSERT INTO video_transcripts (video_id, transcript_text, transcript_json, "
                "language, fetched_at, auto_generated, fetch_status) "
                "VALUES (?, NULL, ?, ?, '2025-05-05T05:05:05', 0, 'SUCCESS')",
                (vid, TranscriptFetcher.format_as_json(_data(vid)), lang))
        conn.commit()
    old_cols = _sql(v4.db_path, "SELECT video_id, transcript_json, language, fetched_at, "
                                "auto_generated, fetch_status FROM video_transcripts "
                                "ORDER BY video_id")

    reopened = PersistentCache(cache_dir=tmp_path / "src", auto_cleanup=False)

    cols = {r[1] for r in _sql(reopened.db_path, "PRAGMA table_info(video_transcripts)")}
    assert "source" in cols
    version = _sql(reopened.db_path, "PRAGMA user_version")[0][0]
    assert version == PersistentCache.SCHEMA_VERSION
    assert _sql(reopened.db_path, "SELECT video_id, transcript_json, language, fetched_at, "
                                  "auto_generated, fetch_status FROM video_transcripts "
                                  "ORDER BY video_id") == old_cols
    assert _sources(reopened) == {VID_OLD: None, VID_OLD2: None}
    _store(reopened, VID_API, "api")
    assert _sources(reopened)[VID_API] == "api"

    PersistentCache(cache_dir=tmp_path / "src", auto_cleanup=False)   # re-open: no-op
    assert _sql(reopened.db_path, "PRAGMA user_version")[0][0] == version
    with sqlite3.connect(reopened.db_path) as conn:
        cache_mod._migration_5_transcript_source(conn)   # column present: no error


# ----- import-transcripts carries it back in -----------------------------------------

def test_import_roundtrip_keeps_source(cache, tmp_path):
    _store(cache, VID_API, "api")
    _store(cache, VID_YT, "yt-dlp")
    _store(cache, VID_OLD, None)
    data_dir = tmp_path / "data"
    assert _export(cache, data_dir) == 0
    target_dir = tmp_path / "target"

    result = _import(target_dir, data_dir)

    assert result.exit_code == 0, result.output
    target = PersistentCache(cache_dir=target_dir, auto_cleanup=False)
    assert _sources(target) == {VID_API: "api", VID_YT: "yt-dlp", VID_OLD: None}
    again = tmp_path / "again"
    assert _export(target, again) == 0
    assert ((again / "manifest.jsonl").read_bytes()
            == (data_dir / "manifest.jsonl").read_bytes())
    assert "unchanged 3" in _import(target_dir, data_dir).output


def test_import_rejects_bad_source(cache, tmp_path):
    _store(cache, VID_API, "api")
    data_dir = tmp_path / "data"
    assert _export(cache, data_dir) == 0
    good = json.loads((data_dir / "manifest.jsonl").read_text(encoding="utf-8"))
    missing = {k: v for k, v in good.items() if k != "source"}
    bad = [dict(good, video_id="srcBad00006", source="bogus"),
           dict(good, video_id="srcBad00007", source=7),
           dict(missing, video_id="srcBad00008")]
    with (data_dir / "manifest.jsonl").open("a", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in bad))

    result = _import(tmp_path / "target", data_dir)

    assert result.exit_code == 1, result.output
    assert "imported 1" in result.output and "bad_manifest_line 3" in result.output
    target = PersistentCache(cache_dir=tmp_path / "target", auto_cleanup=False)
    assert _sources(target) == {VID_API: "api"}


def test_import_differing_source_is_conflict(cache, tmp_path):
    _store(cache, VID_API, "api")
    data_dir = tmp_path / "data"
    assert _export(cache, data_dir) == 0
    target_dir = tmp_path / "target"
    assert _import(target_dir, data_dir).exit_code == 0
    target = PersistentCache(cache_dir=target_dir, auto_cleanup=False)
    _sql(target.db_path, "UPDATE video_transcripts SET source = NULL")

    refused = _import(target_dir, data_dir)

    assert refused.exit_code == 1, refused.output
    assert "conflict 1" in refused.output
    assert _sources(target) == {VID_API: None}

    replaced = _import(target_dir, data_dir, "--overwrite")

    assert replaced.exit_code == 0, replaced.output
    assert "overwritten 1" in replaced.output
    assert _sources(target) == {VID_API: "api"}


def test_import_null_source_does_not_conflict_with_recorded(cache, tmp_path):
    # A manifest row with source null ("not recorded") does not contradict a cache that
    # knows the source: it is unchanged, and --overwrite must not erase the recorded one.
    _store(cache, VID_API, "api")
    data_dir = tmp_path / "data"
    assert _export(cache, data_dir) == 0
    target_dir = tmp_path / "target"
    assert _import(target_dir, data_dir).exit_code == 0
    manifest = data_dir / "manifest.jsonl"
    row = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps(dict(row, source=None)) + "\n", encoding="utf-8")
    target = PersistentCache(cache_dir=target_dir, auto_cleanup=False)

    for args in ((), ("--overwrite",)):
        result = _import(target_dir, data_dir, *args)

        assert result.exit_code == 0, result.output
        assert "unchanged 1" in result.output, result.output
        assert _sources(target) == {VID_API: "api"}


# ----- export_new says how many rows have no recorded source -------------------------

def test_export_new_reports_unrecorded_sources(tmp_path, capsys):
    with_null = PersistentCache(cache_dir=tmp_path / "a", auto_cleanup=False)
    _store(with_null, VID_API, "api")
    _store(with_null, VID_OLD, None)
    assert _export(with_null, tmp_path / "out_a") == 0
    assert "(1 with no recorded source" in capsys.readouterr().out

    all_known = PersistentCache(cache_dir=tmp_path / "b", auto_cleanup=False)
    _store(all_known, VID_API, "api")
    assert _export(all_known, tmp_path / "out_b") == 0
    assert "no recorded source" not in capsys.readouterr().out
