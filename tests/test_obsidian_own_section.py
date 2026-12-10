"""Roadmap 4.17: every Obsidian note ends with a `## Notes` heading, and everything below
it is the person's: a re-export regenerates the note above the heading and carries the
section's text over (line endings normalized to LF). A note with no heading is upgraded
only when nothing follows its transcript; otherwise it is left alone and reported, so no
typed text is lost.
Temp cache, synthetic ids and titles, no network.
"""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import yanger.cli as cli_module
from yanger.cache import PersistentCache
from yanger.cli import cli
from yanger.core.transcript_fetcher import (
    TranscriptData, TranscriptSegment, fetch_and_cache_transcript,
)
from yanger.obsidian import export_obsidian, own_section, render_note

VID = "ownsecA0001"
OWN = "my thought [[Link]] #tag\n\n### sub\nmore\n"


def _store(cache, video_id, texts, language="en", step=10.0):
    data = TranscriptData(
        video_id=video_id, language=language, auto_generated=True,
        fetched_at="2026-01-01T00:00:00Z",
        segments=[TranscriptSegment(start=i * step + 0.5, duration=step, text=t)
                  for i, t in enumerate(texts)])
    fetch_and_cache_transcript(SimpleNamespace(fetch_transcript=lambda vid: (data, "SUCCESS")),
                               cache, video_id)


def _event(video_id, watched_at, title, channel):
    return {"video_id": video_id, "watched_at": watched_at, "title": title,
            "channel_title": channel, "channel_id": None, "is_ad": False}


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


def _obsidian(cache_dir, vault):
    return CliRunner().invoke(cli, ["export", "--format", "obsidian", "-o", str(vault)],
                              env={"YANGER_CACHE_DIR": str(cache_dir)})


def _first_export(cache, cache_dir, vault, title="Alpha"):
    _store(cache, VID, ["old words"])
    cache.add_watch_events([_event(VID, "2025-01-01T00:00:00+00:00", title, "Chan")])
    result = _obsidian(cache_dir, vault)
    assert result.exit_code == 0, result.output
    return vault / f"{title}.md"


def _append(note, text):
    with open(note, "a", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _after_heading(note):
    return note.read_text(encoding="utf-8").split("\n## Notes\n", 1)[1]


def test_fresh_note_ends_with_empty_notes_heading(cache, cache_dir, vault):
    text = _first_export(cache, cache_dir, vault).read_text(encoding="utf-8")
    assert text.endswith("\n\n## Notes\n")
    assert own_section(text) == ""


def test_own_text_survives_a_transcript_change(cache, cache_dir, vault):
    note = _first_export(cache, cache_dir, vault)
    _append(note, OWN)
    _store(cache, VID, ["new words"])

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 0 and "1 updated" in result.output, result.output
    text = note.read_text(encoding="utf-8")
    assert "new words" in text and "old words" not in text
    assert _after_heading(note) == OWN


def test_untouched_rerun_with_own_text_is_unchanged(cache, cache_dir, vault):
    note = _first_export(cache, cache_dir, vault)
    _append(note, OWN)
    mtime = note.stat().st_mtime_ns

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 0 and "1 unchanged" in result.output, result.output
    assert note.stat().st_mtime_ns == mtime
    assert _after_heading(note) == OWN


def test_own_text_survives_rename(cache, cache_dir, vault):
    note = _first_export(cache, cache_dir, vault)
    _append(note, OWN)
    renamed = note.rename(vault / "Mine.md")
    _store(cache, VID, ["new words"])

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 0 and "1 updated" in result.output, result.output
    assert [p.name for p in vault.iterdir()] == ["Mine.md"]
    assert "new words" in renamed.read_text(encoding="utf-8")
    assert _after_heading(renamed) == OWN


def _pre_417_note(note):
    """The note as a yanger without 4.17 wrote it: no `## Notes` at the end."""
    text = note.read_text(encoding="utf-8")
    assert text.endswith("\n## Notes\n")
    note.write_text(text[:-len("## Notes\n")], encoding="utf-8")


def test_old_note_without_heading_gains_it(cache, cache_dir, vault):
    note = _first_export(cache, cache_dir, vault)
    _pre_417_note(note)

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 0 and "1 updated" in result.output, result.output
    assert "no_notes_heading" not in result.output
    assert note.read_text(encoding="utf-8").endswith("\n\n## Notes\n")


@pytest.mark.parametrize("tail", [
    "\n## My notes\n" + OWN,            # heading renamed
    OWN,                                # pre-4.17 note with text typed after the transcript
])
def test_text_after_transcript_without_heading_is_not_overwritten(cache, cache_dir, vault,
                                                                  tail):
    note = _first_export(cache, cache_dir, vault)
    _pre_417_note(note)
    _append(note, tail)
    before = note.read_bytes()
    _store(cache, VID, ["new words"])

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 1, result.output
    assert "no_notes_heading 1" in result.output
    assert note.read_bytes() == before


def test_first_heading_wins_nothing_lost(cache, cache_dir, vault):
    note = _first_export(cache, cache_dir, vault)
    own = "before\n## Notes\nafter\n"
    _append(note, own)
    _store(cache, VID, ["new words"])

    assert "1 updated" in _obsidian(cache_dir, vault).output
    assert _after_heading(note) == own
    assert "new words" in note.read_text(encoding="utf-8")


def test_heading_with_trailing_space_is_recognised(cache, cache_dir, vault):
    note = _first_export(cache, cache_dir, vault)
    text = note.read_text(encoding="utf-8")
    note.write_text(text.replace("\n## Notes\n", "\n## Notes  \t\n") + OWN, encoding="utf-8")
    _store(cache, VID, ["new words"])

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 0 and "1 updated" in result.output, result.output
    assert "## Notes  " not in note.read_text(encoding="utf-8")
    assert _after_heading(note) == OWN


def test_title_named_notes_is_not_a_marker(cache, cache_dir, vault):
    _first_export(cache, cache_dir, vault, title="## Notes")
    note = vault / "Notes.md"                      # '#' is unsafe in a file name
    assert [p.name for p in vault.iterdir()] == [note.name]
    text = note.read_text(encoding="utf-8")
    assert len(re.findall(r"^## Notes$", text, re.M)) == 1
    assert "\n# \\#\\# Notes\n" in text
    _append(note, OWN)
    _store(cache, VID, ["new words"])

    assert "1 updated" in _obsidian(cache_dir, vault).output
    assert _after_heading(note) == OWN
    assert note.read_text(encoding="utf-8").count(OWN) == 1


def test_unreadable_note_is_not_overwritten(cache, cache_dir, vault, monkeypatch):
    note = _first_export(cache, cache_dir, vault)
    _append(note, OWN)
    before = note.read_bytes()
    _store(cache, VID, ["new words"])
    real_read_text = Path.read_text
    reads = []

    def flaky(self, *a, **kw):
        if self == note:
            reads.append(self)
            if len(reads) > 1:   # the frontmatter scan succeeds; the export's own read fails
                raise OSError("synthetic read failure")
        return real_read_text(self, *a, **kw)
    monkeypatch.setattr(Path, "read_text", flaky)

    result = _obsidian(cache_dir, vault)

    assert len(reads) == 2
    assert result.exit_code == 1 and "write_errors 1" in result.output, result.output
    assert [p.name for p in vault.iterdir()] == [note.name]   # no id-suffixed duplicate
    assert note.read_bytes() == before


def test_own_section_unit_cases():
    assert own_section("---\nx: 1\n---\n\nbody\n") is None
    assert own_section("body\n## Notes") == ""
    assert own_section("body\n## Notes\n") == ""
    assert own_section("body\n## Notes\nmine\n") == "mine\n"
    assert own_section("body\n### Notes\nmine\n") is None


def test_render_note_round_trips_own_text():
    args = (VID, "T", "C", [], None, "en", [], [(0.0, "hi")])
    assert own_section(render_note(*args, own=OWN)) == OWN
    assert render_note(*args).endswith("\n\n## Notes\n")


def test_export_counts_no_notes_heading(cache, vault):
    _store(cache, VID, ["words"])
    export_obsidian(cache, vault)
    note = vault / f"{VID}.md"
    note.write_text(note.read_text(encoding="utf-8").replace("## Notes\n", "mine\n"),
                    encoding="utf-8")
    counts = export_obsidian(cache, vault)
    assert counts["no_notes_heading"] == 1 and counts["updated"] == 0


# --- review fixes -------------------------------------------------------------------------

def test_failed_write_leaves_the_note_whole(cache, cache_dir, vault, monkeypatch):
    """A write that dies partway (full disk, crash) must not truncate the note: the
    person's section may be the only copy of their text."""
    import yanger.obsidian as obsidian_module
    note = _first_export(cache, cache_dir, vault)
    _append(note, OWN)
    before = note.read_bytes()
    _store(cache, VID, ["new words"])

    class HalfWriter:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.f.close()

        def write(self, text):
            self.f.write(text[:len(text) // 2])
            self.f.flush()
            raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self.f, name)

    monkeypatch.setattr(obsidian_module, "open",
                        lambda *a, **kw: HalfWriter(open(*a, **kw)), raising=False)

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 1 and "write_errors 1" in result.output, result.output
    assert note.read_bytes() == before
    assert [p.name for p in vault.iterdir()] == [note.name]   # no temp file left behind


def test_rewrite_keeps_the_note_mode_and_leaves_no_temp_file(cache, cache_dir, vault):
    note = _first_export(cache, cache_dir, vault)
    note.chmod(0o640)
    _store(cache, VID, ["new words"])

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 0 and "1 updated" in result.output, result.output
    assert note.stat().st_mode & 0o777 == 0o640
    assert [p.name for p in vault.iterdir()] == [note.name]


def test_new_note_mode_follows_umask(cache, vault):
    import os
    _store(cache, VID, ["words"])
    old = os.umask(0o027)
    try:
        export_obsidian(cache, vault)
    finally:
        os.umask(old)
    assert (vault / f"{VID}.md").stat().st_mode & 0o777 == 0o640


def test_whitespace_only_line_does_not_block_the_upgrade(cache, cache_dir, vault):
    note = _first_export(cache, cache_dir, vault)
    _pre_417_note(note)
    _append(note, "   \n\t\n")

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 0 and "1 updated" in result.output, result.output
    assert note.read_text(encoding="utf-8").endswith("\n\n## Notes\n")


def test_pasted_timestamp_link_to_another_video_is_not_overwritten(cache, cache_dir, vault):
    note = _first_export(cache, cache_dir, vault)
    _pre_417_note(note)
    _append(note, "[1:00](https://youtu.be/otherVid001?t=60) compare with this\n")
    before = note.read_bytes()

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 1 and "no_notes_heading 1" in result.output, result.output
    assert note.read_bytes() == before


def test_text_typed_above_notes_heading_is_not_overwritten(cache, cache_dir, vault):
    note = _first_export(cache, cache_dir, vault)
    text = note.read_text(encoding="utf-8")
    note.write_text(text.replace("\n## Notes\n", "\nTYPED ABOVE\n\n## Notes\n"),
                    encoding="utf-8")
    before = note.read_bytes()
    _store(cache, VID, ["new words"])

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 1 and "text_above_notes 1" in result.output, result.output
    assert note.read_bytes() == before


def test_crlf_note_keeps_its_own_text_with_lf_endings(cache, cache_dir, vault):
    """Line endings are normalized to LF on rewrite; the text itself is kept."""
    note = _first_export(cache, cache_dir, vault)
    _append(note, OWN)
    note.write_bytes(note.read_bytes().replace(b"\n", b"\r\n"))
    _store(cache, VID, ["new words"])

    result = _obsidian(cache_dir, vault)

    assert result.exit_code == 0 and "1 updated" in result.output, result.output
    assert b"\r" not in note.read_bytes()
    assert _after_heading(note) == OWN


def test_no_transcript_heading_message_does_not_claim_a_transcript(cache, vault, caplog):
    _store(cache, VID, ["words"])
    export_obsidian(cache, vault)
    note = vault / f"{VID}.md"
    text = note.read_text(encoding="utf-8")
    note.write_text(text.replace("## Transcript", "## Words").replace("## Notes\n", ""),
                    encoding="utf-8")
    with caplog.at_level("ERROR", logger="yanger.obsidian"):
        counts = export_obsidian(cache, vault)
    assert counts["no_notes_heading"] == 1
    assert "after its transcript" not in caplog.text
    assert "did not generate" in caplog.text
