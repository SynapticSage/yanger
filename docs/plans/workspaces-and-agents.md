# Plan: workspaces, reviewed pushes, and agents that reorganize the library

## Vocabulary

| term | meaning |
|---|---|
| live library | the user's real playlists on YouTube, changed through the YouTube Data API |
| workspace | a local-only draft of some playlists, stored in yanger's cache; editing it costs no quota and touches nothing on YouTube |
| base | the state of each playlist when the workspace copied it; the diff and the drift check compare against it |
| plan | the difference between a workspace and its base: the changes a push would make |
| push | applying an accepted plan to the live library, step by step, paced by quota |
| outbox | the queue of accepted steps not yet pushed; while it is non-empty, the local state leads and YouTube trails (section 3.5) |
| additive change | creates a playlist or adds/copies a video; destroys nothing already there |
| destructive change | a move, remove, rename or playlist delete |
| harness | an agent CLI that drives yanger's MCP tools: Claude Code, Codex, Pi |
| virtual playlist | today's local-only playlists (`virtual_playlists`/`virtual_videos` in the cache), such as History (Imported) |
| quota | YouTube's 10,000 units a day; an insert, delete or update costs 50 (`api_client.py` `QUOTA_COSTS`), so a move costs 100 |
| R1 | roadmap todo: `y T` runs a configured command on a cached transcript and copies the output |
| H.4 | roadmap todo: the analysis store (`docs/plans/analysis-store.md`) that saves command output per video |
| H.5 | roadmap todo: Claude skill, slash commands, LLM chaining and MCP prompts over the command registry |
| 2.12 | roadmap todo: persist or share the undo stack between the TUI and MCP |

## 1. Why

The aim is large, agent-made changes to a library that was never well organized:

- "Copy every video I have watched about X into a new playlist."
- "Gather the videos on this topic into a playlist, pull their transcripts and run command Y on them."
- "Propose a new organization for my library, and carry it out."

Most of these only add. Reorganizing also moves, removes and renames. The design lets both
happen at scale, but nothing reaches YouTube until the user has seen the result and accepted it.
Autonomy grows in steps, the way a shadow deployment does: plan only first, then accepted plans,
then wider permissions as the run log builds confidence.

## 2. What exists today, and why it is not enough

- **The MCP server already gives any harness this autonomy.** `yanger mcp` always registers
  `create_playlist`, `rename_playlist`, `delete_playlist`, `add_video`, `remove_video`,
  `move_video` and `copy_videos` (`src/yanger/mcp_server.py`). Only `run_custom_command` is
  opt-in (`MCPSettings.allow_custom_commands`).
- **Its confirmations fail open.** `delete_playlist` and `remove_video` ask only when the client
  supports elicitation; otherwise they proceed. The other five write tools never ask. The real gate
  is the harness's per-tool permission prompt, and "always allow `move_video`" allows any number
  of moves.
- **Undo does not outlive the process.** `OperationStack` (`src/yanger/operation_history.py`)
  is in memory, per MCP process (2.12 is unbuilt), so a headless run's changes cannot be undone
  once the harness exits.
- **Pieces to reuse:** virtual playlists and offline mode (local-only playlists already render
  in the miller view); bulk edit's preview and its deletion guard (`src/yanger/bulkedit.py`); the
  `Operation` classes; `batch_fetch_transcripts`, which stops at the first IP block; R1's
  `stdin: transcript`; H.4's store.

## 3. Design

### 3.1 Workspaces

- A workspace holds the desired state of the playlists it touches. On the first edit to a
  playlist it copies the playlist's items as the **base**, then records edits against that copy.
- New tables in the cache: `workspaces` (id, title, created_at, origin `tui|mcp|agent`, prompt,
  model, status `draft|accepted|pushing|pushed|abandoned|local`),
  `workspace_playlists` (workspace, playlist id or a new local id, title, base title,
  `keep_local`), and `workspace_items` (workspace playlist, video id, position, base position,
  title, channel). A migration adds them; nothing existing changes shape.
- **Editing a workspace uses the TUI's ordinary keys** (`dd`, `yy`, `pp`, `cw`, `gn`) while the
  workspace is open, with in-process undo. No API call, no quota.
- **A workspace may stay local forever** (`keep_local`): a study set such as "everything I watched
  on transformers" never needs to exist on YouTube.

### 3.2 The plan and the review view

The plan is computed, never written by hand: workspace minus base, as a list of steps
(`create_playlist`, `add`, `move`, `remove`, `rename`, `delete_playlist`), each with its quota cost.

The review view is the normal three-column view showing the workspace's final state, with a
diff overlay (ruled 2026-12-14: the user approved this scheme):

| mark | meaning |
|---|---|
| green | new playlist or added video |
| yellow | moved: shown at its destination, with a dimmed ghost at its old place |
| red, struck through | will be removed; still listed so it can be vetoed |
| blue `old → new` | renamed |
| normal | unchanged |

- A summary line: `+3 playlists · +214 adds · 12 moves · 0 removes · ~11,300 units (2 days)`.
- Keys: `space` keeps or drops the step under the cursor, or a whole playlist's steps; `a`
  accepts the kept steps; `Esc` leaves without pushing; one key toggles a flat list of steps for
  large plans.
- Search, filter and the preview pane (with transcripts) keep working, so "is this really a
  cooking video?" can be checked during review.

### 3.3 Permission tiers

Ruled 2026-12-14 by the user:

- **Additive steps:** plan, review, confirm. No warning.
- **Destructive steps:** allowed in a push only when yanger was started with
  `--dangerously-allow-full-control`. There is still a plan and an acceptance step. While the
  flag is on, the status bar says so for the whole session.
- Without the flag, destructive steps are shown in the review but cannot be kept; the summary
  says how many were held and why.

### 3.4 Push

- **Write-ahead log.** Each step is written as `pending` before its API call and marked
  `done` or `failed` after, with the API's ids (new playlist id, new playlist-item id). This
  log is the durable undo for pushed changes: undoing a push applies its inverse steps.
- **Undo is close, not exact.** Re-adding a removed video gives it a new playlist-item id and a
  new "added" date. The review says so next to every remove.
- **Drift check.** Before each playlist's steps, push re-reads that playlist (1 unit per 50
  items) and compares it with the base. A step whose premise changed (video already moved, playlist
  deleted) is skipped and named, never forced.
- **Quota.** Push prices the accepted plan against `check_quota` first, applies what today's
  quota allows, stops cleanly at the limit, and resumes the next day from the log. A playlist is
  capped at 5,000 videos; a plan that would exceed it is refused at review.
- **Failure is loud.** Every skipped or failed step is listed with its reason in the TUI and in
  the run log; a push never reports success with failures hidden.

### 3.5 An accepted workspace is the library the user sees while it syncs

Requested 2026-12-14. A large reorganization can take days to push, since the quota allows about
100 moves a day. The user lives in the finished organization from the moment they accept it,
not when YouTube catches up.

- **The reverse of a cache.** Today the cache trails YouTube: YouTube is the truth, the cache a
  copy. An accepted workspace flips that. The local state is the truth, and YouTube trails it
  through the push queue: a cache of actions rather than of data, like a write-back cache or an
  offline-first app's outbox.
- **The TUI shows the accepted state as the library.** Playlists and videos appear where the
  plan puts them, and everything works on them: browsing, search, transcripts, `y t`, `:run`.
  Each item carries a small sync mark: pushed, waiting, or failed (with its reason).
- **A progress bar that moves over days**, in the status bar and on a `:push` status screen:
  `Syncing "Library reorganization" · 1,240 / 4,300 steps · day 2 of ~4 · next batch after the
  quota resets (midnight Pacific, 6h 12m)`. The estimate uses the daily units the push may spend
  (below), and is recomputed as it goes.
- **The push leaves quota for everything else.** It spends at most the daily limit minus a
  reserve kept for browsing, `M` and `fetch-metadata` (default reserve 1,000 units; decision D6).
- **Who resumes it.** The TUI resumes the push when it starts and when the quota resets while it
  is open. `yanger push --resume` does the same headless, so the nightly job can run it
  (decision D7). Nothing pushes when nobody has asked; a push that is waiting says so.
- **Editing while it syncs.** An edit to an accepted workspace that touches steps not yet
  pushed amends the plan; the amendment is reviewed like any plan before it joins the queue.
  Steps already pushed are not rewritten; changing them is a new plan.
- **Conflicts with YouTube.** Someone may change a playlist on YouTube (the app, the website)
  during a multi-day push. The drift check (section 3.4) skips those steps and lists them on the
  status screen. The user can rebase the workspace onto YouTube's current state and review the
  remaining steps again.

### 3.6 The MCP server writes to a workspace by default

- `yanger mcp`'s write tools edit a workspace (one per MCP session, or one named by
  `--workspace`). The harness's run produces a plan; the user reviews it in the TUI and pushes.
- `yanger mcp --dangerously-allow-full-control` keeps today's direct writes, now logged
  write-ahead so they can be undone after the process exits.
- **This is a breaking change** for anyone who edits playlists through MCP today (decision D1).
- Transcript work stays safe: the agent reads cached transcripts and fetches only through
  `batch_fetch_transcripts`, which is paced and stops at the first IP block. Post-processing runs
  through R1's `stdin: transcript`; saved output goes to H.4's store.

### 3.7 `yanger agent "<prompt>"`

A thin launcher, after everything above:

1. creates a workspace titled from the prompt;
2. runs the harness headless against `yanger mcp --workspace <id>`, from a config template in the
   style of the `:run` registry (`agent.command`), Claude first:
   `claude -p {prompt} --strict-mcp-config --mcp-config {mcp_config} --allowedTools {tools}`,
   as `scripts/daily-transcripts/run.sh` already does;
3. prints the model, turns, cost and the plan summary, and says how to review it
   (`yanger --review <id>`, or a pending-workspace badge in the TUI).

Other harnesses are a config template, not code. A TUI `:agent` on marked videos can follow
the same path later.

## 4. Failure paths

| what fails | what happens |
|---|---|
| harness dies mid-run | the workspace keeps every edit made so far; its status stays `draft`; nothing reached YouTube |
| quota runs out mid-push | push stops at a logged step boundary; the TUI shows "N of M steps pushed, resumes after the quota resets" |
| live playlist changed since the base | the affected steps are skipped and listed; the user can rebase the workspace (refresh its base) and review again |
| API error on one step | the step is `failed` with the error; later independent steps continue; dependent steps (adds into a playlist whose creation failed) are skipped and named |
| yanger crashes mid-push | the `pending` row shows which step's outcome is unknown; resume re-reads that playlist before deciding |
| transcript fetch blocked | `batch_fetch_transcripts` stops and reports `IP_BLOCKED`; the agent's run summary names the videos left without transcripts |

## 5. Build order

1. **Workspaces:** tables, migration, open/close a workspace in the TUI, editing with the ordinary
   keys, `keep_local`. Useful alone: reorganize by hand offline.
2. **Review view:** the plan computation, the diff overlay, the summary line, keep/drop keys.
3. **Push:** write-ahead log, drift check, quota pricing and resume, the
   `--dangerously-allow-full-control` gate, undo of a push. The accepted workspace shown as the
   library with sync marks, the multi-day progress bar, `yanger push --resume`, and amendments
   (section 3.5).
4. **MCP staging:** write tools edit a workspace by default; the flag restores direct writes,
   logged.
5. **`yanger agent`:** the launcher, Claude only, from a config template.

Each step lands with tests that fail without it; steps 1 to 3 never call the real API in tests.

## 6. Decisions for a person (each with the default taken if nobody rules)

| # | Question | Default |
|---|---|---|
| D1 | Should `yanger mcp` write to a workspace by default, with the flag for direct writes (breaking), or stay direct with staging behind a flag? | Workspace by default (the user answered "yes" on 2026-12-14 to the question that offered this first; confirm) |
| D2 | Flag name | `--dangerously-allow-full-control`, on both `yanger` and `yanger mcp` |
| D3 | One workspace per MCP session, or one per harness run that the user names? | One per session; `--workspace` to share one |
| D4 | May a push run with no TUI review (for example from a scheduled job) once the run log shows a model doing well? | Not in this plan; a later autonomy step |
| D5 | Does H.5 absorb this plan, or does this plan get its own items with H.5 left for skills and prompts? | Own items; H.5 reuses `yanger agent` |
| D6 | How many daily units does a push leave for everything else? | 1,000 (a push spends at most 9,000 a day) |
| D7 | Does the nightly job resume pushes, or only the TUI and a manual `yanger push --resume`? | The TUI and the manual command only; the nightly job is added once a push has run cleanly by hand |

## 7. Proposed roadmap edits (for a person to apply)

One item per step in section 5, each depending on the one before, with this file as the plan.
