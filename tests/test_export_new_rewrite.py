"""Roadmap 4.13: the nightly export rewrites stale transcript exports instead of failing.

A "stale_file" is an exported data/transcripts/<id>.json whose sha256 no longer matches
its cache row (e.g. the transcript was re-fetched in the app). export_new.py rewrites it
from the cache, prints each rewritten id and a `rewrote N stale ...` count line that
run.sh puts in the Oxen commit message; the old version stays in Oxen history. A run that
already fails (export failure, missing_file, unlisted) rewrites nothing. Temp caches and
invented ids only; no network (the fetcher is a fake).
"""

import hashlib
import importlib.util
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from yanger.cache import PersistentCache
from yanger.core.transcript_fetcher import (
    TranscriptData, TranscriptSegment, fetch_and_cache_transcript,
)

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts" / "daily-transcripts"
VID_A, VID_B, VID_E = "rwvidA00001", "rwvidB00002", "rwvidE00005"


def _load_export_new():
    # The directory name has a hyphen, so it cannot be imported as a package.
    spec = importlib.util.spec_from_file_location("export_new", SCRIPTS / "export_new.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


export_new = _load_export_new()


def _store(cache, video_id, texts):
    """Fetch-and-cache a transcript through the real write path (fake fetcher)."""
    data = TranscriptData(
        video_id=video_id, language="en", auto_generated=True,
        fetched_at="2026-01-01T00:00:00Z",
        segments=[TranscriptSegment(start=i * 10.0, duration=10.0, text=t)
                  for i, t in enumerate(texts)])
    fetch_and_cache_transcript(
        SimpleNamespace(fetch_transcript=lambda vid: (data, "SUCCESS")), cache, video_id)


@pytest.fixture
def source(tmp_path):
    cache = PersistentCache(cache_dir=tmp_path / "src", auto_cleanup=False)
    _store(cache, VID_A, ["alpha one", "alpha two"])
    _store(cache, VID_B, ["bravo only"])
    return cache


@pytest.fixture
def data_dir(tmp_path):
    return tmp_path / "data"


def _export(cache, data_dir):
    return export_new.main(cache.db_path, data_dir / "transcripts", data_dir / "manifest.jsonl")


def _manifest(data_dir):
    return {r["video_id"]: r for r in map(
        json.loads, (data_dir / "manifest.jsonl").read_text(encoding="utf-8").splitlines())}


def _file(data_dir, video_id, ext="json"):
    return data_dir / "transcripts" / f"{video_id}.{ext}"


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()



def test_tampered_file_is_rewritten_and_counted(source, data_dir, capsys):
    assert _export(source, data_dir) == 0
    b_before = _file(data_dir, VID_B).read_bytes()
    _file(data_dir, VID_A).write_text('{"tampered": true}', encoding="utf-8")
    capsys.readouterr()

    assert _export(source, data_dir) == 0
    out = capsys.readouterr().out
    assert _sha(_file(data_dir, VID_A)) == _manifest(data_dir)[VID_A]["transcript_sha256"]
    assert f"rewrote {VID_A}" in out and "rewrote 1 stale" in out
    assert _file(data_dir, VID_B).read_bytes() == b_before


def test_refetched_transcript_is_rewritten_with_its_manifest_line(source, data_dir, capsys):
    # The real-world case: the app re-fetched A after it was exported.
    assert _export(source, data_dir) == 0
    old_sha = _manifest(data_dir)[VID_A]["transcript_sha256"]
    _store(source, VID_A, ["a re-fetched transcript"])
    _store(source, VID_E, ["a new transcript"])
    capsys.readouterr()

    assert _export(source, data_dir) == 0
    out = capsys.readouterr().out
    manifest = _manifest(data_dir)
    assert manifest[VID_A]["transcript_sha256"] != old_sha
    assert manifest[VID_A]["transcript_sha256"] == _sha(_file(data_dir, VID_A))
    assert "a re-fetched transcript" in _file(data_dir, VID_A, "txt").read_text(encoding="utf-8")
    assert _file(data_dir, VID_E).is_file() and VID_E in manifest
    assert "rewrote 1 stale" in out


def test_clean_rerun_prints_zero_count(source, data_dir, capsys):
    assert _export(source, data_dir) == 0
    capsys.readouterr()
    assert _export(source, data_dir) == 0
    assert "rewrote 0 stale" in capsys.readouterr().out


def _fail_export_for(monkeypatch, video_id):
    real = PersistentCache.export_transcript

    def export_transcript(self, vid, directory, **kw):
        if vid == video_id:
            return False, "disk full"
        return real(self, vid, directory, **kw)
    monkeypatch.setattr(PersistentCache, "export_transcript", export_transcript)


def test_failed_rewrite_is_loud_and_keeps_manifest(source, data_dir, capsys, monkeypatch):
    assert _export(source, data_dir) == 0
    before = (data_dir / "manifest.jsonl").read_bytes()
    _store(source, VID_A, ["a re-fetched transcript"])
    _fail_export_for(monkeypatch, VID_A)
    capsys.readouterr()

    assert _export(source, data_dir) == 1
    err = capsys.readouterr().err
    assert f"FAILED to rewrite {VID_A}: disk full" in err
    assert "manifest NOT written" in err
    assert (data_dir / "manifest.jsonl").read_bytes() == before


def test_failed_rewrite_names_the_files_already_rewritten(source, data_dir, capsys,
                                                          monkeypatch):
    # Plan finding 1: with two stale ids, one rewrite succeeding and one failing, the
    # failure output names the rewritten file, which no longer matches the kept manifest.
    assert _export(source, data_dir) == 0
    before = (data_dir / "manifest.jsonl").read_bytes()
    _store(source, VID_A, ["a re-fetched transcript"])
    _store(source, VID_B, ["b re-fetched"])
    _fail_export_for(monkeypatch, VID_A)
    capsys.readouterr()

    assert _export(source, data_dir) == 1
    captured = capsys.readouterr()
    assert f"FAILED to rewrite {VID_A}" in captured.err
    assert f"rewrote {VID_B}" in captured.out                    # B was still attempted
    assert re.search(rf"1 stale_file rewritten before the run failed: {VID_B}\b", captured.err)
    assert (data_dir / "manifest.jsonl").read_bytes() == before
    assert "rewrote 1 stale transcripts" not in captured.out    # no success count line


def test_no_rewrite_when_the_run_already_fails(source, data_dir, capsys):
    assert _export(source, data_dir) == 0
    before = (data_dir / "manifest.jsonl").read_bytes()
    _store(source, VID_B, ["b re-fetched"])          # B goes stale too, through the cache
    _file(data_dir, VID_A).write_text('{"tampered": true}', encoding="utf-8")
    _file(data_dir, "strayvid000").write_text("{}", encoding="utf-8")
    capsys.readouterr()

    assert _export(source, data_dir) == 1
    err = capsys.readouterr().err
    assert _file(data_dir, VID_A).read_text(encoding="utf-8") == '{"tampered": true}'
    assert f"stale_file {VID_A}" in err and f"stale_file {VID_B}" in err
    assert "2 stale_file: not rewritten" in err
    assert "unlisted strayvid000" in err and "manifest NOT written" in err
    assert (data_dir / "manifest.jsonl").read_bytes() == before
    # B was not rewritten either, so it still matches the manifest that was kept.
    b_line = _manifest(data_dir)[VID_B]
    assert _sha(_file(data_dir, VID_B)) == b_line["transcript_sha256"]


# ----- run.sh carries the count into the Oxen commit message ---------------------------

def test_run_sh_parses_the_count_into_the_commit_message(source, data_dir, capsys):
    run_sh = SCRIPTS / "run.sh"
    subprocess.run(["bash", "-n", str(run_sh)], check=True)
    text = run_sh.read_text(encoding="utf-8")
    commit = re.search(r"^oxen commit .*$", text, re.M).group(0)
    assert "$rewrote" in commit
    parse = re.search(r"^rewrote=\$\(sed .*$", text, re.M).group(0)

    # This test's own export, with one stale file, gives the real stdout to parse.
    assert _export(source, data_dir) == 0
    _file(data_dir, VID_A).write_text('{"tampered": true}', encoding="utf-8")
    capsys.readouterr()
    assert _export(source, data_dir) == 0
    out = capsys.readouterr().out

    result = subprocess.run(
        ["bash", "-c", f'set -euo pipefail\nexport_out="$1"\n{parse}\necho "$rewrote"',
         "bash", out], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "1"


def test_run_sh_fails_when_the_export_prints_no_count():
    text = (SCRIPTS / "run.sh").read_text(encoding="utf-8")
    parse = re.search(r"^rewrote=\$\(sed .*$", text, re.M).group(0)
    guard = re.search(r"^\[ -n \"\$rewrote\" \] \|\| fail .*$", text, re.M).group(0)
    script = ('set -euo pipefail\nfail() { echo "FAIL: $*" >&2; exit 1; }\n'
              f'export_out="$1"\n{parse}\n{guard}\necho "ok $rewrote"')
    missing = subprocess.run(["bash", "-c", script, "bash", "exported 0 new transcripts\n"],
                             capture_output=True, text=True)
    assert missing.returncode == 1
    assert "printed no rewrite count" in missing.stderr
    present = subprocess.run(["bash", "-c", script, "bash", "rewrote 0 stale transcripts in x\n"],
                             capture_output=True, text=True)
    assert present.returncode == 0 and present.stdout.strip() == "ok 0"


# ----- rewrite edge cases ---------------------------------------------------------------

def test_rewrite_that_still_differs_fails_and_keeps_manifest(source, data_dir, capsys,
                                                             monkeypatch):
    # The cache row changes during the run: the rewritten file still differs from the row
    # the check read, so the run fails rather than write a manifest that contradicts it.
    assert _export(source, data_dir) == 0
    before = (data_dir / "manifest.jsonl").read_bytes()
    _store(source, VID_A, ["a re-fetched transcript"])

    def export_transcript(self, vid, directory, **kw):
        (directory / f"{vid}.json").write_text('{"changed": "again"}', encoding="utf-8")
        return True, None
    monkeypatch.setattr(PersistentCache, "export_transcript", export_transcript)
    capsys.readouterr()

    assert _export(source, data_dir) == 1
    captured = capsys.readouterr()
    assert f"stale_file {VID_A} (rewritten, but still differs from the cache" in captured.err
    assert "1 stale_file could not be rewritten" in captured.err
    assert "manifest NOT written" in captured.err
    assert "rewrote 1 stale" not in captured.out
    assert (data_dir / "manifest.jsonl").read_bytes() == before


def test_rewrite_removes_a_txt_the_cache_has_no_text_for(source, data_dir, capsys):
    # A re-cached row with JSON but no text: export_transcript writes no .txt, so the old
    # one would sit beside the new .json and contradict it. The rewrite removes it, loudly.
    assert _export(source, data_dir) == 0
    assert _file(data_dir, VID_A, "txt").is_file()
    new_json = json.dumps([{"start": 0.0, "duration": 1.0, "text": "json only"}])
    source.cache_transcript(VID_A, None, new_json, "en", True, "SUCCESS")
    capsys.readouterr()

    assert _export(source, data_dir) == 0
    out = capsys.readouterr().out
    assert not _file(data_dir, VID_A, "txt").exists()
    assert _sha(_file(data_dir, VID_A)) == _manifest(data_dir)[VID_A]["transcript_sha256"]
    assert f"removed {VID_A}.txt" in out
    assert re.search(r"^rewrote 1 stale transcripts .*removed 1 \.txt", out, re.M)
    assert _file(data_dir, VID_B, "txt").is_file()             # untouched
