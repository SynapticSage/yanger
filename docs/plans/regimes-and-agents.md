# Plan: regimes, reviewed pushes, and agents that reorganize the library

## Vocabulary

| term | meaning |
|---|---|
| live library | the user's real playlists on YouTube, changed through the YouTube Data API |
| regime | a saved, local version of how the user's videos are organized: a set of playlists and their videos, stored in yanger's cache. Editing one costs no quota and touches nothing on YouTube. A user can keep several and switch between them |
| base | the state of each playlist when the regime was made; the diff and the drift check compare against it |
| plan | the difference between a regime and its base: the changes a push would make. yanger computes it; nobody writes it by hand |
| push | applying an accepted plan to the live library, step by step, paced by quota |
| outbox | the queue of accepted steps not yet pushed; while it is non-empty, the local state leads and YouTube trails (section 3.6) |
| additive change | creates a playlist or adds/copies a video; destroys nothing already there |
| destructive change | a move, remove, rename or playlist delete |
| harness | an agent CLI the user already trusts, such as Claude Code, Codex or Pi |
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
Autonomy grows in steps, the way a shadow deployment does: local regimes first, then accepted
pushes, then wider permissions as the run log builds confidence.

**The agent's safety comes from the harness, not from yanger.** Claude Code and its peers are
production tools with permission prompts, plan mode and a conversation the user steers. yanger
launches one, gives it read tools and one tool that proposes a regime, and does the part a model
should not: computing the diff, showing it, and pushing it.

## 2. What exists today, and why it is not enough

- **The MCP server already gives any harness direct write access.** `yanger mcp` always registers
  `create_playlist`, `rename_playlist`, `delete_playlist`, `add_video`, `remove_video`,
  `move_video` and `copy_videos` (`src/yanger/mcp_server.py`). Only `run_custom_command` is
  opt-in (`MCPSettings.allow_custom_commands`).
- **Its confirmations fail open.** `delete_playlist` and `remove_video` ask only when the client
  supports elicitation; otherwise they proceed. The other five write tools never ask. The real gate
  is the harness's per-tool permission prompt, and "always allow `move_video`" allows any number
  of moves.
- **Undo does not outlive the process.** `OperationStack` (`src/yanger/operation_history.py`)
  is in memory, per MCP process (2.12 is unbuilt).
- **An agent making 300 separate writes is the wrong shape** for a reorganization: hard to review,
  impossible to see whole before it happens, and stranded halfway when the quota runs out.
- **Pieces to reuse:** virtual playlists and offline mode (local-only playlists already render
  in the miller view); bulk edit's preview and its deletion guard (`src/yanger/bulkedit.py`); the
  `Operation` classes; `batch_fetch_transcripts`, which stops at the first IP block; R1's
  `stdin: transcript`; H.4's store; the launch line in `scripts/daily-transcripts/run.sh`.

## 3. Design

### 3.1 Regimes

- A regime holds the desired state of the playlists it names. Playlists it does not name stay as
  they are. When it is made, yanger copies each named playlist's current items as its **base**.
- **Status:** `local` (kept on this machine only), `proposed` (waiting for the user's review),
  `accepted` (its steps are in the outbox), `synced` (every step pushed), `abandoned`.
- **Several regimes, one outbox.** A user can keep many regimes and switch between them
  (`:regime`, a list with each one's status and size). Only one regime can be `accepted` at a time,
  because two pushing at once would fight over the same playlists. Viewing another regime does not
  touch the outbox.
- **The default regime** is the one yanger opens with: the accepted regime if there is one, else
  the one the user chose with `:regime default <name>`, else the live library.
- **A regime may stay local forever:** a study set such as "everything I watched on transformers"
  never needs to exist on YouTube.
- **Editing a regime uses the TUI's ordinary keys** (`dd`, `yy`, `pp`, `cw`, `gn`), with
  in-process undo. No API call, no quota.
- **Storage:** new tables in the cache, `regimes` (id, name, status, created_at, origin
  `tui|agent|cli`, prompt, model, harness), `regime_playlists` (regime, playlist id or a new local
  id, title, base title, `delete` flag) and `regime_items` (regime playlist, video id, position,
  base position). A migration adds them; nothing existing changes shape.

### 3.2 How an agent makes a regime: `propose_regime`

One MCP tool. The agent describes the end state; yanger works out the changes.

```
propose_regime(
  name: "Library reorganization",
  intent: "local" | "apply",
  note: "why, in a sentence or two",          # shown at the top of the review
  playlists: [
    {title: "Transformers", new: true, videos: ["id1", "id2", ...]},        # full desired list
    {playlist_id: "PL...", add: ["id3"], remove: ["id4"]},                   # or a delta, for big playlists
    {playlist_id: "PL...", rename: "Cooking: bread"},
    {playlist_id: "PL...", delete: true},
  ])
```

- **Deletion is never inferred.** A playlist the regime does not mention is unchanged; deleting
  one needs `delete: true`. Within a playlist given as a full list, the videos left out are removes,
  which are destructive and shown in red in the review.
- **A delta form** (`add`/`remove`) exists because listing a 3,000-video playlist in full costs an
  agent tens of thousands of tokens.
- **Validation, with no model involved:** every video id must be known to the cache; unknown ids
  are returned to the agent by name. A playlist over YouTube's 5,000-video limit is refused. A
  virtual playlist (History) can be a source but cannot be pushed to.
- **The reply is the plan summary**, such as `+3 playlists · +214 adds · 12 moves · 0 removes ·
  ~11,300 units (2 days)`, so the agent can tell the user what it proposed, and revise.
- **Calling it again with the same name revises the regime**, so the agent and the user can
  iterate in conversation ("leave the music alone") before anything is reviewed.
- **`intent` is a request, not a permission.** `local` saves the regime as `local`: nothing will be
  sent to YouTube, so no review is needed. `apply` saves it as `proposed`. Its steps enter the
  outbox only when the user accepts them in yanger's review view (section 3.4), whatever flags are
  set. The agent can never put steps in the outbox itself.
- **A command-line twin**, `yanger regime create --from-json <file>`, takes the same document, so a
  harness without MCP support can make regimes too. (I believe Pi leaves out MCP by design; this is
  unverified, and the twin covers it either way.)

### 3.3 `yanger agent "<prompt>"`: open the user's harness

1. **Reads the harness from config** and builds the launch command from a template, in the style
   of the `:run` registry:
   ```yaml
   agent:
     harness: claude
     command: 'claude {prompt} --mcp-config {mcp_config}'
   ```
   `{mcp_config}` is a file yanger writes for this run, pointing at
   `yanger mcp --profile regime`. Other harnesses are a different template, not code.
2. **Opens the harness interactively** in the user's terminal, with the prompt and a short preface:
   what yanger is, that the agent should finish with `propose_regime`, and what the quota allows.
   The user talks with the agent while it works; the harness's own permission prompts and plan
   mode apply.
3. **The regime profile** registers the read tools (list, search, transcripts from the cache,
   `batch_fetch_transcripts`, which is paced and stops at the first IP block), R1/H.4's transcript
   post-processing, and `propose_regime`. It registers none of the direct write tools, so the
   agent cannot change YouTube at all.
4. **When the harness exits**, `yanger agent` opens the TUI on the regime the agent proposed: the
   review view for `apply`, the regime itself for `local`. If the agent proposed nothing, it says
   so and opens nothing.
5. **If a TUI is already open elsewhere**, it notices the new regime (it re-reads the `regimes`
   table on a timer) and shows a toast: `Regime "Library reorganization" ready: press gR to review`.
   The MCP tool never opens a terminal itself.

### 3.4 The review view

The normal three-column view, showing the regime's final state, with a diff overlay (ruled
2026-12-14: the user approved this scheme):

| mark | meaning |
|---|---|
| green | new playlist or added video |
| yellow | moved: shown at its destination, with a dimmed ghost at its old place |
| red, struck through | will be removed; still listed so it can be vetoed |
| blue `old → new` | renamed |
| normal | unchanged |

- The agent's `note` and the summary line sit at the top.
- Keys: `space` keeps or drops the step under the cursor, or a whole playlist's steps; `a`
  accepts the kept steps into the outbox; `l` keeps the regime local instead; `Esc` leaves it
  `proposed`; one key toggles a flat list of steps for large plans.
- Search, filter and the preview pane (with transcripts) keep working, so "is this really a
  cooking video?" can be checked during review.

### 3.5 Permission tiers

Ruled 2026-12-14 by the user:

- **Every push has a plan and an acceptance step.** No flag removes it.
- **Additive steps:** review and confirm. No warning.
- **Destructive steps:** can be accepted only when yanger was started with
  `--dangerously-allow-full-control`. While the flag is on, the status bar says so for the whole
  session. Without it, destructive steps are shown in the review but cannot be kept; the summary
  says how many were held and why.

### 3.6 Push and the outbox

**The reverse of a cache.** Today the cache trails YouTube: YouTube is the truth, the cache a
copy. An accepted regime flips that. The local state is the truth, and YouTube trails it through
the outbox: a cache of actions rather than of data, like a write-back cache or an offline-first
app's outbox. The user lives in the finished organization from the moment they accept it.

- **The TUI shows the accepted regime as the library.** Everything works on it: browsing, search,
  transcripts, `y t`, `:run`. Each item carries a small sync mark: pushed, waiting, or failed (with
  its reason).
- **A progress bar that moves over days**, in the status bar and on a `:push` status screen:
  `Syncing "Library reorganization" · 1,240 / 4,300 steps · day 2 of ~4 · next batch after the
  quota resets (midnight Pacific, 6h 12m)`. Recomputed as it goes.
- **Write-ahead log.** Each step is written as `pending` before its API call and marked `done` or
  `failed` after, with the API's ids (new playlist id, new playlist-item id). This log is the
  durable undo for pushed changes: undoing a push applies its inverse steps.
- **Undo is close, not exact.** Re-adding a removed video gives it a new playlist-item id and a
  new "added" date. The review says so next to every remove.
- **Drift check.** Before each playlist's steps, push re-reads that playlist (1 unit per 50 items)
  and compares it with the base. A step whose premise changed (video already moved, playlist
  deleted on YouTube) is skipped and listed, never forced. The user can rebase the regime onto
  YouTube's current state and review the remaining steps again.
- **Quota.** Push prices the plan against `check_quota` first, spends at most the daily limit
  minus a reserve for browsing, `M` and `fetch-metadata` (decision D6), stops cleanly at the limit
  and resumes after the reset.
- **Who resumes it.** The TUI, when it starts and when the quota resets while it is open, and
  `yanger push --resume` without the TUI (decision D7). A push that is waiting says so.
- **Editing while it syncs.** An edit to the accepted regime that touches steps not yet pushed
  amends the plan; the amendment is reviewed like any plan before it joins the outbox. Steps
  already pushed are not rewritten; changing them is a new plan.
- **Failure is loud.** Every skipped or failed step is listed with its reason on the `:push`
  screen and in the log; a push never reports success with failures hidden.

## 4. Failure paths

| what fails | what happens |
|---|---|
| the harness exits without calling `propose_regime` | `yanger agent` says no regime was proposed and opens nothing; nothing changed |
| `propose_regime` gets unknown ids or an oversize playlist | it refuses with the ids or playlist named, and saves nothing; the agent can fix and call again |
| two regimes would both be accepted | accepting the second is refused until the first is synced or abandoned |
| quota runs out mid-push | push stops at a logged step boundary; the progress bar shows when it resumes |
| a playlist changed on YouTube since the base | its affected steps are skipped and listed; rebase and review again |
| API error on one step | the step is `failed` with the error; independent steps continue; dependent steps (adds into a playlist whose creation failed) are skipped and named |
| yanger crashes mid-push | the `pending` row shows which step's outcome is unknown; resume re-reads that playlist before deciding |
| transcript fetch blocked | `batch_fetch_transcripts` stops and reports `IP_BLOCKED`; the agent can tell the user which videos have no transcript |

## 5. Build order

1. **Regimes:** tables, migration, `:regime` list and switch, default regime, editing with the
   ordinary keys, local status. Useful alone: reorganize by hand offline.
2. **`propose_regime` and its CLI twin:** validation, the plan computation, the summary reply,
   revise-by-name.
3. **Review view:** the diff overlay, keep/drop keys, accept or keep local.
4. **Push and the outbox:** write-ahead log, drift check, quota pricing and resume, the
   `--dangerously-allow-full-control` gate, the accepted regime shown as the library with sync
   marks, the multi-day progress bar, `yanger push --resume`, amendments, undo of a push.
5. **`yanger agent`:** the config template, the regime MCP profile, the preface, opening the TUI
   when the harness exits, the toast in an already-open TUI. Claude first.

Each step lands with tests that fail without it; no test calls the real API or launches a harness.

## 6. Decisions for a person (each with the default taken if nobody rules)

| # | Question | Default |
|---|---|---|
| D1 | Do the existing direct write tools stay registered in plain `yanger mcp`? | Yes, unchanged, so nobody's setup breaks; `yanger agent` launches the regime profile, which has none |
| D2 | Flag name | `--dangerously-allow-full-control` |
| D3 | Within a playlist given as a full list, are left-out videos removes, or must removes be listed explicitly? | Removes, shown red and gated by the flag; the delta form exists for agents that want to be explicit |
| D4 | May a push ever run with no review (for example from a scheduled job) once the log shows a model doing well? | No; ruled that every push has a plan and an acceptance step. A later autonomy step may revisit it |
| D5 | Does H.5 absorb this plan, or does this plan get its own items with H.5 left for skills and prompts? | Own items; H.5 reuses `yanger agent` |
| D6 | How many daily units does a push leave for everything else? | 1,000 (a push spends at most 9,000 a day) |
| D7 | Does the nightly job resume pushes, or only the TUI and `yanger push --resume`? | The TUI and the manual command; the nightly job is added once a push has run cleanly by hand |
| D8 | Which harness is the default in config? | `claude`; Codex and Pi templates documented once each has been tried |

## 7. Proposed roadmap edits (for a person to apply)

One item per step in section 5, each depending on the one before, with this file as the plan.
