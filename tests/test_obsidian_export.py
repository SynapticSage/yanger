"""Roadmap 4.5: `yanger export --format obsidian -o FOLDER` writes one Markdown note per
video with a cached transcript: YAML frontmatter (yanger_video_id, title, channel, url,
watched_at, duration, language, playlists), a [[Channel]] link, and the transcript merged
into paragraphs that each start with a timestamp link. Re-running updates notes in place,
found by yanger_video_id even after a rename. Every test uses a temp cache, synthetic ids
and titles, and no network: YouTubeAuth raises, proving the export never authenticates.
"""

import json
import unicodedata
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

import yanger.cli as cli_module
from yanger.cache import PersistentCache
from yanger.cli import cli
from yanger.core.transcript_fetcher import (
    TranscriptData, TranscriptSegment, fetch_and_cache_transcript,
)
from yanger.models import Playlist, Video
from yanger.obsidian import export_obsidian, note_stem, paragraphs

VID_A, VID_B, VID_C = "obvidA00001", "obvidB00002", "obvidC00003"


def _store(cache, video_id, texts, language="en", step=10.0):
    data = TranscriptData(
        video_id=video_id, language=language, auto_generated=True,
        fetched_at="2026-01-01T00:00:00Z",
        segments=[TranscriptSegment(start=i * step + 0.5, duration=step, text=t)
                  for i, t in enumerate(texts)])
    fetch_and_cache_transcript(SimpleNamespace(fetch_transcript=lambda vid: (data, "SUCCESS")),
                               cache, video_id)


def _raw(cache, video_id, transcript_json):
    cache.cache_transcript(video_id=video_id, transcript_text=None,
                           transcript_json=transcript_json, language="en",
                           auto_generated=True, fetch_status="SUCCESS")


def _event(video_id, watched_at, title, channel, is_ad=False):
    return {"video_id": video_id, "watched_at": watched_at, "title": title,
            "channel_title": channel, "channel_id": None, "is_ad": is_ad}


def _frontmatter(path):
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    return yaml.safe_load(text.split("---\n")[1])


@pytest.fixture
def cache_dir(tmp_path):
    return tmp_path / "cache"


@pytest.fixture
def cache(cache_dir):
    return PersistentCache(cache_dir=cache_dir, auto_cleanup=False)


@pytest.fixture
def vault(tmp_path):
    return tmp_path / "vault"


@pytest.fixture(autouse=True)
def no_auth(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("the obsidian export must not authenticate")
    monkeypatch.setattr(cli_module, "YouTubeAuth", boom)


def _run(cache_dir, *args):
    return CliRunner().invoke(cli, ["export", *args], env={"YANGER_CACHE_DIR": str(cache_dir)})


def _obsidian(cache_dir, vault):
    return _run(cache_dir, "--format", "obsidian", "-o", str(vault))


# ----- 1. a full note -----------------------------------------------------------------

def test_full_note(cache, cache_dir, vault):
    _store(cache, VID_A, ["Hello #tag [[x]] <i>", "world."])
    cache.add_watch_events([
        _event(VID_A, "2025-03-01T10:00:00+00:00", "Synthetic Title", "Chan"),
        _event(VID_A, "2025-01-01T10:00:00+00:00", "Synthetic Title", "Chan"),
        _event(VID_A, "2025-02-01T10:00:00+00:00", "Ad", "Ad chan", is_ad=True),
    ])
    cache.set_playlists([Playlist(id="PLreal", title="Real list")])
    cache.set_videos("PLreal", [Video(id=VID_A, playlist_item_id="it1", title="Synthetic Title",
                                      channel_title="Chan", duration="PT1M5S")])
    cache.import_virtual_playlist("Virtual list", [{"video_id": VID_A, "title": "t"}])
    cache.import_virtual_playlist("History (Imported)", [{"video_id": VID_A, "title": "t"}])

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 0, result.output
    note = vault / "Synthetic Title.md"
    assert [p.name for p in vault.iterdir()] == [note.name]
    assert _frontmatter(note) == {
        "yanger_video_id": VID_A,
        "title": "Synthetic Title",
        "channel": "Chan",
        "url": f"https://www.youtube.com/watch?v={VID_A}",
        "watched_at": ["2025-01-01T10:00:00+00:00", "2025-03-01T10:00:00+00:00"],
        "duration": "PT1M5S",
        "language": "en",
        "playlists": ["Real list", "Virtual list"],
    }
    body = note.read_text(encoding="utf-8")
    assert "# Synthetic Title\n" in body
    assert "Channel: [[Chan]]" in body
    assert (f"[0:00](https://youtu.be/{VID_A}?t=0) "
            "Hello \\#tag \\[\\[x\\]\\] \\<i> world.") in body
    assert "1 new" in result.output


# ----- 2. paragraphs ------------------------------------------------------------------

def test_paragraphs_soft_hard_and_whitespace():
    assert paragraphs([(0, "a."), (20, "b")]) == [(0, "a. b")]          # < 30 s: no break
    assert paragraphs([(0, "a."), (31, "b")]) == [(0, "a."), (31, "b")]  # soft break
    assert paragraphs([(0, "x"), (59, "y"), (60, "z")]) == [(0, "x y"), (60, "z")]  # hard
    assert paragraphs([(0, "  a\n  b "), (1, ""), (2, "c")]) == [(0, "a b c")]
    assert paragraphs([]) == []


# ----- 3. file names ------------------------------------------------------------------

def test_note_stem():
    assert note_stem("a/b: c?*", "vid") == "a b c"
    assert note_stem("..", "vid") == "vid"
    assert note_stem("", "vid") == "vid"
    assert note_stem(None, "vid") == "vid"
    assert note_stem(".hidden", "vid") == "hidden"
    long = note_stem("é" * 200, "vid")
    assert len(long.encode("utf-8")) <= 180
    long.encode("utf-8").decode("utf-8")
    assert set(long) == {"é"}


# ----- 4. collisions ------------------------------------------------------------------

def test_case_and_normalization_collisions(cache, cache_dir, vault):
    nfc, nfd = unicodedata.normalize("NFC", "café"), unicodedata.normalize("NFD", "café")
    for vid, title in ((VID_A, "Same"), (VID_B, "same"), ("obvidD1", nfc), ("obvidD2", nfd)):
        _store(cache, vid, ["text"])
        cache.add_watch_events([_event(vid, "2025-01-01T00:00:00+00:00", title, "C")])

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 0, result.output
    names = sorted(unicodedata.normalize("NFC", p.name) for p in vault.iterdir())
    assert names == sorted(["Same.md", f"same ({VID_B}).md", "café.md", "café (obvidD2).md"])
    assert _frontmatter(vault / "Same.md")["yanger_video_id"] == VID_A


# ----- 5. containment -----------------------------------------------------------------

def test_never_writes_outside_the_folder(cache, cache_dir, vault, tmp_path):
    _store(cache, VID_A, ["text"])
    cache.add_watch_events([_event(VID_A, "2025-01-01T00:00:00+00:00", "../../evil", "C")])
    _store(cache, VID_B, ["text"])
    cache.add_watch_events([_event(VID_B, "2025-01-01T00:00:00+00:00", "Bee", "C")])
    vault.mkdir()
    outside = tmp_path / "outside.md"
    outside_text = f"---\nyanger_video_id: {VID_B}\n---\nmine\n"
    outside.write_text(outside_text, encoding="utf-8")
    (vault / "x.md").symlink_to(outside)

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 0, result.output
    assert outside.read_text(encoding="utf-8") == outside_text
    assert sorted(p.name for p in vault.iterdir()) == ["Bee.md", "evil.md", "x.md"]
    assert _frontmatter(vault / "Bee.md")["yanger_video_id"] == VID_B
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cache", "outside.md", "vault"]


def test_new_note_never_lands_on_a_symlink_or_directory_name(cache, cache_dir, vault, tmp_path):
    _store(cache, VID_A, ["text"])
    cache.add_watch_events([_event(VID_A, "2025-01-01T00:00:00+00:00", "Taken", "C")])
    vault.mkdir()
    (vault / "taken.md").symlink_to(tmp_path / "nowhere.md")
    result = _obsidian(cache_dir, vault)
    assert result.exit_code == 0, result.output
    assert (vault / f"Taken ({VID_A}).md").is_file()
    assert not (tmp_path / "nowhere.md").exists()


# ----- 6. re-run ----------------------------------------------------------------------

def test_rerun_is_stable_updates_in_place_and_follows_renames(cache, cache_dir, vault):
    _store(cache, VID_A, ["one"])
    _store(cache, VID_B, ["two"])
    cache.add_watch_events([_event(VID_A, "2025-01-01T00:00:00+00:00", "Alpha", "C"),
                            _event(VID_B, "2025-01-01T00:00:00+00:00", "Bravo", "C")])
    assert _obsidian(cache_dir, vault).exit_code == 0
    mtimes = {p.name: p.stat().st_mtime_ns for p in vault.iterdir()}

    second = _obsidian(cache_dir, vault)
    assert second.exit_code == 0 and "2 unchanged" in second.output
    assert {p.name: p.stat().st_mtime_ns for p in vault.iterdir()} == mtimes

    _store(cache, VID_A, ["one changed"])
    third = _obsidian(cache_dir, vault)
    assert "1 updated" in third.output
    assert "one changed" in (vault / "Alpha.md").read_text(encoding="utf-8")

    (vault / "Alpha.md").rename(vault / "My alpha notes.md")
    _store(cache, VID_A, ["one changed again"])
    fourth = _obsidian(cache_dir, vault)
    assert fourth.exit_code == 0 and "1 updated" in fourth.output
    assert sorted(p.name for p in vault.iterdir()) == ["Bravo.md", "My alpha notes.md"]
    assert "again" in (vault / "My alpha notes.md").read_text(encoding="utf-8")


# ----- 7. empty watch_events ----------------------------------------------------------

def test_empty_watch_events_is_reported(cache, cache_dir, vault):
    _store(cache, VID_A, ["text"])
    result = _obsidian(cache_dir, vault)
    assert result.exit_code == 0, result.output
    note = vault / f"{VID_A}.md"                       # no title anywhere: the video id
    fm = _frontmatter(note)
    assert fm["watched_at"] == [] and fm["duration"] is None and fm["channel"] is None
    assert "Channel:" not in note.read_text(encoding="utf-8")
    assert "yanger takeout" in result.output
    for kind in ("no_watched_at 1", "no_title 1", "no_channel 1", "no_duration 1"):
        assert kind in result.output


# ----- 8. no transcripts --------------------------------------------------------------

def test_no_transcripts(cache, cache_dir, vault):
    result = _obsidian(cache_dir, vault)
    assert result.exit_code == 0
    assert "No cached transcripts to export" in result.output
    assert not vault.exists()


# ----- 9. bad and empty transcripts ---------------------------------------------------

def test_bad_json_and_no_segments_are_skipped_and_reported(cache, cache_dir, vault):
    _raw(cache, VID_A, '{"not": "a transcript"}')
    _raw(cache, VID_B, json.dumps({"segments": []}))
    _store(cache, VID_C, ["fine"])
    result = _obsidian(cache_dir, vault)
    assert result.exit_code == 0, result.output
    assert "bad_json 1" in result.output and "no_segments 1" in result.output
    assert [p.name for p in vault.iterdir()] == [f"{VID_C}.md"]


def test_write_error_is_counted_and_exits_1(cache, cache_dir, vault):
    _store(cache, VID_A, ["text"])
    assert _obsidian(cache_dir, vault).exit_code == 0
    _store(cache, VID_A, ["changed"])
    note = vault / f"{VID_A}.md"
    note.chmod(0o444)
    try:
        result = _obsidian(cache_dir, vault)
    finally:
        note.chmod(0o644)
    assert result.exit_code == 1
    assert "write_errors 1" in result.output


def test_export_obsidian_counts_directly(cache, vault):
    _store(cache, VID_A, ["text"])
    counts = export_obsidian(cache, vault)
    assert counts["written_new"] == 1 and counts["watch_events_total"] == 0


# ----- 10. CLI surface and regressions ------------------------------------------------

def test_obsidian_needs_o(cache_dir):
    result = _run(cache_dir, "--format", "obsidian")
    assert result.exit_code == 2 and "-o FOLDER" in result.output


def test_obsidian_o_is_a_file(cache_dir, tmp_path):
    target = tmp_path / "file.md"
    target.write_text("x")
    result = _run(cache_dir, "--format", "obsidian", "-o", str(target))
    assert result.exit_code == 2 and "not a folder" in result.output


def test_json_export_still_works(cache, cache_dir, tmp_path):
    cache.import_virtual_playlist("Virtual list", [{"video_id": VID_A, "title": "t"}])
    out = tmp_path / "out.json"
    result = _run(cache_dir, "--format", "json", "--no-real", "-o", str(out))
    assert result.exit_code == 0, result.output
    assert "Virtual list" in out.read_text(encoding="utf-8")


# ----- 11. review fixes ---------------------------------------------------------------

def _expire_playlist_cache(cache):
    with cache.db_connection() as conn:
        conn.execute("UPDATE playlists SET cached_at = '2000-01-01T00:00:00'")
        conn.commit()
    assert cache.cleanup_expired() >= 1


def test_expired_playlist_cache_keeps_duration_and_playlists(cache, cache_dir, vault):
    _store(cache, VID_A, ["text"])
    cache.add_watch_events([_event(VID_A, "2025-01-01T00:00:00+00:00", "Alpha", "C")])
    cache.set_playlists([Playlist(id="PLreal", title="Real list")])
    cache.set_videos("PLreal", [Video(id=VID_A, playlist_item_id="it1", title="Alpha",
                                      channel_title="C", duration="PT1M5S")])
    assert _obsidian(cache_dir, vault).exit_code == 0
    note = vault / "Alpha.md"
    before = note.read_text(encoding="utf-8")

    _expire_playlist_cache(cache)
    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 0, result.output
    assert note.read_text(encoding="utf-8") == before
    assert "1 unchanged" in result.output and "kept_from_note 1" in result.output


def test_video_removed_from_a_cached_playlist_leaves_the_note(cache, cache_dir, vault):
    _store(cache, VID_A, ["text"])
    cache.add_watch_events([_event(VID_A, "2025-01-01T00:00:00+00:00", "Alpha", "C")])
    cache.set_playlists([Playlist(id="PLreal", title="Real list")])
    cache.set_videos("PLreal", [Video(id=VID_A, playlist_item_id="it1", title="Alpha",
                                      channel_title="C")])
    assert _obsidian(cache_dir, vault).exit_code == 0
    assert _frontmatter(vault / "Alpha.md")["playlists"] == ["Real list"]

    cache.set_videos("PLreal", [Video(id=VID_B, playlist_item_id="it2", title="Other",
                                      channel_title="C")])
    result = _obsidian(cache_dir, vault)

    assert "1 updated" in result.output and "kept_from_note" not in result.output
    assert _frontmatter(vault / "Alpha.md")["playlists"] == []


def test_transcript_gone_between_reads_is_not_bad_json(cache, vault, monkeypatch):
    _store(cache, VID_A, ["text"])
    real_rows = cache.transcript_manifest_rows

    def rows_then_delete():
        result = real_rows()
        with cache.db_connection() as conn:
            conn.execute("DELETE FROM video_transcripts WHERE video_id = ?", (VID_A,))
            conn.commit()
        return result
    monkeypatch.setattr(cache, "transcript_manifest_rows", rows_then_delete)

    counts = export_obsidian(cache, vault)

    assert counts["skipped_bad_json"] == 0 and counts["skipped_changed"] == 1


def test_obsidian_syntax_is_escaped(cache, vault):
    _store(cache, VID_A, ["%%hidden%% ==mark== costs $5 and $10 *a* _b_ `c` ~~d~~"])
    export_obsidian(cache, vault)
    body = (vault / f"{VID_A}.md").read_text(encoding="utf-8")
    assert ("\\%\\%hidden\\%\\% \\=\\=mark\\=\\= costs \\$5 and \\$10 "
            "\\*a\\* \\_b\\_ \\`c\\` \\~\\~d\\~\\~") in body


@pytest.mark.parametrize("flag", ["--no-real", "--no-virtual"])
def test_obsidian_rejects_playlist_filters(cache_dir, vault, flag):
    result = _run(cache_dir, "--format", "obsidian", flag, "-o", str(vault))
    assert result.exit_code == 2 and flag in result.output


def test_obsidian_honours_verbose(cache_dir, vault, monkeypatch):
    calls = []
    monkeypatch.setattr(cli_module, "setup_logging", lambda verbose=False: calls.append(verbose))
    result = _run(cache_dir, "--format", "obsidian", "-v", "-o", str(vault))
    assert result.exit_code == 0, result.output
    assert calls[-1] is True       # the cli group calls it first with its own -v
