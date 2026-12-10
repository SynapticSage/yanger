"""Roadmap 4.10: a self-describing, rebuildable transcript data set.

The nightly job (scripts/daily-transcripts/run.sh) exports each SUCCESS transcript to
data/transcripts/<id>.json|.txt and now also writes data/manifest.jsonl: one JSON line per
video (video_id, title, channel, watched_at list, transcript_sha256, language,
auto_generated, fetched_at, source). `yanger import-transcripts <dir>` rebuilds transcript
rows (and their full-text index) in a cache from those files, and refuses to replace a
differing row without --overwrite. Every test uses a temp cache and synthetic ids/titles;
no network (the fetcher is a fake).
"""

import hashlib
import importlib.util
import json
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from yanger.cache import PersistentCache
from yanger.cli import cli
from yanger.core.transcript_fetcher import (
    TranscriptData, TranscriptFetcher, TranscriptSegment, fetch_and_cache_transcript,
)

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts" / "daily-transcripts"
VID_A, VID_B, VID_E, VID_N, VID_X = (
    "mfvidA00001", "mfvidB00002", "mfvidE00005", "mfvidN00006", "mfvidX00007")
KEYS = ["video_id", "title", "channel", "watched_at", "transcript_sha256", "language",
        "auto_generated", "fetched_at", "source"]


def _load_export_new():
    # The directory name has a hyphen, so it cannot be imported as a package.
    spec = importlib.util.spec_from_file_location("export_new", SCRIPTS / "export_new.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


export_new = _load_export_new()


def _store(cache, video_id, texts, language="en", auto_generated=True):
    """Fetch-and-cache a transcript through the real write path (fake fetcher)."""
    data = TranscriptData(
        video_id=video_id, language=language, auto_generated=auto_generated,
        fetched_at="2026-01-01T00:00:00Z",
        segments=[TranscriptSegment(start=i * 10.0 + 0.5, duration=10.0, text=t)
                  for i, t in enumerate(texts)],
    )
    fetcher = SimpleNamespace(fetch_transcript=lambda vid: (data, "SUCCESS"))
    fetch_and_cache_transcript(fetcher, cache, video_id)
    return data


def _raw(cache, video_id, transcript_json, status="SUCCESS"):
    cache.cache_transcript(video_id=video_id, transcript_text=None,
                           transcript_json=transcript_json, language="en",
                           auto_generated=True, fetch_status=status)


def _event(video_id, watched_at, title=None, channel=None, is_ad=False):
    return {"video_id": video_id, "watched_at": watched_at, "title": title,
            "channel_title": channel, "channel_id": None, "is_ad": is_ad}


def _sql(cache, sql, params=()):
    with sqlite3.connect(cache.db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
    return rows


def _add_playlist_video(cache, video_id, title, channel):
    _sql(cache, "INSERT OR IGNORE INTO playlists (id, title) VALUES ('PLsynth', 'Synthetic')")
    _sql(cache, "INSERT INTO videos (id, playlist_id, playlist_item_id, title, channel_title)"
                " VALUES (?, 'PLsynth', ?, ?, ?)", (video_id, "item-" + video_id, title, channel))


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def cache(tmp_path):
    return PersistentCache(cache_dir=tmp_path / "src", auto_cleanup=False)


@pytest.fixture
def source(cache):
    """A cache with two SUCCESS transcripts (A, B), plus their titles and watches."""
    _store(cache, VID_A, ["alpha intro", "the zebra segment", "alpha outro"])
    _store(cache, VID_B, ["bravo only segment"], language="de", auto_generated=False)
    cache.add_watch_events([
        _event(VID_A, "2025-03-01T10:00:00+00:00", "Synthetic A", "Channel A"),
        _event(VID_A, "2025-01-01T10:00:00+00:00", "Synthetic A", "Channel A"),
        _event(VID_A, "2025-02-01T10:00:00+00:00", "Ad shown", "Ad channel", is_ad=True),
    ])
    cache.import_virtual_playlist("Synthetic list", [
        {"video_id": VID_B, "title": "Synthetic B", "channel": "Channel B"}])
    return cache


def _export(cache, data_dir):
    return export_new.main(cache.db_path, data_dir / "transcripts", data_dir / "manifest.jsonl")


def _manifest(data_dir):
    return [json.loads(line) for line in
            (data_dir / "manifest.jsonl").read_text(encoding="utf-8").splitlines()]


def _import(target_dir, data_dir, *args):
    runner = CliRunner()
    return runner.invoke(cli, ["import-transcripts", str(data_dir), *args],
                         env={"YANGER_CACHE_DIR": str(target_dir)})


# ----- manifest rows ----------------------------------------------------------------

def test_manifest_rows_fields(source):
    cache = source
    _raw(cache, VID_N, None, status="NOT_AVAILABLE")
    _raw(cache, VID_X, None)                       # SUCCESS without JSON: legacy, counted
    _store(cache, VID_E, ["echo segment"])
    _add_playlist_video(cache, VID_E, "Untitled", "Unknown")   # models.py placeholders

    rows, counts = cache.transcript_manifest_rows()

    assert [r["video_id"] for r in rows] == sorted([VID_A, VID_B, VID_E])
    assert all(list(r) == KEYS for r in rows)
    by_id = {r["video_id"]: r for r in rows}
    a, b, e = by_id[VID_A], by_id[VID_B], by_id[VID_E]
    assert a["transcript_sha256"] == _sha(cache.get_transcript(VID_A)["transcript_json"])
    assert a["watched_at"] == ["2025-01-01T10:00:00+00:00", "2025-03-01T10:00:00+00:00"]
    assert (a["title"], a["channel"]) == ("Synthetic A", "Channel A")
    assert (b["title"], b["channel"]) == ("Synthetic B", "Channel B")
    assert b["watched_at"] == []
    assert (b["language"], b["auto_generated"]) == ("de", False)
    assert (e["title"], e["channel"]) == (None, None)
    assert all(r["source"] is None for r in rows)
    assert a["fetched_at"] == cache.get_transcript(VID_A)["fetched_at"]
    assert counts == {"rows": 3, "no_json": 1, "bad_json": 0}


def test_manifest_title_is_stable_when_playlist_cache_expires(source):
    # The `videos` table is a 7-day TTL cache; a title from watch history must win so the
    # manifest line does not churn when a playlist is refreshed or expires.
    _add_playlist_video(source, VID_A, "Playlist title A", "Playlist channel A")
    before = {r["video_id"]: r for r in source.transcript_manifest_rows()[0]}[VID_A]
    _sql(source, "DELETE FROM playlists")
    _sql(source, "DELETE FROM videos")
    after = {r["video_id"]: r for r in source.transcript_manifest_rows()[0]}[VID_A]
    assert before == after
    assert before["title"] == "Synthetic A"


# ----- export_new.py ----------------------------------------------------------------

def test_export_new_writes_manifest_and_files(source, tmp_path, capsys):
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    rows = _manifest(data_dir)
    assert [r["video_id"] for r in rows] == [VID_A, VID_B]
    for r in rows:
        body = (data_dir / "transcripts" / f"{r['video_id']}.json").read_bytes()
        assert hashlib.sha256(body).hexdigest() == r["transcript_sha256"]
    first = (data_dir / "manifest.jsonl").read_bytes()
    assert first.endswith(b"\n")
    capsys.readouterr()

    assert _export(source, data_dir) == 0
    assert (data_dir / "manifest.jsonl").read_bytes() == first
    assert "exported 0 new transcripts" in capsys.readouterr().out


def test_export_new_rewrites_stale_file(source, tmp_path, capsys):
    # Roadmap 4.13 (was: fail loudly and leave it); more cases in test_export_new_rewrite.py.
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    stale = data_dir / "transcripts" / f"{VID_A}.json"
    stale.write_text('{"tampered": true}', encoding="utf-8")
    capsys.readouterr()

    assert _export(source, data_dir) == 0
    out = capsys.readouterr().out
    assert f"rewrote {VID_A}" in out and "rewrote 1 stale" in out
    assert hashlib.sha256(stale.read_bytes()).hexdigest() == _manifest(data_dir)[0]["transcript_sha256"]


def test_export_new_warns_on_legacy_rows(source, tmp_path, capsys):
    _raw(source, VID_X, None)
    _raw(source, VID_E, '{"not": "a transcript"}')
    data_dir = tmp_path / "data"

    assert _export(source, data_dir) == 0            # warnings, not failures
    err = capsys.readouterr().err
    assert "1 no_json" in err and "1 bad_json" in err


def test_export_new_fails_on_stray_unlisted_file(source, tmp_path, capsys):
    data_dir = tmp_path / "data"
    (data_dir / "transcripts").mkdir(parents=True)
    (data_dir / "transcripts" / "strayvid000.json").write_text("{}", encoding="utf-8")

    assert _export(source, data_dir) == 1
    err = capsys.readouterr().err
    assert "unlisted strayvid000" in err and "1 unlisted" in err
    assert not (data_dir / "manifest.jsonl").exists()


# ----- import-transcripts -----------------------------------------------------------

def test_import_roundtrip_into_empty_cache(source, tmp_path):
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    target = tmp_path / "target"

    result = _import(target, data_dir)

    assert result.exit_code == 0, result.output
    assert "imported 2" in result.output
    rebuilt = PersistentCache(cache_dir=target, auto_cleanup=False)
    for vid in (VID_A, VID_B):
        old, new = source.get_transcript(vid), rebuilt.get_transcript(vid)
        for key in ("transcript_json", "language", "auto_generated", "fetched_at",
                    "fetch_status"):
            assert new[key] == old[key], key
        assert (TranscriptFetcher.decompress_transcript(new["transcript_text"])
                == TranscriptFetcher.decompress_transcript(old["transcript_text"]))
    found = rebuilt.search_transcript_segments("zebra")
    assert [(h["video_id"], h["start"]) for h in found["hits"]] == [(VID_A, 10.5)]
    assert found["indexed_now"] == 0                 # the import wrote the index itself


def test_import_idempotent(source, tmp_path):
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    target = tmp_path / "target"
    assert _import(target, data_dir).exit_code == 0

    again = _import(target, data_dir)

    assert again.exit_code == 0, again.output
    assert "imported 0" in again.output and "unchanged 2" in again.output


def test_import_refuses_differing_row_then_overwrite(source, tmp_path):
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    target_dir = tmp_path / "target"
    target = PersistentCache(cache_dir=target_dir, auto_cleanup=False)
    _store(target, VID_A, ["an older walrus transcript"])
    _raw(target, VID_B, None, status="NOT_AVAILABLE")
    old_a = target.get_transcript(VID_A)

    refused = _import(target_dir, data_dir)

    assert refused.exit_code == 1
    assert f"conflict {VID_A}" in refused.output and f"conflict {VID_B}" in refused.output
    assert "--overwrite" in refused.output
    assert target.get_transcript(VID_A) == old_a
    assert target.get_transcript_status(VID_B) == "NOT_AVAILABLE"

    replaced = _import(target_dir, data_dir, "--overwrite")

    assert replaced.exit_code == 0, replaced.output
    assert "overwritten 2" in replaced.output
    for vid in (VID_A, VID_B):
        assert (target.get_transcript(vid)["transcript_json"]
                == source.get_transcript(vid)["transcript_json"])
    assert target.search_transcript_segments("walrus")["hits"] == []
    hits = target.search_transcript_segments("alpha")["hits"]
    assert sorted(h["start"] for h in hits) == [0.5, 20.5]       # no duplicate segments


def test_import_replaces_transient_error_row_without_flag(source, tmp_path):
    # should_refetch() treats ERROR / IP_BLOCKED rows as placeholders, so does the import.
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    target_dir = tmp_path / "target"
    target = PersistentCache(cache_dir=target_dir, auto_cleanup=False)
    _raw(target, VID_A, None, status="ERROR")

    result = _import(target_dir, data_dir)

    assert result.exit_code == 0, result.output
    assert target.get_transcript_status(VID_A) == "SUCCESS"
    assert "imported 2" in result.output and "conflict 0" in result.output


def test_import_surfaces_bad_inputs(source, tmp_path):
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    lines = (data_dir / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
    gone = dict(json.loads(lines[0]), video_id="mfvidGONE01")
    lines += [json.dumps(gone), "{not json", json.dumps({"video_id": "mfvidNOKEY1"})]
    (data_dir / "manifest.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (data_dir / "transcripts" / f"{VID_B}.json").write_text("{}", encoding="utf-8")
    (data_dir / "transcripts" / "strayvid000.json").write_text("{}", encoding="utf-8")
    target = tmp_path / "target"

    result = _import(target, data_dir)

    assert result.exit_code == 1
    out = result.output
    for expected in ("missing_file mfvidGONE01", f"hash_mismatch {VID_B}",
                     "bad_manifest_line line 4", "bad_manifest_line line 5",
                     "unlisted strayvid000", "imported 1", "missing_file 1",
                     "hash_mismatch 1", "bad_manifest_line 2", "unlisted 1"):
        assert expected in out, expected
    rebuilt = PersistentCache(cache_dir=target, auto_cleanup=False)
    assert rebuilt.get_transcript_status(VID_A) == "SUCCESS"      # the valid row still lands
    assert rebuilt.get_transcript_status(VID_B) is None


def test_import_keeps_bad_json_row_faithfully_and_counts_it(cache, tmp_path):
    # A legacy SUCCESS row whose JSON is not a transcript is in the manifest; the import
    # rebuilds it as it was (counted, FTS state 'bad_json') rather than rejecting the set.
    _raw(cache, VID_E, '{"not": "a transcript"}')
    data_dir = tmp_path / "data"
    assert _export(cache, data_dir) == 0
    target = tmp_path / "target"

    result = _import(target, data_dir)

    assert result.exit_code == 0, result.output
    assert f"bad_json {VID_E}" in result.output and "bad_json 1" in result.output
    rebuilt = PersistentCache(cache_dir=target, auto_cleanup=False)
    assert rebuilt.get_transcript(VID_E)["transcript_json"] == '{"not": "a transcript"}'
    assert rebuilt.search_transcript_segments("anything")["errors"] == {"bad_json": 1}


def test_import_missing_manifest_exits_1(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    result = _import(tmp_path / "target", data_dir)
    assert result.exit_code == 1
    assert "manifest.jsonl" in result.output


# ----- run.sh stays additive ----------------------------------------------------------

def test_run_sh_keeps_hard_link_check_and_cache_commit():
    run_sh = SCRIPTS / "run.sh"
    subprocess.run(["bash", "-n", str(run_sh)], check=True)
    text = run_sh.read_text(encoding="utf-8")
    assert '[ data/cache.db -ef "$CACHE_DB" ]' in text
    assert "oxen add data .oxenignore" in text
    assert '"$CACHE_DB" "$REPO/data/transcripts" "$REPO/data/manifest.jsonl"' in text


# ----- review fixes ------------------------------------------------------------------

def _append_lines(data_dir, *rows):
    path = data_dir / "manifest.jsonl"
    path.write_text(path.read_text(encoding="utf-8")
                    + "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_import_counts_wrong_typed_and_path_like_rows_as_bad_lines(source, tmp_path):
    # Findings 0, 2, 8: a parseable line with a wrong-typed field, or a video_id that is
    # not an id (a path), is a bad_manifest_line; it must neither abort the import nor
    # read a file outside DATA_DIR/transcripts.
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    good = _manifest(data_dir)[0]
    outside = tmp_path / "outside.json"
    outside.write_bytes((data_dir / "transcripts" / f"{good['video_id']}.json").read_bytes())
    _append_lines(
        data_dir,
        dict(good, video_id=["x"]),
        dict(good, video_id="../../outside"),
        dict(good, video_id=str(outside.with_suffix(""))),
        dict(good, video_id="mfvidT00008", fetched_at={"a": 1}),
        dict(good, video_id="mfvidT00009", language=7),
        dict(good, video_id="mfvidT00010", auto_generated="false"),
        dict(good, video_id="mfvidT00011", transcript_sha256=None),
    )
    target = tmp_path / "target"

    result = _import(target, data_dir)

    assert result.exit_code == 1, result.output
    assert "imported 2" in result.output and "bad_manifest_line 7" in result.output
    ids = [r[0] for r in _sql(PersistentCache(cache_dir=target, auto_cleanup=False),
                              "SELECT video_id FROM video_transcripts")]
    assert sorted(ids) == [VID_A, VID_B]


def test_import_counts_non_utf8_file_and_continues(source, tmp_path):
    # Finding 1: a file whose hash matches but is not UTF-8 is counted, not a crash.
    _store(source, VID_E, ["echo segment"])
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    body = b"\xff\xfe not utf8"
    (data_dir / "transcripts" / f"{VID_B}.json").write_bytes(body)
    rows = _manifest(data_dir)
    for r in rows:
        if r["video_id"] == VID_B:
            r["transcript_sha256"] = hashlib.sha256(body).hexdigest()
    (data_dir / "manifest.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    target = tmp_path / "target"

    result = _import(target, data_dir)

    assert result.exit_code == 1, result.output
    assert f"bad_encoding {VID_B}" in result.output and "imported 2" in result.output
    rebuilt = PersistentCache(cache_dir=target, auto_cleanup=False)
    assert rebuilt.get_transcript_status(VID_E) == "SUCCESS"      # the row after it landed


def test_empty_json_success_row_is_no_json_not_a_missing_file(source, tmp_path):
    # Findings 3, 10: transcript_json '' gets no <id>.json from export_transcript, so the
    # manifest must not list it (or every nightly run fails with missing_file).
    _raw(source, VID_E, "")
    assert source.transcript_manifest_rows()[1]["no_json"] == 1
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    assert _export(source, data_dir) == 0
    assert VID_E not in [r["video_id"] for r in _manifest(data_dir)]


def test_export_failure_keeps_previous_manifest(source, tmp_path, capsys):
    # Finding 6: a run that fails its file check must not leave a manifest whose sha256
    # contradicts the file on disk (a re-fetch changed the cache row after export).
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    before = (data_dir / "manifest.jsonl").read_bytes()
    _store(source, VID_A, ["a re-fetched transcript"])
    _store(source, VID_E, ["a new transcript"])
    (data_dir / "transcripts" / "strayvid000.json").write_text("{}", encoding="utf-8")

    assert _export(source, data_dir) == 1          # the stray fails it (4.13 rewrites stale)
    err = capsys.readouterr().err
    assert "unlisted strayvid000" in err
    assert f"stale_file {VID_A}" in err and "not rewritten" in err
    assert (data_dir / "manifest.jsonl").read_bytes() == before
    assert not (data_dir / "manifest.jsonl.tmp").exists()
    for r in _manifest(data_dir):
        body = (data_dir / "transcripts" / f"{r['video_id']}.json").read_bytes()
        assert hashlib.sha256(body).hexdigest() == r["transcript_sha256"]


def test_export_fails_on_unlisted_file_and_keeps_manifest(source, tmp_path, capsys):
    # Finding 7: a cache that lost rows (e.g. recreated) must not shrink the manifest.
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    before = (data_dir / "manifest.jsonl").read_bytes()
    _sql(source, "DELETE FROM video_transcripts WHERE video_id = ?", (VID_B,))

    assert _export(source, data_dir) == 1
    err = capsys.readouterr().err
    assert f"unlisted {VID_B}" in err and "1 unlisted" in err
    assert (data_dir / "manifest.jsonl").read_bytes() == before


def test_import_unlisted_file_exits_1(source, tmp_path):
    # Finding 7: an unlisted file means the data set was not fully rebuilt.
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    (data_dir / "manifest.jsonl").write_text("", encoding="utf-8")

    result = _import(tmp_path / "target", data_dir)

    assert result.exit_code == 1, result.output
    assert "imported 0" in result.output and "unlisted 2" in result.output


def test_import_keeps_text_of_bad_json_row(cache, tmp_path):
    # Finding 9: a legacy bad_json row with text keeps its text (from <id>.txt).
    cache.cache_transcript(video_id=VID_E,
                           transcript_text=TranscriptFetcher.compress_transcript("kept text"),
                           transcript_json='{"not": "a transcript"}', language="en",
                           auto_generated=True, fetch_status="SUCCESS")
    data_dir = tmp_path / "data"
    assert _export(cache, data_dir) == 0
    target = tmp_path / "target"

    assert _import(target, data_dir).exit_code == 0
    rebuilt = PersistentCache(cache_dir=target, auto_cleanup=False)
    text = rebuilt.get_transcript(VID_E)["transcript_text"]
    assert text is not None and TranscriptFetcher.decompress_transcript(text) == "kept text"
    assert "unchanged 1" in _import(target, data_dir).output


def test_import_same_json_other_fetched_at_or_text_is_not_unchanged(source, tmp_path):
    # Finding 9: the unchanged check compares fetched_at and transcript_text too.
    data_dir = tmp_path / "data"
    assert _export(source, data_dir) == 0
    target_dir = tmp_path / "target"
    assert _import(target_dir, data_dir).exit_code == 0
    target = PersistentCache(cache_dir=target_dir, auto_cleanup=False)
    _sql(target, "UPDATE video_transcripts SET fetched_at = '1999-01-01' WHERE video_id = ?",
         (VID_A,))
    _sql(target, "UPDATE video_transcripts SET transcript_text = NULL WHERE video_id = ?",
         (VID_B,))

    result = _import(target_dir, data_dir)

    assert result.exit_code == 1
    assert f"conflict {VID_A}" in result.output and f"conflict {VID_B}" in result.output
    assert _import(target_dir, data_dir, "--overwrite").exit_code == 0
    assert target.get_transcript(VID_A)["fetched_at"] == source.get_transcript(VID_A)["fetched_at"]
