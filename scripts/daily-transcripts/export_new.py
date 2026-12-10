"""Export cached transcripts not yet in OUT_DIR as <video_id>.txt and <video_id>.json,
then write MANIFEST (data/manifest.jsonl, roadmap 4.10) describing every exported one.

Usage: export_new.py CACHE_DB OUT_DIR MANIFEST

MANIFEST has one JSON line per SUCCESS transcript, sorted by video_id: video_id, title,
channel, watched_at (watch times from the Takeout history, ads excluded), transcript_sha256
(sha256 of OUT_DIR/<video_id>.json), language, auto_generated, fetched_at and source
('api' or 'yt-dlp', the path that fetched it). source is null when it was not recorded:
the transcript was cached by a yanger that did not record it, e.g. before roadmap 4.12;
the last line counts those rows. `yanger import-transcripts <dir>` rebuilds cache rows from
these files.

An existing <video_id>.json that no longer matches the cache ('stale_file', e.g. the
transcript was re-fetched in the app) is rewritten from the cache, with its .txt (roadmap
4.13); if the row now has no text, the old .txt is removed and counted. Each rewritten id
is printed, and so is `rewrote N stale transcripts ...` on every
run that writes MANIFEST, even when N is 0: run.sh puts N in the Oxen commit message, and
the old version stays in Oxen history.

Exits 1 (naming each video) without touching MANIFEST if any export fails, if an
OUT_DIR/*.json has no SUCCESS row in the cache ('unlisted': the cache lost it) or if a
listed file is missing, so run.sh never commits a silent gap, a shrunken manifest or one
that contradicts its files. Such a run rewrites no stale file (it lists them as not
rewritten), so its files still match the MANIFEST it leaves. A rewrite that fails, or
whose file still differs from the cache afterwards (the cache changed during the run),
also exits 1 with MANIFEST untouched, naming any stale file already rewritten: those no
longer match the old MANIFEST until the next clean run.
Warns (stderr, exit 0) about legacy rows: SUCCESS rows without JSON ('no_json', left out
of the manifest) and rows whose JSON is not a transcript ('bad_json', listed but not
searchable).
"""
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

from yanger.cache import PersistentCache


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(cache_db: Path, out_dir: Path, manifest: Path) -> int:
    cache = PersistentCache(cache_dir=cache_db.parent, auto_cleanup=False)
    with sqlite3.connect(cache_db) as conn:
        done = [row[0] for row in conn.execute(
            "SELECT video_id FROM video_transcripts WHERE fetch_status = 'SUCCESS'")]
    todo = [v for v in done if not (out_dir / f"{v}.json").exists()]
    failed = []
    for video_id in todo:
        ok, error = cache.export_transcript(video_id, out_dir)
        if not ok:
            failed.append((video_id, error))
    print(f"exported {len(todo) - len(failed)} new transcripts to {out_dir} "
          f"({len(done)} cached in total)")
    for video_id, error in failed:
        print(f"  FAILED to export {video_id}: {error}", file=sys.stderr)

    # Check the files against the rows before writing them as the manifest.
    rows, counts = cache.transcript_manifest_rows()
    problems, stale = [], []
    for r in rows:
        path = out_dir / f"{r['video_id']}.json"
        if not path.is_file():
            problems.append((r['video_id'], "missing_file"))
        elif _sha256(path) != r['transcript_sha256']:
            stale.append(r)
    listed = {r['video_id'] for r in rows}
    problems += [(p.stem, "unlisted") for p in sorted(out_dir.glob("*.json"))
                 if p.stem not in listed]
    hints = {"missing_file": "",
             "unlisted": " (the cache lost these rows: restore it, or delete the files "
                         "to accept the loss)"}
    for video_id, kind in problems:
        print(f"  {kind} {video_id}", file=sys.stderr)
    for kind, hint in hints.items():
        n = sum(1 for _, k in problems if k == kind)
        if n:
            print(f"{n} {kind}: the cache does not match {out_dir}{hint}", file=sys.stderr)
    warnings = {"no_json": counts['no_json'], "bad_json": counts['bad_json']}
    if any(warnings.values()):
        print("warning: " + ", ".join(f"{n} {k}" for k, n in warnings.items() if n),
              file=sys.stderr)
    if failed or problems:
        # Rewrite nothing: the manifest left as it was must still match every file.
        for r in stale:
            print(f"  stale_file {r['video_id']}", file=sys.stderr)
        if stale:
            print(f"{len(stale)} stale_file: not rewritten because the run failed first "
                  f"(rerun after fixing the problems above)", file=sys.stderr)
        print(f"manifest NOT written: {manifest} is left as it was", file=sys.stderr)
        return 1

    # Rewrite every stale file from the cache (roadmap 4.13); try them all before failing.
    rewrote, rewrite_failed, removed_txt = [], [], 0
    for r in stale:
        video_id = r['video_id']
        ok, error = cache.export_transcript(video_id, out_dir)
        if not ok:
            print(f"  FAILED to rewrite {video_id}: {error}", file=sys.stderr)
            rewrite_failed.append(video_id)
        elif _sha256(out_dir / f"{video_id}.json") != r['transcript_sha256']:
            print(f"  stale_file {video_id} (rewritten, but still differs from the cache: "
                  f"rerun)", file=sys.stderr)
            rewrite_failed.append(video_id)
        else:
            print(f"  rewrote {video_id}")
            rewrote.append(video_id)
            # export_transcript writes no .txt for a row without text: drop the old one,
            # which no longer matches the new .json.
            txt = out_dir / f"{video_id}.txt"
            if txt.exists() and not cache.get_transcript(video_id)['transcript_text']:
                txt.unlink()
                print(f"  removed {txt.name} (the cache has no text for it)")
                removed_txt += 1
    if rewrite_failed:
        print(f"{len(rewrite_failed)} stale_file could not be rewritten to match the cache",
              file=sys.stderr)
        if rewrote:
            print(f"{len(rewrote)} stale_file rewritten before the run failed: "
                  f"{' '.join(rewrote)} (they no longer match the manifest left as it was; "
                  f"the next clean run lists them)", file=sys.stderr)
        print(f"manifest NOT written: {manifest} is left as it was", file=sys.stderr)
        return 1
    removed_note = (f"; removed {removed_txt} .txt the cache has no text for"
                    if removed_txt else "")
    print(f"rewrote {len(rewrote)} stale transcripts in {out_dir} "
          f"(old versions stay in Oxen history{removed_note})")

    manifest.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                   encoding="utf-8")
    os.replace(tmp, manifest)
    unrecorded = sum(r['source'] is None for r in rows)
    note = (f" ({unrecorded} with no recorded source: the yanger that cached them did "
            f"not record it)" if unrecorded else "")
    print(f"manifest: {len(rows)} rows -> {manifest}{note}")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])))
