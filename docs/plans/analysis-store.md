# Plan: one store for per-video analyses, and a nightly distill (H.4, 4.6)

A plan only: no code is written by it. It covers two roadmap items that share one table, and
ends with a build order in which every step names its tests.

## Vocabulary

| Term | Meaning |
|---|---|
| **H.3** | Done. The opt-in MCP tool `run_custom_command`: an agent runs one of the user's configured shell commands (`commands:` in config.yaml) on up to 5 videos and gets the captured output back. |
| **H.4** | This plan. Save a command's or a pattern's output as an **analysis** keyed to the video, return saved ones through a new MCP tool `get_analysis`, and keep TUI-run and MCP-run results in one store. Roadmap deps: H.3. |
| **H.5** | Todo. Claude Skill / slash commands and LLM chaining over the registry; deps H.4. |
| **4.1** | Done. `watch_events`: one row per watch from Google Takeout (`video_id`, `watched_at` ISO UTC seconds, `title`, `channel_title`, `channel_id`, `is_ad`), primary key `(video_id, watched_at)`, so a rewatched video has several rows. Empty on a cache until `yanger takeout` is re-run. |
| **4.2** | Todo (a sibling chain is building it). `yanger table`: flat SQL views over videos, watches and channels. |
| **4.3** | Todo. `yanger digest --since 30d`: a Markdown report of hours watched, top channels, topic clusters, notable claims and questions to revisit; the last three come from 4.6. |
| **4.4** | Done. FTS5 (SQLite full-text) search over transcript segments; `transcript_fts_state.fetched_at` records which transcript fetch each index was built from. |
| **4.5** | Todo (a sibling chain is building it). Obsidian export: one Markdown note per video. |
| **4.6** | This plan. An `analyses` table keyed by (video_id, pattern, model, prompt hash), and a nightly **distill** step that writes a summary, key claims, topics and entities per video, exported beside the transcript. Roadmap deps: none (this plan proposes H.4). |
| **4.9** | Todo (a sibling chain is building it). Corpus-level MCP tools, among them `get_video` (metadata, transcript status and analyses in one call). |
| **4.10** | Done. `data/manifest.jsonl` plus `data/transcripts/<id>.json/.txt`, written by `scripts/daily-transcripts/export_new.py`; `yanger import-transcripts` rebuilds the cache from them. |
| **4.13** | The nightly export rewrites a stale transcript export (one whose file no longer matches the cache) instead of failing, and counts the rewrites in the Oxen commit. Was proposal S33. |
| **Fabric** | An external CLI (`fabric --pattern <name>`) that runs a named prompt, a **pattern**, over stdin. Patterns live in `~/.config/fabric/patterns/<name>/system.md`. |
| **MCP sampling** | The MCP client runs a prompt on its own model for the server (`create_message`). The client chooses the model; the server can only send a hint, and the reply names the model actually used (`r.model`). |
| **Prompt hash** | sha256 of the exact prompt text that produced an output, so an edited prompt is a different analysis. |
| **Distill** | This plan's name for the 4.6 per-video record: summary, key claims, topics, entities, questions. Stored as pattern `yanger:distill`. |
| **Oxen** | The data-versioning tool that commits `data/` each night. `data/cache.db` is a hard link to the live cache. |

## 1. What writes results today

| Producer | Where | What it keeps today |
|---|---|---|
| MCP `fabric_analyze` | `mcp_server.py` `_fabric_analyze` (around line 2500) | Nothing. Each call re-runs Fabric (a 120 s subprocess) or an MCP sampling request and returns the text. The sampling result carries `sampled_model` = `r.model` (line 1251), the model the client actually ran, which usually differs from the `model` hint the caller passed. |
| MCP `fabric_analyze_batch` | `_fabric_analyze_batch` (around line 2674) | Nothing; it fans out to `_fabric_analyze` (sampling one at a time, Fabric with bounded concurrency). |
| MCP `run_custom_command` (H.3) | `_run_custom_command` (line 1310) | Nothing. `run_command_capture` (core/custom_command.py) captures stdout/stderr; the tool truncates each to `max_output_chars` and returns it. A batch-mode command runs once for all ids, so its output belongs to no single video. |
| TUI `:run <name>` | `app.py` `handle_run_command` / `run_custom_command` (line 2304) | Nothing, and nothing is captured: `run_command` runs the shell command inside `suspend()` with the terminal as stdout, so interactive tools (mpv, a pager, `fabric -sp`) stream to the screen. |
| Nightly job | `scripts/daily-transcripts/run.sh` | Transcripts only. `claude -p` (`MODEL="claude-sonnet-5-5"`) drives yanger's MCP tools to fetch 15 transcripts; the script verifies by counting rows, then `export_new.py` writes `data/transcripts/` and `data/manifest.jsonl`, and Oxen commits `data/`. |

Facts the design leans on:

- `PersistentCache` migrates by `PRAGMA user_version` over the ordered tuple `_MIGRATIONS`
  (cache.py, around line 141); each step must be idempotent. Four exist today.
- `video_transcripts.fetched_at` changes when a transcript is re-fetched; 4.4 already uses it
  to detect a stale index. Analyses use it the same way.
- `export_new.py` and `import_transcripts` both treat any `data/transcripts/*.json` that the
  manifest does not list as `unlisted` and exit 1. **Analysis files therefore cannot live in
  `data/transcripts/`**; they go in a sibling folder, `data/analyses/`.
- In the MCP server `self.cache` is `None` until a tool builds it (line 181; `_get_transcript`
  builds it lazily). `_resource_cache()` (line 879) returns the tools' cache, or a cache-only
  one without the startup cleanup, and never authenticates.

## 2. Design summary

One table, `analyses`, holds every successful output: Fabric and sampling results from MCP,
custom-command output from MCP and the TUI, and the nightly distill. A second small table,
`analysis_failures`, holds only failures that are the video's fault (the distill's
`bad_json`). A view, `current_distill`, gives exactly one distill row per video, and every
reader of distills reads that view. `get_analysis` reads the table; `yanger distill` writes the
distill; `yanger export-analyses` writes `data/analyses/<id>.json`.

## 3. Schema and migration

One new migration, appended to `_MIGRATIONS` with the next free number at build time (v5
today; the sibling chain building 4.2 may take v5 first, so do not hard-code it: tests assert
`SCHEMA_VERSION == len(_MIGRATIONS)` and that the objects exist).

```sql
CREATE TABLE IF NOT EXISTS analyses (
    id INTEGER PRIMARY KEY,
    video_id TEXT NOT NULL,
    pattern TEXT NOT NULL,          -- Fabric pattern name, 'cmd:<name>', or 'yanger:distill'
    model TEXT NOT NULL DEFAULT '', -- the model REQUESTED ('' = backend default); part of the key
    prompt_hash TEXT NOT NULL,      -- sha256 of the prompt / command template (section 3.2)
    backend TEXT NOT NULL,          -- 'fabric' | 'sampling' | 'command' | 'claude'
    origin TEXT NOT NULL,           -- 'mcp' | 'tui' | 'nightly' | 'cli'
    model_used TEXT,                -- what actually ran (sampled_model, claude's model id); NOT in the key
    output TEXT NOT NULL,           -- raw text, capped at ANALYSIS_MAX_STORED_CHARS = 200000
    output_json TEXT,               -- parsed JSON, distill only
    truncated INTEGER NOT NULL DEFAULT 0,  -- input transcript or stored output was cut
    stop_reason TEXT,               -- sampling stopReason, when known
    cost_usd REAL,                  -- when the backend reports it (claude -p does)
    transcript_fetched_at TEXT,     -- video_transcripts.fetched_at the output was built from; NULL if none
    created_at TEXT NOT NULL,       -- ISO-8601 UTC seconds, the format of watch_events.watched_at
    UNIQUE (video_id, pattern, model, prompt_hash)
);
CREATE INDEX IF NOT EXISTS idx_analyses_video ON analyses(video_id, created_at);

CREATE TABLE IF NOT EXISTS analysis_failures (   -- per-video failures only (section 5.4)
    video_id TEXT NOT NULL,
    pattern TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    kind TEXT NOT NULL,             -- 'bad_json' today
    attempts INTEGER NOT NULL,
    last_error TEXT,
    last_attempt_at TEXT NOT NULL,
    PRIMARY KEY (video_id, pattern, prompt_hash)
);

CREATE VIEW IF NOT EXISTS current_distill AS
SELECT * FROM (
    SELECT a.*, ROW_NUMBER() OVER (PARTITION BY a.video_id
                                   ORDER BY a.created_at DESC, a.id DESC) AS rn
    FROM analyses a WHERE a.pattern = 'yanger:distill'
) WHERE rn = 1;
```

### 3.1 Why these choices

- **Only successes go in `analyses`.** There is no `status` column, so no reader can forget to
  filter on it. MCP callers keep getting errors in the tool response, as today.
- **`model` in the key is the model requested, not the one that ran.** Under MCP sampling the
  caller's `model` is only a hint; the client answers with its own id (`sampled_model`, often a
  dated variant). Keying on the requested model means a second call with the same hint finds
  the first call's row. `model_used` records what actually ran, for display and audit.
- **Re-running the same key replaces the row** (`INSERT ... ON CONFLICT DO UPDATE`), so a
  re-fetched transcript or a `refresh` leaves one current row per key, not a pile.
- **Old prompt hashes and old models stay** as separate rows (the roadmap's key asks for
  this). That is why readers must not read distill rows straight from `analyses`:
  `current_distill` returns **one row per video**, the newest. When a prompt or model changes,
  each video keeps its old distill until the nightly job re-makes it (section 5.2), and then
  the new row wins by `created_at`.
- **Staleness is computed, not stored.** A row is stale when its `transcript_fetched_at IS NOT`
  the video's current `video_transcripts.fetched_at`. `clear_transcript_cache` does not delete
  analyses; they become stale.
- The view is fixed DDL: changing it later takes a new migration that runs
  `DROP VIEW IF EXISTS` and re-creates it.

### 3.2 Prompt hash per producer

| Producer | `pattern` | `prompt_hash` input |
|---|---|---|
| fabric_analyze, sampling | pattern name | `system.md` text (plus `user.md` if present) |
| fabric_analyze, local Fabric | pattern name | the same files if readable under `_fabric_patterns_dir()`; otherwise the string `fabric:<pattern>`, and the response says `prompt_hash_source: "name_only"` (an edit to a pattern Fabric keeps elsewhere is then not detected) |
| custom command | `cmd:<name>` | the command template |
| distill | `yanger:distill` | the distill prompt text plus `DISTILL_SCHEMA_VERSION` |

### 3.3 Cache methods (cache.py)

- `save_analysis(**fields) -> int`: upsert on the unique key; sets `created_at` to now.
- `find_analysis(video_id, pattern, model, prompt_hash) -> dict | None`: the row only if its
  `transcript_fetched_at IS` the current `fetched_at` (a re-fetched transcript is a miss).
- `list_analyses(video_id, pattern=None, limit=10) -> (rows, total)`: newest first, each with a
  computed `stale` flag.
- `distill_candidates(prompt_hash, limit, max_attempts) -> (rows, counts)` (section 5.2).
- `record_analysis_failure(video_id, pattern, prompt_hash, kind, error)`: increments attempts.
- `current_distill_rows(video_ids=None)`: for export and readers.

## 4. H.4: write paths and `get_analysis`

### 4.1 `fabric_analyze` (both backends) and `fabric_analyze_batch`

1. Resolve the backend and load the prompt as today; compute `prompt_hash`.
2. Unless `refresh: true` (a new optional argument, default false), call
   `find_analysis(video_id, pattern, model or '', prompt_hash)`. A hit returns the stored
   output with `cached: true`, `created_at` and `model_used`, and runs nothing.
3. On a miss, run as today. On success, `save_analysis(..., origin='mcp', model=model or '',
   model_used=sampled_model if sampling else model, transcript_fetched_at=<fetched_at of the
   transcript just read>)` and return `cached: false, saved: true`. Errors are returned as
   today and save nothing.
4. The store handle: writes call a new `_write_cache()` that builds `self.cache` lazily
   (`PersistentCache()`), as `_get_transcript` already does. Never guard a save with
   `if self.cache:`, which would skip saves on a fresh server without a word. A save that
   raises `sqlite3.Error` still returns the result, with `saved: false` and `save_error`.
5. `fabric_analyze_batch` goes through `_fabric_analyze`, so it reuses and saves per video; each
   result entry gains `cached`, and the summary gains `cached_count`.

`_get_transcript` returns `fetched_at` alongside the text (an extra key; current callers
ignore it).

### 4.2 Custom commands: MCP and TUI

- **Opt-in per command:** a long-form command gains `save: true`
  (`commands: {summarize: {run: "...", save: true}}`). Most commands (open in mpv, download)
  print logs nobody wants as an analysis. `CommandSpec` gains `save: bool = False`, parsed in
  `load_command_registry`; an env-var command (`YANGER_CMD_*`) cannot set it.
- **MCP `run_custom_command`:** for a `save: true` command in per-video mode, each run with
  `returncode == 0` and not `timed_out` is saved (`pattern='cmd:<name>'`, `backend='command'`,
  `origin='mcp'`, `model=''`, output = full stdout up to the stored cap, not the
  `max_output_chars` copy). Each result entry gains `saved: true|false` and, when false, a
  `save_skipped` reason (`nonzero_exit`, `timed_out`, `batch_mode`, `save_error`).
- **Batch mode is not saved:** one output covers many videos, so it belongs to none. The
  response says so (`save_skipped: batch_mode`), never silently.
- **TUI `:run`:** a `save: true` command runs through a new `run_command_tee(cmd, stdin)` that
  copies the child's stdout to the terminal line by line while collecting it, so the user still
  sees it stream. Commands that need a real TTY on stdout (pagers, curses tools) degrade under
  tee, which is why saving is opt-in. After the run the status bar reports
  `'<name>' finished (N video(s)); saved M analyses`, or names the runs not saved, with every
  user string passed through `escape_markup` (Textual parses `[..]` as markup).
- No reuse for commands: they may have side effects, so they always run; from this path the
  store is write-only.

### 4.3 `get_analysis` (new MCP tool, no auth)

Arguments: `video_id` (required, validated with `is_valid_video_id`), `pattern` (optional
filter), `limit` (default 10, max 50), `max_chars` (per output, default 20000; 0 = whole).
It reads through `_resource_cache()`, is added to `no_auth_tools`, and never runs a model.

It returns `{video_id, count, total, analyses: [{pattern, model, model_used, backend, origin,
prompt_hash, created_at, transcript_fetched_at, stale, truncated, output, output_json,
output_truncated}], distill: <current_distill row or null>}`. `total` shows how many rows exist
beyond `limit`, so old prompt-hash rows cannot flood a response.

With nothing stored for the video it returns `count: 0` and a `message` naming the remedies
("Run fabric_analyze, a custom command with save: true, or wait for the nightly
`yanger distill`"). An empty answer is never a bare `[]`.

## 5. 4.6: the nightly distill

### 5.1 `yanger distill` (new CLI command)

```
yanger distill [--batch 15] [--max-usd 1.00] [--model M] [--video ID ...]
               [--retry-failed] [--dry-run]
```

Per selected video: read the transcript (cut at `DISTILL_MAX_CHARS = 60000`, recording
`truncated`), prepend title and channel when known, and run the model through an injectable
runner. The default runner is `claude -p "<distill prompt>" --model $DISTILL_MODEL --tools ""
--strict-mcp-config --output-format json`, run from the neutral cwd `$HOME/.yanger` as run.sh
does, with the transcript on stdin. It reads `result`, `total_cost_usd` and the model id from
the JSON envelope (verify the envelope's field names with one real run at build time). The
model's `result` must parse as:

```json
{"summary": "<= 120 words",
 "key_claims": [{"claim": "...", "at_seconds": 123}],
 "topics": ["lowercase noun phrase"],
 "entities": [{"name": "...", "type": "person|org|product|place|work|concept"}],
 "questions": ["a question worth revisiting"]}
```

Limits: claims <= 8, topics <= 6, entities <= 15, questions <= 3; a Markdown code fence around
the JSON is stripped. A valid result is saved with `pattern='yanger:distill'`,
`backend='claude'`, `origin='nightly'` (or `'cli'` when run by hand), `output_json` and
`cost_usd` set.

### 5.2 Which videos, in what order

A video is a candidate when it has a SUCCESS transcript and **no distill row built from its
current transcript under the current prompt**:

```sql
SELECT t.video_id, t.fetched_at, MAX(w.watched_at) AS last_watched
FROM video_transcripts t
LEFT JOIN analyses a
       ON a.video_id = t.video_id AND a.pattern = 'yanger:distill'
      AND a.prompt_hash = :prompt_hash
      AND a.transcript_fetched_at IS t.fetched_at   -- a re-fetch makes the video a candidate again
LEFT JOIN analysis_failures f
       ON f.video_id = t.video_id AND f.pattern = 'yanger:distill'
      AND f.prompt_hash = :prompt_hash
LEFT JOIN watch_events w ON w.video_id = t.video_id AND w.is_ad = 0
WHERE t.fetch_status = 'SUCCESS' AND a.id IS NULL
  AND (f.attempts IS NULL OR f.attempts < :max_attempts)
GROUP BY t.video_id
ORDER BY EXISTS (SELECT 1 FROM analyses x WHERE x.video_id = t.video_id
                 AND x.pattern = 'yanger:distill'),   -- never-distilled first, then stale
         last_watched DESC NULLS LAST, t.fetched_at DESC
LIMIT :batch;
```

- **The model is not in the selection.** Changing `DISTILL_MODEL` applies to videos distilled
  from then on; it does not re-distill the backlog (Q6). A prompt change or a re-fetched
  transcript does (Q7, Q8), at most `--batch` a night, never-distilled videos first.
- **Empty `watch_events`** (a cache that has not re-run `yanger takeout`): the order falls back
  to `fetched_at`, and the command prints
  `watch_events is empty: ordering by transcript fetch time; run 'yanger takeout' to order by watch time`.
- With nothing to do it prints `nothing to distill: N of N transcripts have a current distill`
  and exits 0.

### 5.3 Cost and rate limits

- Sequential, one video at a time; per-call timeout 180 s.
- `--batch` (default 15, the transcript batch, so the distill keeps pace with new transcripts)
  and `--max-usd` (default 1.00): the run stops before the next call once the summed
  `cost_usd` reaches the cap, and says so.
- Transcripts are cut at 60,000 characters (about 15k tokens); the row is marked `truncated`.
- After **2 consecutive infrastructure failures** (section 5.4) the run stops: an outage or a
  rate limit is not worth spending the rest of the batch on.
- The run ends with one summary line: `distilled N; failed: bad_json B, llm_error L,
  timeout T, rate_limited R; spent $X; K candidates left`.

### 5.4 Failure kinds: per-video versus infrastructure

| Kind | Whose fault | Effect |
|---|---|---|
| `bad_json` | the video (the model cannot produce the schema for this transcript) | `analysis_failures.attempts += 1`; the video is skipped once `attempts >= 3` (Q13), until `--retry-failed` resets it |
| `llm_error`, `timeout`, `rate_limited` | infrastructure (outage, quota, network) | **no per-video row and no attempt counted**; counted in the summary and the exit code |

The split matters because the selection order is stable: the same newest videos come first
every night. If an outage counted against them, three bad nights would retire those videos
for good. With infrastructure failures uncounted, they are simply first in line again.

Exit code: 0 when every attempted video was distilled or there was nothing to do; 1 when any
failure of either kind occurred (the successes are still saved and exported).

### 5.5 Running it nightly: `scripts/daily-transcripts/distill.sh`

run.sh cannot simply gain a distill step at its end. Its `trap 'fail ...' ERR` (line 31) and
`fail` exit on the first error; the `claude -p` pipe exits 1 when the agent errs; the
"backfill complete" branch (line 52) exits 0 before any later step; and "no new transcripts"
fails the run. Each of those would skip the distill, and the distill has a backlog worth
working through on nights when no transcript was fetched. So the distill is its own script and
its own launchd job (Q10). Outline:

1. `set -uo pipefail` with **no** ERR trap, so each step's status is collected rather than
   ending the script.
2. Take the lock `$HOME/.yanger/nightly.lock` (a `mkdir` lock, waiting up to 60 minutes); fail
   loudly if run.sh still holds it.
3. `yanger distill --batch ${DISTILL_BATCH:-15} --max-usd ${DISTILL_MAX_USD:-1.00}`, keeping its
   exit status instead of exiting.
4. `yanger export-analyses data/analyses`; a failure here fails the script at once.
5. If `data/analyses` changed, add and commit it with Oxen (`analyses <date>: +N`), and push if
   a remote is configured, as run.sh does.
6. If step 3's status was non-zero, fail now: macOS notification and exit 1, as run.sh's
   `fail` does.

- It runs at 04:30 (run.sh runs at 03:00). Both scripts take the same lock so two Oxen commits
  never overlap; run.sh gains only the lock, an edit to a file the watch-data chain owns now, so
  it lands after that chain merges.
- Successes are exported and committed even when some videos failed; the failure is raised
  after.
- `data/cache.db` is a hard link to the live cache, so the analyses are also in the committed
  cache; the JSON files are the readable, diffable copy.

## 6. Export beside the transcripts

`yanger export-analyses DIR` writes `DIR/<video_id>.json` for each `current_distill` row:

```json
{"video_id": "...", "title": "...", "channel": "...",
 "pattern": "yanger:distill", "model": "...", "model_used": "...", "prompt_hash": "...",
 "transcript_fetched_at": "...", "created_at": "...", "stale": false, "truncated": false,
 "summary": "...", "key_claims": [], "topics": [], "entities": [], "questions": []}
```

- `DIR` is `data/analyses/`, a sibling of `data/transcripts/`, not inside it: both
  `export_new.py` and `import-transcripts` fail on any `transcripts/*.json` the manifest does
  not list (`unlisted`).
- A file is rewritten when its row changed (new prompt, new transcript), as transcript
  exports are (roadmap 4.13); Oxen keeps the old version. The command
  prints `written W, unchanged U` and exits 1 naming any file it could not write.
- Only the distill is exported (Q11); other analyses stay in the cache, and so in the committed
  `data/cache.db`.
- Importing analyses back from JSON is out of scope: the committed cache already restores them.

## 7. Readers: 4.9, 4.2 and 4.3

Every reader of distills reads `current_distill` (one row per video), never `analyses`
directly.

- **4.9 `get_video`** adds `distill` (the `current_distill` row's JSON fields plus `stale`, or
  `null`) and `analyses` (a list of `{pattern, created_at, stale}` from `list_analyses`, without
  outputs; `get_analysis` fetches them). If 4.9 merges before this work, the addition is build
  step 8.
- **4.2 views** gain `video_distill` (`video_id, summary, topics, created_at, stale`) on
  `current_distill`, so `yanger table videos --columns +summary,+topics` joins one row per
  video.
- **4.3 digest** counts over **distinct videos watched in the window**, through a semi-join, so
  a rewatch (several `watch_events` rows) does not multiply a video's topics:

  ```sql
  SELECT j.value AS topic, COUNT(DISTINCT d.video_id) AS videos
  FROM current_distill d, json_each(d.output_json, '$.topics') j
  WHERE d.video_id IN (SELECT video_id FROM watch_events
                       WHERE is_ad = 0 AND watched_at >= :since)
  GROUP BY topic ORDER BY videos DESC;
  ```

  Claims and questions are read the same way. The digest prints its coverage
  (`distilled D of W videos watched in the window`) and says
  `no watch events in the window; run 'yanger takeout'` when `watch_events` is empty.

## 8. Should 4.6 take `deps: H.4`?

Yes. 4.6's table, write helper and reader (`get_analysis`) are H.4's; 4.6 adds one producer
(`yanger distill`), an export and a nightly script. Built in the other order, 4.6 would create
the table alone and H.4 would then retrofit the key and the reuse rules. H.4's own dep, H.3, is
done, so nothing new waits.

## 9. Decisions for a person (each with the default taken if nobody rules)

| # | Question | Recommended default |
|---|---|---|
| Q1 | Should `fabric_analyze` reuse a saved result for the same video, pattern, requested model, prompt and transcript instead of re-running? | Yes, with `refresh: true` to force a run; the response says `cached: true`. |
| Q2 | Save every custom command's output, or only commands marked `save: true`? | Only `save: true`. |
| Q3 | How does the TUI capture a `save: true` command that it streams to the terminal today? | Tee: stream to the screen and collect; TTY-needing tools should not set `save`. |
| Q4 | Save batch-mode command output? | No; the response says `save_skipped: batch_mode`. |
| Q5 | Which model backend runs the distill? | `claude -p` (already authenticated for the nightly job; reports cost for the budget cap). Alternative: local Fabric with a `yanger_distill` pattern (no cost reporting). |
| Q6 | Which model, and does changing it re-distill the backlog? | `DISTILL_MODEL` defaults to run.sh's `claude-sonnet-5-5`; a cheaper model is the obvious first change. A model change applies to new distills only. |
| Q7 | Does an edited distill prompt re-distill every video? | Yes, at most `--batch` a night, never-distilled videos first; old rows serve until replaced. |
| Q8 | Does a re-fetched transcript re-distill its video? | Yes (the selection joins on `transcript_fetched_at`); until then the old distill is served with `stale: true`. |
| Q9 | Nightly caps? | 15 videos, $1.00, 60,000 transcript characters per video; stop after 2 consecutive infrastructure failures. |
| Q10 | Distill as its own script and launchd job, or a step inside run.sh? | Its own `distill.sh` at 04:30, sharing a lock with run.sh. |
| Q11 | Export format, and what to export? | `data/analyses/<id>.json`, the current distill only. |
| Q12 | Save failed MCP analyses? | No; errors are returned to the caller as today. |
| Q13 | How many `bad_json` attempts before a video is skipped? | 3; `yanger distill --retry-failed` resets. |
| Q14 | Keep rows from old prompts and models? | Keep (small text); a prune command can come later if the table grows. |
| Q15 | Add `deps: H.4` to 4.6? | Yes (section 8). |

## 10. Build order

Each step ends with its tests passing
(`UV_PYTHON=3.14 uv run --extra dev pytest -q -p no:cacheprovider <files>`). Tests use
`tmp_path` caches, fake runners and fake MCP sessions, with small synthetic rows, and never call
YouTube or a model.

1. **Migration and cache methods** (cache.py).
   Tests, new `tests/test_analyses_store.py` plus a case in `tests/test_cache_migrations.py`:
   a db at the previous `user_version` gains both tables and the view; re-running the migration
   is a no-op; `save_analysis` with the same key replaces the row; a different requested model
   or prompt hash adds a row; `find_analysis` misses after the transcript's `fetched_at`
   changes; `list_analyses` honours `limit` and reports `total`; **`current_distill` returns one
   row per video when two prompt hashes exist** (the newer one).
2. **`fabric_analyze` saves and reuses** (mcp_server.py; H.4).
   Tests, new `tests/test_mcp_analyses.py` (fakes as in `tests/test_mcp_sampling.py`):
   a save on a fresh server whose `self.cache` is `None`; a second call returns `cached: true`
   and starts no subprocess or sampling request; `refresh: true` re-runs; **with sampling, a
   call whose model hint differs from the returned `sampled_model` is reused on the second call
   and leaves one row** (`model` = hint, `model_used` = returned id); a re-fetched transcript is
   not reused; an error saves nothing; `fabric_analyze_batch` reports `cached_count`.
3. **`get_analysis`**.
   Tests in `tests/test_mcp_analyses.py`: listed and callable without auth (`_ensure_auth`
   never called); an empty store returns `count: 0` and the remedy message; `limit` and
   `total`; the `max_chars` truncation flag; the `stale` flag; an invalid id is an error.
4. **Custom commands with `save: true`** (core/custom_command.py, mcp_server.py, app.py).
   Tests: `tests/test_custom_command.py` (parse `save`, default false, env commands cannot set
   it); `tests/test_mcp_custom_command.py` (a per-video success is saved with its full output;
   non-zero, timed-out and batch runs are not, each with its `save_skipped` reason);
   `tests/test_run_command_app.py` (TUI tee: output reaches the terminal stream and the store;
   the status line counts saves; a name containing `[x]` is escaped).
5. **`yanger distill`** (new module `src/yanger/distill.py`, a cli.py command).
   Tests, new `tests/test_distill.py`, with a fake runner: never-distilled videos come first;
   **a re-fetched transcript (new `fetched_at`) makes its video a candidate again**; a changed
   prompt hash does too; a changed model does not; **an `llm_error` writes no
   `analysis_failures` row and increments no attempts, two consecutive ones stop the run with
   exit 1, and after three such nights the same videos are still selected**; `bad_json`
   increments attempts, the video is skipped at 3, and `--retry-failed` resets it; the budget
   cap stops before the next call; empty `watch_events` prints the fallback note; nothing to do
   exits 0 with its message.
6. **`yanger export-analyses`**.
   Tests, new `tests/test_analysis_export.py`: one file per `current_distill` row in
   `data/analyses/` and none in `transcripts/`; an unchanged row is not rewritten; a changed
   row is; a stale row says `stale: true`; an unwritable directory exits 1 naming the file.
7. **`scripts/daily-transcripts/distill.sh`** and the lock in run.sh, after the watch-data
   chain (which owns run.sh now) has merged.
   Tests: `bash -n` on both scripts; one run against a sandbox (`YANGER_CACHE_DIR` and `REPO`
   in a `mktemp -d`, a stub `yanger` on `PATH` whose `distill` exits 1) shows the export and
   commit still run and the script exits 1 with a notification line.
8. **Readers**: 4.9 `get_video` fields, the 4.2 `video_distill` view, and, when 4.3 is built,
   its topic, claim and question queries.
   Tests: `get_video` returns the `current_distill` row and the analysis list; **a digest over a
   video with two distill rows (two prompt hashes) and two watches in the window counts each of
   its topics once**; an empty `watch_events` gives the visible message.
9. **Docs**: a readme section on `get_analysis`, `save: true`, `yanger distill` and
   `export-analyses`.

## 11. Proposed roadmap edits (for a person to apply; this plan does not edit ROADMAP.md)

- 4.6: `deps: none` becomes `deps: H.4`, and its context gains `plan: docs/plans/analysis-store.md`.
- H.4: its context gains `plan: docs/plans/analysis-store.md`.
