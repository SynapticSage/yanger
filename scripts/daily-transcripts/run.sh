#!/bin/bash
# Daily transcript backfill, run at 03:00 by launchd
# (~/Library/LaunchAgents/local.yanger.daily-transcripts.plist; log in
# ~/Library/Logs/yanger/daily-transcripts.log).
#
#  1. A model (claude -p, Sonnet) uses ONLY yanger's MCP tools to fetch the next 15
#     transcripts of the imported watch history by priority score (recency, rewatches,
#     channel affinity; roadmap 4.7), Shorts and music skipped. This script looks up the
#     History playlist id in the cache and gives it to the model: finding it through
#     list_playlists needs the YouTube sign-in, which the fetch itself does not, and
#     every run from 2026-12-07 to 12-13 failed on that lookup alone. This doubles as a
#     test of a model using the MCP.
#  2. This script checks the result itself (cache row counts), never trusting the
#     model's report, and fails loudly (macOS notification + exit 1) on no progress.
#  3. New transcripts are exported to data/transcripts/ (stale exports, whose cache row
#     changed, are rewritten and counted in the commit message; roadmap 4.13),
#     data/manifest.jsonl (one line per transcript: metadata, watched-at list, sha256;
#     roadmap 4.10) is rewritten, and
#     data/ is committed with Oxen (data/cache.db is a hard link to the live cache), then
#     pushed if an Oxen remote is configured. The manifest is only rewritten on a run
#     that adds transcripts (the early exits below skip it), so newly imported watch
#     events reach it with the next fetch.
#
# Run by hand: scripts/daily-transcripts/run.sh   (BATCH=3 for a smaller run)
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
BATCH="${BATCH:-15}"
MODEL="claude-sonnet-5-5"

fail() {
    echo "FAILED: $*" >&2
    osascript -e "display notification \"$*\" with title \"yanger daily transcripts failed\"" || true
    exit 1
}
trap 'fail "line $LINENO exited with status $?"' ERR
# The cache yanger itself uses ($YANGER_CACHE_DIR, else config.yaml's cache.directory, else
# ~/.cache/yanger), asked of yanger so this script and the TUI/MCP never diverge.
CACHE_DB="$("$REPO/.venv/bin/python" -I -c 'from yanger.cache import default_cache_dir; print(default_cache_dir())')/cache.db"

echo "=== $(date '+%F %T') daily transcripts (batch $BATCH, $MODEL)"
cd "$REPO"
[ data/cache.db -ef "$CACHE_DB" ] ||
    fail "data/cache.db is not a hard link to $CACHE_DB (cache recreated?); re-link: ln -f $CACHE_DB data/cache.db"

final_count() {
    sqlite3 "$CACHE_DB" "SELECT count(*) FROM video_transcripts WHERE fetch_status IN ('SUCCESS','NOT_AVAILABLE')"
}
# The batch's filters (roadmap 4.7), used by both the prompt and remaining().
FILTERS='["skip_shorts","skip_music"]'
# History videos the batch can still fetch: no final transcript status and not excluded by
# FILTERS (the batch's own rule), so Shorts and music never keep the backfill "unfinished".
# No History playlist exits 1 (LookupError), which the ERR trap reports.
remaining() {
    "$REPO/.venv/bin/python" -I -c '
import json, sys
from pathlib import Path
from yanger.mcp_server import history_backfill_left
print(history_backfill_left(Path(sys.argv[1]), json.loads(sys.argv[2])))' "$CACHE_DB" "$FILTERS"
}

left=$(remaining)
if [ "$left" -eq 0 ]; then
    echo "backfill complete: every History video has a final transcript status or is a Short or music"
    exit 0
fi
before=$(final_count)
history_id=$(sqlite3 "$CACHE_DB" "SELECT 'virtual_' || id FROM virtual_playlists \
    WHERE title = 'History (Imported)' AND is_active = 1")
[ -n "$history_id" ] && [ "$(wc -l <<<"$history_id")" -eq 1 ] ||
    fail "expected one active 'History (Imported)' playlist in $CACHE_DB, found: ${history_id:-none}"

PROMPT="You can use yanger's MCP tools, which manage a person's YouTube library. \
Task: grow their local transcript collection from their watch history, the imported \
playlist 'History (Imported)', id $history_id. Call batch_fetch_transcripts on that \
id once, with limit $BATCH, order_by \"score\" and filter $FILTERS: \
it skips videos that already have a transcript and fetches the highest-priority rest. \
Finish with a short report: the video IDs you fetched, any failures with their \
reasons, how many videos in the history still lack a transcript, and the result's \
queue counts (excluded, unknown) and every queue warning."
MCP_CONFIG="{\"mcpServers\":{\"yanger\":{\"command\":\"$REPO/.venv/bin/yanger\",\"args\":[\"mcp\"]}}}"
# Only tools that need no YouTube sign-in.
ALLOWED="mcp__yanger__batch_fetch_transcripts,mcp__yanger__get_transcript"

# Neutral cwd: keep this repo's hooks and CLAUDE.md out of the test run. No built-in
# tools (--tools ""); only the read/transcript MCP tools are allowed.
# The batch pauses 8-40 s between fetches (transcripts.fetch_gap_*), so one call can take
# about ten minutes; MCP_TOOL_TIMEOUT (ms) keeps the client from giving up on it.
(cd "$HOME/.yanger" && MCP_TOOL_TIMEOUT=1800000 claude -p "$PROMPT" --model "$MODEL" \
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
echo "verified: transcripts with a final status $before -> $after (+$added); $(remaining) History videos left to fetch"
[ "$added" -gt 0 ] || fail "the agent run finished but no new transcripts were cached"

# -u keeps stdout in order with stderr through the tee; tee keeps it in the log on failure.
export_out=$("$REPO/.venv/bin/python" -I -u "$REPO/scripts/daily-transcripts/export_new.py" \
    "$CACHE_DB" "$REPO/data/transcripts" "$REPO/data/manifest.jsonl" | tee /dev/stderr)
rewrote=$(sed -n 's/^rewrote \([0-9][0-9]*\) stale .*/\1/p' <<<"$export_out")
[ -n "$rewrote" ] || fail "export_new.py printed no rewrite count"

# Fold the WAL into cache.db so the committed file is complete on its own.
sqlite3 "$CACHE_DB" "PRAGMA wal_checkpoint(TRUNCATE);" >/dev/null
oxen add data .oxenignore
oxen commit -m "transcripts $(date +%F): +$added, $rewrote stale rewritten ($MODEL via yanger MCP)"
if [ -n "$(oxen remote)" ]; then
    oxen push
else
    echo "no Oxen remote configured: committed locally, not pushed"
fi
echo "=== done"
