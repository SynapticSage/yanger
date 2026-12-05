"""The TUI's transcript export (`g e`): it writes the files the export_txt / export_json
settings ask for, expands ~, and reports success or failure in an escaped toast."""
import json
from types import SimpleNamespace

from yanger.app import YouTubeRangerApp
from yanger.cache import PersistentCache
from yanger.core.transcript_fetcher import TranscriptFetcher

VID = "vidA"
TRANSCRIPT_JSON = json.dumps({
    "video_id": VID, "language": "en", "auto_generated": False,
    "fetched_at": "2026-01-01T00:00:00Z",
    "segments": [{"start": 0.0, "duration": 1.0, "text": "hello"}],
})


def _cache(tmp_path, text="hello", transcript_json=TRANSCRIPT_JSON):
    cache = PersistentCache(cache_dir=tmp_path / "cache", auto_cleanup=False)
    cache.cache_transcript(
        video_id=VID,
        transcript_text=TranscriptFetcher.compress_transcript(text) if text else None,
        transcript_json=transcript_json, language="en", auto_generated=False,
        fetch_status="SUCCESS")
    return cache


def _app(cache, export_directory, export_txt=True, export_json=True):
    notes = []
    app = SimpleNamespace(
        current_video=SimpleNamespace(id=VID, title="t"),
        _cache=cache,
        settings=SimpleNamespace(transcripts=SimpleNamespace(
            export_directory=str(export_directory), export_txt=export_txt,
            export_json=export_json)),
        notify=lambda msg, **kw: notes.append((msg, kw.get("severity"))),
    )
    return app, notes


async def test_both_formats_written_and_named(tmp_path):
    out = tmp_path / "out"
    app, notes = _app(_cache(tmp_path), out)
    await YouTubeRangerApp.export_transcript(app)
    assert sorted(p.name for p in out.iterdir()) == [f"{VID}.json", f"{VID}.txt"]
    msg, severity = notes[-1]
    assert f"{VID}.txt" in msg and f"{VID}.json" in msg and str(out) in msg
    assert severity not in ("error", "warning")


async def test_json_off_writes_only_txt(tmp_path):
    out = tmp_path / "out"
    app, notes = _app(_cache(tmp_path), out, export_json=False)
    await YouTubeRangerApp.export_transcript(app)
    assert sorted(p.name for p in out.iterdir()) == [f"{VID}.txt"]
    assert f"{VID}.json" not in notes[-1][0]


async def test_txt_off_writes_only_json(tmp_path):
    out = tmp_path / "out"
    app, notes = _app(_cache(tmp_path), out, export_txt=False)
    await YouTubeRangerApp.export_transcript(app)
    assert sorted(p.name for p in out.iterdir()) == [f"{VID}.json"]


async def test_both_off_warns_and_writes_nothing(tmp_path):
    out = tmp_path / "out"
    app, notes = _app(_cache(tmp_path), out, export_txt=False, export_json=False)
    await YouTubeRangerApp.export_transcript(app)
    assert not out.exists()
    msg, severity = notes[-1]
    assert severity == "warning" and "export_txt" in msg and "export_json" in msg


async def test_requested_format_not_cached_is_a_warning_not_success(tmp_path):
    out = tmp_path / "out"
    app, notes = _app(_cache(tmp_path, text=None), out, export_json=False)
    await YouTubeRangerApp.export_transcript(app)
    assert not out.exists()
    msg, severity = notes[-1]
    assert severity == "warning" and "Exported" not in msg


async def test_directory_is_a_file_reports_failure(tmp_path):
    out = tmp_path / "out"
    out.write_text("not a folder")
    app, notes = _app(_cache(tmp_path), out)
    await YouTubeRangerApp.export_transcript(app)
    msg, severity = notes[-1]
    assert severity == "error" and "Export failed" in msg


async def test_tilde_is_expanded(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    app, notes = _app(_cache(tmp_path), "~/out")
    await YouTubeRangerApp.export_transcript(app)
    assert (tmp_path / "out" / f"{VID}.txt").exists()
    assert not (tmp_path / "~").exists()


async def test_directory_markup_is_escaped(tmp_path):
    out = tmp_path / "[x]"
    app, notes = _app(_cache(tmp_path), out)
    await YouTubeRangerApp.export_transcript(app)
    assert (out / f"{VID}.txt").exists()
    assert "\\[x]" in notes[-1][0]


async def test_enabled_format_not_cached_is_named_in_the_toast(tmp_path):
    out = tmp_path / "out"
    app, notes = _app(_cache(tmp_path, transcript_json=None), out)
    await YouTubeRangerApp.export_transcript(app)
    assert sorted(p.name for p in out.iterdir()) == [f"{VID}.txt"]
    msg, severity = notes[-1]
    assert f"{VID}.txt" in msg and "JSON not cached" in msg
    assert severity == "warning"


async def test_partial_write_names_the_file_already_written(tmp_path):
    out = tmp_path / "out"
    (out / f"{VID}.json").mkdir(parents=True)        # the JSON write fails, after the txt
    app, notes = _app(_cache(tmp_path), out)
    await YouTubeRangerApp.export_transcript(app)
    assert (out / f"{VID}.txt").is_file()
    msg, severity = notes[-1]
    assert severity == "error" and "Export failed" in msg and f"wrote {VID}.txt" in msg
