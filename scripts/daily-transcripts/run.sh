#!/bin/bash
# Daily transcript backfill, run at 03:00 by launchd
# (~/Library/LaunchAgents/local.yanger.daily-transcripts.plist; log in
# ~/Library/Logs/yanger/daily-transcripts.log).
#
#  1. A model (claude -p, Sonnet) uses ONLY yanger's MCP tools to find the imported
#     watch history, work out which videos already have transcripts, and fetch the
#     next 15 by priority score (recency, rewatches, channel affinity; roadmap 4.7),
#     Shorts and music skipped. This doubles as a test of a model using the MCP.
#  2. This script checks the result itself (cache row counts), never trusting the
#     model's report, and fails loudly (macOS notification + exit 1) on no progress.
#  3. New transcripts are exported to data/transcripts/, data/manifest.jsonl (one line
#     per transcript: metadata, watched-at list, sha256; roadmap 4.10) is rewritten, and
#     data/ is committed with Oxen (data/cache.db is a hard link to the live cache), then
#     pushed if an Oxen remote is configured. The manifest is only rewritten on a run
#     that adds transcripts (the early exits below skip it), so newly imported watch
#     events reach it with the next fetch.
#
# Run by hand: scripts/daily-transcripts/run.sh   (BATCH=3 for a smaller run)
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
CACHE_DB="${YANGER_CACHE_DIR:-$HOME/.cache/yanger}/cache.db"
BATCH="${BATCH:-15}"
MODEL="claude-sonnet-5-5"

fail() {
    echo "FAILED: $*" >&2
    osascript -e "display notification \"$*\" with title \"yanger daily transcripts failed\"" || true
    exit 1
}
trap 'fail "line $LINENO exited with status $?"' ERR

echo "=== $(date '+%F %T') daily transcripts (batch $BATCH, $MODEL)"
cd "$REPO"
[ data/cache.db -ef "$CACHE_DB" ] ||
    fail "data/cache.db is not a hard link to $CACHE_DB (cache recreated?); re-link: ln -f $CACHE_DB data/cache.db"

final_count() {
    sqlite3 "$CACHE_DB" "SELECT count(*) FROM video_transcripts WHERE fetch_status IN ('SUCCESS','NOT_AVAILABLE')"
}
# Counts the Shorts and music the batch skips too, so once only they are left it never
# reaches 0 and each run fails loudly with "no new transcripts" (follow-up: same exclusions).
remaining() {
    sqlite3 "$CACHE_DB" "SELECT count(*) FROM virtual_videos v
        JOIN virtual_playlists p ON p.id = v.playlist_id
        LEFT JOIN video_transcripts t ON t.video_id = v.video_id
             AND t.fetch_status IN ('SUCCESS','NOT_AVAILABLE')
        WHERE p.title = 'History (Imported)' AND t.video_id IS NULL"
}

left=$(remaining)
if [ "$left" -eq 0 ]; then
    echo "backfill complete: every History video has a final transcript status"
    exit 0
fi
before=$(final_count)

PROMPT="You can use yanger's MCP tools, which manage a person's YouTube library. \
Task: grow their local transcript collection from their watch history. Find the \
imported watch-history playlist ('History (Imported)'). Call batch_fetch_transcripts \
on it once, with limit $BATCH, order_by \"score\" and filter [\"skip_shorts\",\"skip_music\"]: \
it skips videos that already have a transcript and fetches the highest-priority rest. \
Finish with a short report: the video IDs you fetched, any failures with their \
reasons, how many videos in the history still lack a transcript, and the result's \
queue counts (excluded, unknown) and every queue warning."
MCP_CONFIG="{\"mcpServers\":{\"yanger\":{\"command\":\"$REPO/.venv/bin/yanger\",\"args\":[\"mcp\"]}}}"
ALLOWED="mcp__yanger__list_playlists,mcp__yanger__get_playlist,mcp__yanger__list_videos,\
mcp__yanger__batch_fetch_transcripts,mcp__yanger__get_transcript"

# Neutral cwd: keep this repo's hooks and CLAUDE.md out of the test run. No built-in
# tools (--tools ""); only the read/transcript MCP tools are allowed.
(cd "$HOME/.yanger" && claude -p "$PROMPT" --model "$MODEL" \
    --strict-mcp-config --mcp-config "$MCP_CONFIG" \
    --tools "" --allowedTools "$ALLOWED" --output-format json) |
    "$REPO/.venv/bin/python" -I -c '
import json, sys
r = json.load(sys.stdin)
turns, cost, err = r.get("num_turns"), r.get("total_cost_usd", 0), r.get("is_error")
print(r.get("result", "").strip())
print(f"-- turns {turns}, cost ${cost:.4f}, error={err}")
sys.exit(1 if err else 0)'

after=$(final_count)
added=$((after - before))
echo "verified: transcripts with a final status $before -> $after (+$added); $(remaining) History videos left"
[ "$added" -gt 0 ] || fail "the agent run finished but no new transcripts were cached"

"$REPO/.venv/bin/python" -I "$REPO/scripts/daily-transcripts/export_new.py" \
    "$CACHE_DB" "$REPO/data/transcripts" "$REPO/data/manifest.jsonl"

# Fold the WAL into cache.db so the committed file is complete on its own.
sqlite3 "$CACHE_DB" "PRAGMA wal_checkpoint(TRUNCATE);" >/dev/null
oxen add data .oxenignore
oxen commit -m "transcripts $(date +%F): +$added ($MODEL via yanger MCP)"
if [ -n "$(oxen remote)" ]; then
    oxen push
else
    echo "no Oxen remote configured: committed locally, not pushed"
fi
echo "=== done"
