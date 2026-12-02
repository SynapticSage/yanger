"""Export cached transcripts not yet in OUT_DIR as <video_id>.txt and <video_id>.json,
then write MANIFEST (data/manifest.jsonl, roadmap 4.10) describing every exported one.

Usage: export_new.py CACHE_DB OUT_DIR MANIFEST

MANIFEST has one JSON line per SUCCESS transcript, sorted by video_id: video_id, title,
channel, watched_at (watch times from the Takeout history, ads excluded), transcript_sha256
(sha256 of OUT_DIR/<video_id>.json), language, auto_generated, fetched_at and source.
source is null on every line: the cache does not record whether the api or yt-dlp fetched
a transcript. `yanger import-transcripts <dir>` rebuilds cache rows from these files.

Exits 1 (naming each video) if any export fails, or if an existing <video_id>.json no
longer matches the cache ('stale_file': it is never rewritten here; delete it and rerun),
so run.sh never commits a silent gap or a manifest that contradicts its files.
Warns (stderr, exit 0) about states this run cannot repair: SUCCESS rows without JSON
('no_json', left out of the manifest), rows whose JSON is not a transcript ('bad_json',
listed but not searchable) and OUT_DIR/*.json files the manifest does not list ('unlisted').
"""
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

from yanger.cache import PersistentCache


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

    rows, counts = cache.transcript_manifest_rows()
    manifest.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                   encoding="utf-8")
    os.replace(tmp, manifest)
    print(f"manifest: {len(rows)} rows -> {manifest}")

    # Check the files against the manifest just written.
    problems = []
    for r in rows:
        path = out_dir / f"{r['video_id']}.json"
        if not path.is_file():
            problems.append((r['video_id'], "missing_file"))
        elif hashlib.sha256(path.read_bytes()).hexdigest() != r['transcript_sha256']:
            problems.append((r['video_id'], "stale_file"))
    listed = {r['video_id'] for r in rows}
    unlisted = sorted(p.stem for p in out_dir.glob("*.json") if p.stem not in listed)
    for video_id, kind in problems:
        print(f"  {kind} {video_id}", file=sys.stderr)
    for kind in ("missing_file", "stale_file"):
        n = sum(1 for _, k in problems if k == kind)
        if n:
            print(f"{n} {kind}: the manifest does not match {out_dir}"
                  + (" (delete each stale file and rerun to re-export it)"
                     if kind == "stale_file" else ""), file=sys.stderr)
    for video_id in unlisted:
        print(f"  unlisted {video_id}", file=sys.stderr)
    warnings = {"no_json": counts['no_json'], "bad_json": counts['bad_json'],
                "unlisted": len(unlisted)}
    if any(warnings.values()):
        print("warning: " + ", ".join(f"{n} {k}" for k, n in warnings.items() if n),
              file=sys.stderr)
    return 1 if failed or problems else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])))
