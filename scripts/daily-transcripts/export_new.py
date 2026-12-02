"""Export cached transcripts not yet in OUT_DIR as <video_id>.txt and <video_id>.json.

Usage: export_new.py CACHE_DB OUT_DIR

Exits 1 (naming each video) if any export fails, so run.sh never commits a silent gap.
"""
import sqlite3
import sys
from pathlib import Path

from yanger.cache import PersistentCache


def main(cache_db: Path, out_dir: Path) -> int:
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
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
