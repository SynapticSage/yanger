# YouTube Ranger (yanger) — Roadmap

## Goal

Status: **alpha**. This roadmap was synthesized from a three-lens discovery pass
(gap-analysis + emerging opportunities, architecture/tech-debt, product/features)
against the merged codebase. Items are proposals, prioritized by leverage.

**Legend** — Impact = user-visible value (High / Med / Low). Effort = S (≤ ~½ day) ·
M (~1–3 days) · L (> 3 days). "Velocity unlock" = makes later work cheaper/safer.

**Ids (added by the conversion to the loop's grammar).** Source ids are kept: `0.n` = Tier 0
table row, `1.n` = Tier 1 item #n, `2.n` / `3.n` = the n-th Tier 2 / Tier 3 bullet, `D.n` = the
n-th "Discovered during /loop" follow-up, `H.n` = a headline-track slice or deferred piece.

### Guiding theme

yanger's biggest risk is not missing features — it's **duplication on untested
paths**. Both prior Criticals lived on zero-coverage code, and two tests were
*masking* bugs by mocking nonexistent method names. The transcript fetch+cache
logic is hand-copied in four places and has already diverged into a live bug (see
below). A few foundational consolidations make every subsequent feature — including
the headline custom-command registry — cheaper and safer to build.

### Suggested sequencing (source; order, not dependencies)

- **Now:** §0 live-bug fix + Tier 0 quick wins.
- **Next:** Tier 1 #1 (transcript service) + #2 (test harness) — these unblock everything else.
- **Then:** the headline custom-command registry (core `:run` first; the gated MCP tool once
  elicitation lands).
- **Ongoing:** Tier 2 MCP deepening; Tier 3 once foundations are in.

### Non-goals — dropped, won't build (explicit product decisions)

**Low-fit vision features — DROPPED (2026-12-10, user decision; was S2).** Macros (`qa`/`@a`), a plugin system, smart/auto playlists, playlist sharing, and merge/split as a user operation. Large scope, off the app's momentum (TUI + MCP/LLM); they stop reading as open TODOs in CLAUDE.md (1.6).

**`:play` external player (mpv/vlc) — DROPPED (2026-07-02, user decision).** Piping YouTube
video streams into an external player (mpv/vlc, typically via `yt-dlp`) to *watch* videos
sits crosswise to YouTube's Terms of Service (playback outside the YouTube player / embedded
player). yanger stays an *organization/management* tool. Users who want this can still wire it
themselves through the general custom-command registry (their own config, their own posture) —
we simply don't ship or endorse a first-class `:play` verb. `r` (open in browser) remains the
supported "watch" affordance. *Note: this does not restrict the custom-command registry, which
is content-agnostic shell the user configures.*

### Reference — Appendix A: Built vs intended (vs the CLAUDE.md vision)

| Feature (intended) | Status | Note |
|---|---|---|
| Three-column miller view; hjkl/gg/G; cut/copy/paste; dD; cw; sort/filter/search | DONE | Core TUI solid |
| Visual mode / invert / unmark | DONE | `V`=visual, `v`=invert (spec says reverse — drift) |
| Undo/redo | PARTIAL | Full in TUI; **MCP mutations bypass it** |
| Command mode (`:`) | DONE | ~15 commands |
| Offline SQLite cache | DONE | ~95% API reduction |
| Duplicate detection; statistics | DONE | TUI + MCP |
| `H`/`L` history; `gs` settings; `:move`/`:backup` | MISSING | Spec'd, never built |
| Macros (`qa`/`@a`) | MISSING | Not started |
| Colorschemes (default/nord) | MISSING | Dead config string; no loader (Tier 0.11) |
| Custom keybindings (YAML) | MISSING | Registry hardcoded (Tier 3) |
| Plugin system; smart playlists; sharing; merge/split | MISSING | See Decision 2 |
| mpv/vlc playback | DROPPED | ToS posture — see "Dropped"; `r` opens browser; users can DIY via custom-command registry |
| Video download | PARTIAL | Via `:transcript`/custom-command hook, not built-in |
| **Beyond spec (built):** MCP server (~20 tools), Takeout import + Puppeteer `sync`, transcript fetch/cache/proxy + Webshare, `:transcript`/`:set` hook, bulk edit, multi-format export | DONE | README/journals ahead of the vision doc |

### Reference — Appendix B: External opportunities (as of mid-2026) & references

Installed: `mcp 1.25.0`, `textual 6.5.0`, `youtube-transcript-api 1.2.3`,
`google-api-python-client 2.187.0`.

> **Textual** native theme system (`App.theme` + `register_theme`, since 0.86) and the
> `ctrl+p` command palette; latest is 8.x — closes the colorscheme gap cheaply.
>
> **MCP spec** (current stable 2025-11-25) adds **elicitation**, **sampling**, structured
> tool output, and resources/prompts — yanger's server is tools-only today. Dynamic tool
> registration via `notifications/tools/list_changed` exists but **client support is uneven**
> (design a generic `run_command` fallback).
>
> **Claude Skills** (custom slash-commands merged into Skills) are the distribution path for
> a command registry; latest Claude line (Opus 4.8) + Tool Search Tool / programmatic tool
> calling keep large tool libraries usable.
>
> **Transcripts:** cloud-IP blocking remains the dominant failure mode; Webshare requires
> *rotating Residential* proxies (document this); PoToken support is in progress; a hosted
> fallback can ride the `transcript_command` hook.
>
> **YouTube Data API v3:** stable (10k/day quota); no uploads so the `videos.insert` cost
> hike is irrelevant; favorites-playlist modification is deprecated (guard it).

References:

> Textual: changelog · command-palette guide (textual.textualize.io)
> MCP: modelcontextprotocol.info/specification · tools spec · transports-future blog · client-capability-gap (pulsemcp)
> Claude: code.claude.com/docs/en/skills · anthropic.com/engineering/advanced-tool-use · platform.claude.com programmatic-tool-calling
> Transcripts: pypi.org/project/youtube-transcript-api · jdepoix/youtube-transcript-api#593 (cloud IP blocking)
> YouTube API: developers.google.com/youtube/v3/revision_history

*Sources for this roadmap: the project journals (`./journal/`, local/gitignored), the
CLAUDE.md vision spec, `README.md`, `docs/MCP_SERVER_PLAN.md`, and a three-agent discovery
pass over the merged codebase.*

## Roadmap

### Discovered during /loop (follow-ups)

- [ ] D.3 Bulk-edit renames are silently dropped but reported as done · context: (Surfaced by the 0.8 arch review.) The live apply path `operation_history.BulkEditOperation.execute` never iterates `changes.renames`, yet the preview renders a "Renames" section, `summary()` counts them, and the success toast says "Bulk edit completed" — so a user who renames an item in the bulk editor is told it worked while nothing happened. (YouTube API can't rename playlist *items*; playlist/video title renames go through `cw`.) *Fix: either drop renames from the bulk-edit preview/summary, or surface them as an explicit "not applied (unsupported)" result. Small, UX-correctness.* **⏭️ Skipped in the 2026-07-07 /goal pass:** the fix embeds a real product decision — DROP bulk rename-detection vs. actually WIRE renames through `rename_playlist`/`update_video_title` (make the feature real). That's a human call, not an obvious mechanical fix; and it touches `app.py`, which the fable-cmdinput agent had open at the time (its work has since merged, 3413188). · touches: `operation_history.py`, `app.py` · status: todo · deps: GATE-bulk-rename
- [ ] GATE-bulk-rename adjudicate: Bulk-edit renames (D.3) — drop them from the bulk-edit preview/summary, surface them as an explicit "not applied (unsupported)" result, or wire them through `rename_playlist`/`update_video_title` so the feature is real? · on-drop: D.3 removes rename detection from the bulk-edit preview, `summary()` and toast · on-surface: D.3 keeps detection but reports renames as "not applied (unsupported)" · on-wire: D.3 applies renames via `rename_playlist`/`update_video_title` (a feature build, not a small fix) · blocks: D.3 · status: todo · deps: none

### ★ Headline track — User-defined custom-command registry (+ agent-domain integration)

> **Confirmed top priority (user request, 2026-07-02):** "a config file where users can set
> custom command names to bash commands or pipes of commands to run on a video URL." That is
> exactly this track — a YAML `commands:` registry mapping names → shell templates/pipes with
> `{url}`/`{id}` placeholders, run against the current video or a selection. No separate item is
> needed; this headline *is* the feature. Build the **core registry + `:run`** slice first.
>
> Generalize the existing single `:transcript` hook into a **named registry of shell
> commands** users can run on the current video *or* a selection. Pure reuse of
> `src/yanger/core/transcript_command.py` (`build_command`/`resolve`/`run`, `shell=True`,
> `shlex.quote`'d `{url}`/`{id}`) and existing selection helpers
> (`miller_view.video_column.get_marked_videos()`, visual mode) + config plumbing
> (`save_user_setting`, env merge in `load_settings`).

#### Config schema

```yaml
# ~/.config/yanger/config.yaml
commands:
  dl:    "yt-dlp {url}"
  sum:   "yeet {url} | fabric -sp summarize"
  archive: "archivebox add {url}"
  # long form opts into batch + confirmation:
  dlall: { run: "yt-dlp {urls}", mode: batch, confirm: true }
```

> Bare `name: "template"` ⇒ `{run: template, mode: per-video, confirm: false}`.
> Env override convention `YANGER_CMD_<NAME>` (mirrors `YANGER_TRANSCRIPT_COMMAND`);
> add a `commands` branch to `_USER_SETTING_SECTIONS` so `:set` can persist them.
> `transcript_command` becomes the reserved default-named command → **back-compat,
> no migration**.

#### Placeholders & set-semantics

> Single video: `{url}`, `{id}`, plus `{title}` (filenames).
> Selection — two modes, chosen per-command via `mode:` —
> **`per-video`** (default): run once per selected video (each `shlex.quote`'d);
> **`batch`**: one invocation with `{urls}`/`{ids}` (space-joined, quoted) or stdin
> (newline-joined) for `xargs`/`fabric`-style tools.
> Default on a selection with no `mode:` is **per-video** (least surprising).

#### TUI invocation UX

> `:run <name>` (new branch in `execute_command`) — operates on marked/visual
> selection if any, else current video (mirrors the `dd`/`yy` marked-else-current
> convention).
> Tab-completion of command names; optional user-bindable keys (`keybindings:` →
> `:run <name>`); optional later: a quick fuzzy command palette.

#### Execution & safety

> `shell=True` (user's own config; same posture as `transcript_command`/`$EDITOR`),
> only injected URLs/IDs are `shlex.quote`'d.
> `with self.suspend(): asyncio.to_thread(run)` for interactive/streaming tools.
> Output: per-video interactive streams live; batch/capture → scrollable modal or
> `$PAGER`; non-zero exits surfaced per video.
> **Confirm** modal when selection > threshold (e.g. 5) or `confirm: true`.
> It runs arbitrary user-configured shell — acceptable/user-owned; guardrails:
> confirm-on-large-selection, quote-only-injection, never auto-run on startup,
> document clearly.

#### Slice priorities (source)

> **Slice priorities:** core registry + `:run` = **High / M / no deps** → generic MCP
> tool = High / M (dep: registry + opt-in gate) → analysis-cache wiring = High / S-M →
> skill + chaining + prompts = Med / strategic.
>
> **Note:** `Settings.commands` must be wired at all **four** touch-points (field, `from_dict`,
> `merge`'s section list, `save_settings`) or `commands:` is silently dropped.

#### Headline items

- [ ] H.4 Commands as LLM pipelines — analysis-cache wiring · context: capture command stdout as an **analysis artifact** keyed to the video, in a store H.4 builds (premise corrected 2026-12-05: no `fabric_analyze` cache exists; fabric_analyze keeps nothing) → returnable via a new `get_analysis`; unify TUI-run and MCP-run results in one store. *Slice priority: High / S-M (third slice after core registry → generic MCP tool).* Plan: docs/plans/analysis-store.md (draft: its final text was rewritten by the fixer and not re-reviewed; it ends with 15 questions Q1–Q15 for the person). 4.9's get_video gains an analyses field once the store exists. · status: todo · deps: H.3
- [ ] H.5 Claude Skill / slash-commands + LLM chaining + prompts · context: **Claude Skill / slash-commands** that surface the registry to the agent and can **author new commands** into config (with confirmation); Agent-Skills packaging. **LLM chaining**: agent composes registry commands across a selection (transcript → summarize → file note), mapping onto the per-video/batch semantics. *Slice priority: skill + chaining + prompts = Med / strategic (fourth slice, after analysis-cache wiring).* · status: todo · deps: H.4
- [ ] H.6 Inject `transcript_command` into the registry as the reserved default-named command · context: Still deferred after slice 2: injecting `transcript_command` into the registry (dual-source-of-truth — back-compat lives in the untouched `:transcript` branch). Design intent: `transcript_command` becomes the reserved default-named command → back-compat, no migration. · detail: built and merged (08d1ef0, merge 13a10ee). `:run transcript` resolves through the same resolver as `:transcript`; TUI-only, so MCP run_custom_command does not see it. An explicit `commands.transcript` or YANGER_CMD_TRANSCRIPT keeps the name (with its confirm gate) and a warning is logged · options: A — keep as built: an explicit entry wins, so `:run transcript` and `:transcript` can run different templates; B — flip it: transcript_command always owns the name and `:set commands.transcript` is refused (replace the setdefault in load_command_registry with an assignment) · ask: when both exist, which wins `:run transcript`? · touches: src/yanger/core/custom_command.py, src/yanger/app.py · evidence: fanout/20261119-1900/cmd-transcript-set worker notes · status: blocked (2026-11-21 — decision/merge-walk: the precedence between an explicit commands.transcript and transcript_command needs a person's ruling) · deps: none
- [ ] H.11 User-bindable keys for registry commands · context: (source: headline TUI invocation UX, marked optional): `keybindings:` → `:run <name>`. Bind in `~/.config/yanger/keybindings.yaml`, where overrides live since 3.5 (Q4). Promoted from S4 (2026-12-10, the user accepted every open proposal). · status: todo · deps: none
- [ ] H.12 Quick fuzzy command palette for registry commands · context: (source: headline TUI invocation UX, "optional later"). Promoted from S5 (2026-12-10, the user accepted every open proposal). · status: todo · deps: none

### Tier 0 — Quick wins (S effort, clear value, ship first)

- [ ] 0.12 Status-bar contextual hint line — Discoverability (the CLAUDE.md mock shows it) · evidence: `ui/status_bar.py` · detail: ⏸️ **0.12 DEFERRED:** a hint line already exists (`status_bar.update_hints` shows `yy:copy dd:cut pp:paste`, matching the CLAUDE.md mock). Making it *contextual* requires resolving the shared center-widget status/hint contention — a UX refactor out of proportion to a "quick win" and regression-prone. Left for a dedicated UI pass. · status: todo · deps: none

### Tier 1 — Foundations (do before/with the headline; unlock velocity + safety)

- [ ] 1.3 Narrow `except Exception` · context: 🔶 **STARTED.** Done: both **bare `except:`** in `takeout.py` → `(ValueError, TypeError)`; and all **14 handlers in `operation_history.py`** → a shared `_OPERATION_API_ERRORS = (HttpError, QuotaExceededError)` tuple, so a real API/quota error is a clean `return False` while a bug (AttributeError/KeyError from a stale id) propagates instead of being masked. +2 harness tests prove both behaviors (built on the #2 fake). **Remaining (73 `except Exception` sites as of 2026-11-21: 28 in app.py, 15 in mcp_server.py, 12 in cli.py, 18 elsewhere):** need per-site failure-mode analysis — file I/O → `OSError`, subprocess → `CalledProcessError`, JSON → `JSONDecodeError`, SQLite → `sqlite3.Error` — NOT a uniform sweep. *Impact Med-High, Effort M, continue on the #2 safety net.* (The 2026-07-07 /goal pass skipped the tail: needs per-site failure-mode judgment; not mechanically obvious.) · status: in-progress · deps: 1.2
- [ ] 1.6 Rewrite CLAUDE.md to describe the shipped app · context: (source: Decisions needed #3): it describes a `commands/`/`core/` package layout, `core/` classes, and `api_key` auth that don't exist, and `v`/`V`/`gr`/`gR`/`gs`/`H`/`L` keys that differ from the shipped keymap. Drop from it the features S2 retired (see Non-goals). Promoted from S3, S2 (2026-12-10, the user accepted every open proposal). · status: todo · deps: none

### Tier 2 — MCP / LLM surface deepening

- [ ] 2.9 Raise the `[mcp]` extra to mcp>=1.25 and upgrade the live MCP runtime · context: (source: 2.1/2.2 workers): the live `yanger mcp` runs homebrew Python 3.10 with mcp 0.9.1, which the extra (`mcp>=1.0.0`) still allows. There, 2.1's confirm prompts are inert and 2.2's undo/redo always refuse. Promoted from S9 (2026-12-10, the user accepted every open proposal). · status: todo · deps: none
- [ ] 2.10 A default-off `mcp.allow_undo` setting · context: (source: 2.2 worker): lets MCP clients without elicitation use undo/redo, which otherwise always refuse on them. Promoted from S10 (2026-12-10, the user accepted every open proposal). · status: todo · deps: none
- [ ] 2.12 Persist and/or share the undo stack between the TUI and MCP (plan first) · context: (source: 2.2 worker): today it is in memory, per process. Needs serialisable operations and a policy for cross-process conflicts. Deliverable is a plan under docs/plans/ that answers the conflict policy; code waits on a person's reading of it. Promoted from S11 (2026-12-10, the user accepted every open proposal). · status: todo · deps: 2.11

### Tier 3 — Strategic / larger

- [ ] 3.1 Decompose `app.py` (2,898 lines as of 2026-11-21) · context: Extract the 185-line command dispatcher (`execute_command`) + ranger handlers → a `commands/` module; move transcript/metadata domain ops → `core/` (realizes Tier-1 #1). Shrinks the god-object, eases testing, realigns to the CLAUDE.md structure. *Med, L, after #1.2, velocity unlock.* · status: todo · deps: 1.2
- [ ] 3.2 Takeout improvements · context: Remaining: validate the live Takeout DOM against a real account, including the `yanger sync --resume` browser step (opening takeout.google.com/manage, an assumed URL, and clicking Download), which nobody has run against a real account. Built and merged (353bf39, merge 2a58e3d): JSON history import preserving watched-at, title and channel; zip import reads videos.csv like directory import, across split parts; `yanger sync --resume` download-only mode. Earlier source text: JSON history import (preserve watched-at timestamps; current HTML parse only recovers IDs; fix the `takeout.py:314` `Z`-timestamp no-op — **fixed 6cc03fa**, see Changelog); zip-import metadata enrichment; `sync` resume/download-only mode (watch for the emailed zip instead of re-submitting an export); validate the live Takeout DOM against a real account. *Med, M.* (The /goal pass skipped it: multi-part, wants real Takeout data.) · status: todo · deps: none
- [ ] 3.6 Takeout cache follow-ups · context: (source: 3.2 worker): the TUI auto-fetch on folder load (app.py) still selects only untitled rows, so JSON-imported rows are enriched only by `M` and `yanger fetch-metadata`; videos the API cannot return keep metadata_fetched_at NULL and are re-queried on every fetch-metadata run. Promoted from S16 (2026-12-10, the user accepted every open proposal). · status: todo · deps: none

### Tier 4 — Watch history as a study dataset

> Approved 2026-12-01. Turns the imported watch history into a dated, searchable, exportable
> corpus for studying what was watched. 4.1 is the prerequisite for most of the tier.

- [ ] 4.6 Saved per-video analyses with a nightly distill step · context: an `analyses` table keyed by (video_id, pattern, model, prompt hash); after fetching, the nightly agent writes a summary, key claims, topics and entities per video, exported beside the transcript, so later queries read short summaries instead of whole transcripts. Extends H.4 (analysis-cache wiring) with a scheduled producer. Premise: none — new scope. Promoted from S23 (2026-12-01). Plan: docs/plans/analysis-store.md (shared with H.4; distill.sh runs after run.sh under its lock). · status: todo · deps: H.4
- [ ] 4.8 Channel view · context: a `:channels` pane or command listing each channel with watch count, hours, first and last watched, transcript coverage and whether subscribed (from Takeout's `subscriptions.csv`, unread today). Needs 4.1; today no cached video has a channel. Premise: none — new scope. Promoted from S25 (2026-12-01). · status: todo · deps: 4.1
- [ ] 4.14 Pin a topic, not just a channel, in the transcript backfill queue · context: (source: 4.7 worker): batch_fetch_transcripts takes `pin_channel` only; 4.7's bullet also asked for pinning a topic first. Needs a topic source (title keywords, or 4.6's distilled topics once they exist). · premise: `pin_channel` in batch_fetch_transcripts, src/yanger/mcp_server.py Promoted from S35 (2026-12-10, the user accepted every open proposal). · status: todo · deps: 4.6
- [ ] R1 (P2) `y T`: run a configured command on the cached transcript and copy its output · acceptance: `:run` commands accept `stdin: transcript` (the cached transcript text on stdin, read as `y t` reads it, with a fetch only for one unmarked video) and `output: clipboard` (stdout collected and copied with `_copy_text`, run in a background worker whose status line Esc cancels; a nonzero exit shows the end of stderr and copies nothing; marked videos run once each, results under `# title` headings); `y T` runs the command named by `transcripts.yank_command` and says so when none is set; tests cover each path with a fake command. Reusing saved output is out of scope: it waits on H.4 (the analysis store), whose plan never reuses command output, so a read-only filter command needs a ruling there · deps: none · status: todo

## Proposed

- **(S39) Digest sections from saved analyses** (source: fan-out run 20261210-0006 acceptance, 2026-12-10): `yanger digest` (4.3) leaves out topic clusters, notable claims and questions to revisit, which need 4.6's per-video analyses; add them once 4.6 lands. · premise: the "Not in this digest yet" section of src/yanger/digest.py · filed: 2026-12-10 by add-to-roadmap · needs-human
- **(S40) Run the digest from the nightly job** (source: fan-out run 20261210-0006 acceptance, 2026-12-10): scripts/daily-transcripts/run.sh does not call `yanger digest`. Decide where the report goes (the Oxen data repo or a notification) and settle the digest's stale-history warning, which fires when the newest watch is over a day old, i.e. most nights. · premise: `grep -n digest scripts/daily-transcripts/run.sh` (no match) · filed: 2026-12-10 by add-to-roadmap · needs-human
- **(S41) A TUI key to discard a stuck undo entry** (source: fan-out run 20261210-0006 acceptance, 2026-12-10): 2.11 added OperationStack.discard and the MCP tool discard_history_entry, but the TUI only shows "Undo failed", so an entry that always fails still blocks every older one there until restart. · premise: `grep -n discard src/yanger/app.py` (no caller) · filed: 2026-12-10 by add-to-roadmap · needs-human
- **(S42) The TUI metadata fetch marks unavailable videos and keeps earlier batches** (source: fan-out run 20261210-0006 acceptance, 2026-12-10): app.py's `M` fetch never calls cache.mark_category_unavailable, so videos YouTube no longer returns are re-requested on every press; and since get_videos_by_ids now raises, a failure in a later batch of 50 discards the earlier batches' results. · premise: src/yanger/app.py fetch_metadata_for_current_playlist, and `grep -n mark_category_unavailable src/yanger/app.py` (no match) · filed: 2026-12-10 by add-to-roadmap · needs-human
- **(S43) Escape command syntax shown in :help and the command-input hint** (source: fan-out run 20261210-0006 acceptance, 2026-12-10): lowercase brackets in program text such as `:sort [field]` still reach markup-parsing widgets unescaped (app.py's `:help <cmd>` toast, ui/command_input.py's `Syntax:` hint), so they vanish. · premise: ui/command_input.py's `Syntax: {exact_match.syntax}` line · filed: 2026-12-10 by add-to-roadmap · needs-human
- **(S44) MCP tests read the developer's config.yaml** (source: fan-out run 20261210-0006 acceptance, 2026-12-10): seven MCP test files (test_mcp_sampling, test_mcp_undo, test_backfill_queue, test_mcp_elicitation, test_mcp_server, test_mcp_virtual_transcripts, test_corpus_mcp_tools) reach load_settings() and read ~/.config/yanger/config.yaml, so their results can depend on the developer's settings. Pin settings or HOME for them in tests/conftest.py. · premise: `settings = self._settings or load_settings()` in src/yanger/mcp_server.py · filed: 2026-12-10 by add-to-roadmap · needs-human
- **(S45) Obsidian export overwrites text typed above the transcript without counting it** (source: fan-out run 20261210-0006 acceptance, 2026-12-10): 4.17 guards only the region from `## Transcript` to `## Notes`; text typed between the title lines and `## Transcript` is regenerated and reported as updated. · premise: _only_transcript_follows in src/yanger/obsidian.py · filed: 2026-12-10 by add-to-roadmap · needs-human
- **(S46) Keep each Obsidian note's line endings and file identity on rewrite** (source: fan-out run 20261210-0006 acceptance, 2026-12-10): requested by the user when accepting 4.17. A re-export turns CRLF and lone CR in the person's own section into LF, and the temp-file-plus-os.replace write gives the note a new inode, dropping Finder tags (extended attributes) and hard links. · premise: the read_text / newline='\n' / _write_atomic path in src/yanger/obsidian.py · filed: 2026-12-10 by add-to-roadmap · needs-human
- **(S47) Regimes, reviewed pushes, and agents that reorganize the library** Plan: docs/plans/regimes-and-agents.md. Regimes are saved local versions of how videos are organized (several per user, one default, switchable, editable with the ordinary keys at no quota cost); an agent makes one by calling a single MCP tool, `propose_regime`, that states the end state (with a CLI twin for harnesses without MCP), and yanger computes the diff; `yanger agent "<prompt>"` opens the harness named in config (Claude Code first) interactively with read tools and `propose_regime` only, then opens the TUI on the proposed regime when it exits; a review view shows the final state with a diff overlay (green added, yellow moved, red struck removed, blue renamed); accepting puts the steps in an outbox that a write-ahead logged, drift-checked push drains over days while the accepted regime is the library the user sees, with a progress bar; additive steps need review and confirm, destructive ones also need `--dangerously-allow-full-control`, and every push has an acceptance step. Five build steps; eight decisions D1–D8 in the plan's section 6 · premise: `yanger mcp` registers seven write tools that change the live library directly, and delete_playlist/remove_video proceed without asking when the client cannot elicit (src/yanger/mcp_server.py `_delete_playlist`, `_remove_video`) · filed: 2026-12-14 by add-to-roadmap · needs-human

## Open questions

- **(Q1) Should MCP run_custom_command also see the reserved `transcript` command when `mcp.allow_custom_commands` is on?** Built TUI-only, fail-closed (H.6).
- **(Q2) Should the `yanger://commands` MCP resource show each command's template text?** It shows name/mode/confirm only, because templates (YANGER_CMD_* from the client's environment) may hold secrets (2.3).
- **(Q3) Should a keybindings.yaml entry add keys alongside an action's defaults, or `[]` unbind it, instead of replacing them?** Built: replace, and an empty list is rejected (3.5).
- **(Q4) Should keybinding overrides live in a `keybindings:` section of config.yaml instead of a separate keybindings.yaml?** Built: a separate `~/.config/yanger/keybindings.yaml`; S4 (bind keys to `:run <name>`) assumed config.yaml (3.5).
- **(Q5) Should the MCP confirm prompt also gate move_video and copy_videos?** Built: only delete_playlist, remove_video and `confirm: true` commands, matching the TUI's confirms (2.1).
- **(Q6) Should JSON watch-history ad records ("From Google Ads") be left out of History (Imported)?** Kept, as the HTML parse does (3.2).

## Changelog

- **0.13 — `.python-version` pins Python 3.14.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged cb25a19. A fresh worktree's `uv run` now gets 3.14 without UV_PYTHON.)
- **2.11 — Undo robustness.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 528bdc6. Paste and delete-videos undo/redo resume after a part-way failure; OperationStack.discard plus the confirmed MCP tool `discard_history_entry` drop an entry that keeps failing; a redone create remaps later redo entries to the new playlist id; a redone paste/add_video keeps its position. The TUI has no discard key yet (filed to Proposed).)
- **4.17 — Your own `## Notes` section survives Obsidian re-exports.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 477a8dd. Everything below `## Notes` is carried over; a note with text after the transcript but no heading, or text between the transcript and the heading, is left alone and counted (exit 1). CRLF and lone CR in the section become LF, accepted by the user 2026-12-10 with a follow-up filed. Notes are now written through a temp file and os.replace.)
- **0.16 — `backend: auto` tries local Fabric before the client's model.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 941a2cb. Ruled by the user 2026-12-10. A chosen backend still never falls back to the other.)
- **0.15 — Subprocesses under `yanger mcp` no longer inherit its stdin.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 941a2cb. `yt-dlp -J` and `fabric --list` run with stdin=DEVNULL; tests put real bytes on fd 0.)
- **H.13 — MCP cleanup after the registry changes.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check after one rebuild (its first tests opened the live cache), merged 941a2cb. TUI-only commands ({title} or stdin) are out of the run_custom_command enum, yanger://commands and unknown_command's list; a structured `tui_only` error; the stale NOTE is gone; the MCPSettings docstring and default_config.yaml say a confirm: true command runs only after the client's user approves it by elicitation.)
- **2.8 — Bundled default Fabric prompts.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 941a2cb. yanger ships its own `summarize` and `extract_wisdom` (src/yanger/patterns, written fresh); sampling and MCP prompts fall back to them only when the user's system.md does not exist, and say which was used (`pattern_source`).)
- **4.11 — History is newest-first after a merge re-import.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 9e60621. A merge import re-sequences History by watched date, newest first; other playlists keep append order. Running `yanger takeout` once repairs an existing cache.)
- **4.12 — Each transcript records its source (api or yt-dlp).** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 9e60621. Cache migration 5 adds video_transcripts.source; the manifest carries it and import-transcripts validates it. Rows fetched before this stay null and export_new.py counts them.)
- **4.15 — Shorts and music detected from YouTube's own data.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 9e60621. Cache migration 6 adds virtual_videos.category_id (from fetch-metadata) and watch_events.is_music (Takeout's YouTube Music marker); a cached category decides music on its own; the Shorts cutoff is 180 s (ruled 2026-12-10); videos with no category are counted with a warning.)
- **4.13 — Stale transcript exports are rewritten, not fatal.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 9e60621. export_new.py rewrites a stale <id>.json and .txt, prints `rewrote N stale transcripts` on every run, and run.sh puts N in the Oxen commit message.)
- **4.16 — Relative `since` (30d, 2w, 3m, 1y) in list_watch_events.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 9e60621. One parser, table_views.parse_since, shared with `yanger digest`.)
- **4.3 — `yanger digest --since 30d`.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 9e60621; checked off as scoped by the user 2026-12-10. src/yanger/digest.py reports hours watched, top channels, most-watched videos, new channels and transcript coverage. Topic clusters, claims and questions (need 4.6) and nightly wiring are filed to Proposed.)
- **0.14 — User and caption text escaped before markup-parsing widgets.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check after one rebuild (a test opened the live cache), merged 7953a9c. src/yanger/ui/markup.py escapes every `[`, so `[Music]` and `[auto]` no longer vanish; tests/conftest.py now points YANGER_CACHE_DIR at a temp folder for every test.)
- **1.7 — Dead config wired or removed.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 7953a9c. Ruled by the user 2026-12-10. Wired: ui.confirm_delete (dD only), cache.directory/ttl_days/auto_cleanup, the two quota thresholds. Removed: 12 fields and the keybindings: section; config.yaml still setting one gets a warning naming them. `reset --reset-cache` now deletes only cache.db and its side files.)
- **3.3 — Path resolution centralized.** ✅ DONE (fan-out run 20261210-0006, accepted by a Fable check, merged 7953a9c. src/yanger/config/paths.py resolves config, cache and state roots (XDG, with legacy folders kept when in use, and a note); nothing is moved or deleted. run.sh asks yanger for the cache path.)
- S4 promoted to item H.11 (2026-12-10): approved by the user ("accept all proposals").
- S5 promoted to item H.12 (2026-12-10): approved by the user ("accept all proposals").
- S12 promoted to item H.13 (2026-12-10): approved by the user ("accept all proposals").
- S32 promoted to item 0.13 (2026-12-10): approved by the user ("accept all proposals").
- S17 promoted to item 0.14 (2026-12-10): approved by the user ("accept all proposals").
- S30 promoted to item 0.14 (2026-12-10): approved by the user ("accept all proposals").
- S31 promoted to item 0.15 (2026-12-10): approved by the user ("accept all proposals").
- S8 promoted to item 0.16 (2026-12-10): approved by the user ("accept all proposals").
- S3 promoted to item 1.6 (2026-12-10): approved by the user ("accept all proposals").
- S15 promoted to item 1.7 (2026-12-10): approved by the user ("accept all proposals").
- S34 promoted to item 1.7 (2026-12-10): approved by the user ("accept all proposals").
- S7 promoted to item 2.8 (2026-12-10): approved by the user ("accept all proposals").
- S9 promoted to item 2.9 (2026-12-10): approved by the user ("accept all proposals").
- S10 promoted to item 2.10 (2026-12-10): approved by the user ("accept all proposals").
- S14 promoted to item 2.11 (2026-12-10): approved by the user ("accept all proposals").
- S11 promoted to item 2.12 (2026-12-10): approved by the user ("accept all proposals").
- S16 promoted to item 3.6 (2026-12-10): approved by the user ("accept all proposals").
- S28 promoted to item 4.11 (2026-12-10): approved by the user ("accept all proposals").
- S29 promoted to item 4.12 (2026-12-10): approved by the user ("accept all proposals").
- S33 promoted to item 4.13 (2026-12-10): approved by the user ("accept all proposals").
- S35 promoted to item 4.14 (2026-12-10): approved by the user ("accept all proposals").
- S36 promoted to item 4.15 (2026-12-10): approved by the user ("accept all proposals").
- S37 promoted to item 4.16 (2026-12-10): approved by the user ("accept all proposals").
- S38 promoted to item 4.17 (2026-12-10): approved by the user ("accept all proposals").
- S2 recorded as a Non-goal (2026-12-10): approved by the user.
Completed items land here (newest first) with the commit that shipped them. Full
per-run detail lives in the gitignored `journal/`.

- **4.5 — Obsidian-ready export, one Markdown note per video.** ✅ DONE (fan-out run 20261204-0020, merged b91579a; g e fix 6f1e103, built 36be281, review fixes 6569bb0 and 1b72af7). The TUI's `g e` no longer raises TypeError: cache.export_transcript takes keyword-only export_txt / export_json, the handler expands `~`, and the toast names a format that is on but not cached and a partial write. `yanger export --format obsidian -o FOLDER` (new src/yanger/obsidian.py) writes one note per cached transcript: frontmatter (yanger_video_id, title, channel, url, watched_at, duration, language, playlists), a `[[Channel]]` link, paragraphs starting with timestamp links; Obsidian syntax escaped; file-name collisions get the video id; re-runs update notes in place found by yanger_video_id and refuse to overwrite files yanger does not own; duration and playlists are kept from the note when the 7-day playlist cache has expired. Notes are regenerated whole, so text a person adds is overwritten: S38.
- **4.7 — Priority-aware transcript backfill queue.** ✅ DONE (fan-out run 20261204-0020, merged 784fa35; built 812f96d, review fixes 6998fc4). batch_fetch_transcripts gains opt-in `order_by` (playlist|recent|score), `filter` (skip_shorts, skip_music) and `pin_channel`; without them it keeps playlist order. Score = recency (90-day half-life) + rewatches + channel affinity (distinct watched videos, log-scaled). Shorts: ≤ 60 s or `#shorts` in the title; music: channel ending " - Topic" or "VEVO" (categoryId is not cached). A view read error is `queue_unavailable`, nothing fetched. scripts/daily-transcripts/run.sh now asks for `score` with both filters, and its remaining() calls mcp_server's history_backfill_left, so it ends 'backfill complete' when only Shorts and music are left; no History playlist exits 1. Topic pinning and categoryId detection were left out: S35, S36.
- **4.9 — Corpus-level MCP tools for agents.** ✅ DONE (fan-out run 20261204-0020, merged 784fa35; built 7fd6f29, review fixes 93419ae). Four cache-only tools in mcp_server.py: `corpus_stats` (status counts, coverage, queue depth, failures by kind; legacy `ERROR: …` rows bucketed as ERROR), `get_transcript_segment(video_id, start, end)`, `list_watch_events(since, channel, limit)` (ads excluded, `since` ISO with a trailing Z accepted on 3.10), `get_video` (view row, transcript status, search-index state, newest 20 watches). Reads share one WAL snapshot; every list is capped and every response held to a 50k-character budget, with `truncated` saying why. `get_video` has no analyses field until H.4 builds a store. A relative `since`: S37.
- **4.2 — `yanger table [videos|watches|channels]`.** ✅ DONE (fan-out run 20261204-0020, merged 784fa35; built 42491ae, review fixes 956abad). The open name question is closed by the user's ruling (2026-12-04): `yanger table`, with parquet through an optional `[parquet]` extra (pyarrow is also in the dev extra). New src/yanger/table_views.py defines view_videos, view_watches and view_channels (ads excluded), created by PersistentCache._init_database through ensure_views: not a migration, dropped before pending migrations and rebuilt under BEGIN IMMEDIATE only when their SQL changes, so the live cache gains them on first open. `--where` passes a lexical guard and then a query-only connection with an authorizer and a 10 MB SQLITE_LIMIT_LENGTH (Python 3.11+). TSV when piped, a table on a TTY, `-o` .csv/.tsv/.jsonl/.parquet. MCP `query_table`: 50 rows by default, at most 500, 2000-character cells, 50k-character responses. Cache index idx_videos_id added (the views' per-row fallbacks scanned videos). Rejected review finding: ordering the playlists column needs SQLite 3.44's ordered group_concat.
- **4.10 — Self-describing, rebuildable data set.** ✅ DONE (fan-out run 20261202-0007, merged 623bcb8; built 1976563, review fixes 4a27601). scripts/daily-transcripts/export_new.py writes `data/manifest.jsonl`, one line per SUCCESS transcript (video_id, title, channel, watched_at, transcript_sha256, language, auto_generated, fetched_at, source); `yanger import-transcripts <dir> [--overwrite]` rebuilds transcript rows and their FTS index from the files. A changed or unlisted export fails the job (stale_file, unlisted) rather than being rewritten (S33 proposes rewriting). `source` is null because the cache does not record api vs yt-dlp (S29). The bullet's clause "the hard-link check in the daily job goes away" is withdrawn by the user's ruling (2026-12-02): data/cache.db stays a hard link and stays committed. Two Fable reviewers; 10 of 11 findings fixed, 1 rejected (it only confirmed the change was sound).
- **4.4 — Full-text transcript search with timestamps.** ✅ DONE (merged 623bcb8; built 3ec13a9, review fixes d5d2e81). Cache migration v4 adds transcript_fts (FTS5, porter unicode61, one row per caption segment) and transcript_fts_state; fetch_and_cache_transcript indexes each transcript it caches, and each search indexes the ones not yet indexed. MCP search_transcripts returns ranked hits with title, channel, snippet, start and a youtu.be `?t=` link; limit counts videos, at most 3 hits each; no_json / bad_json / no_segments errors are counted and returned. The TUI gets `:grep <text>`. Two Fable reviewers; 13 findings fixed, incl. a two-writer duplicate-row race (now BEGIN IMMEDIATE). The nightly Oxen commit of data/cache.db now carries the index.
- **4.1 — Watch history read in full.** ✅ DONE (merged 623bcb8; built cea7597, review fixes 385859a). Cache migration v3 adds watch_events (key video_id + watched_at in UTC seconds; title, channel, channel_id, is_ad), filled by the HTML and JSON Takeout importers; rewatches are kept and History rows carry the latest watch. Skipped rows are counted by kind (no_video_id, unparsed_time, extra_ad_impression, unrecognized_row), and `yanger takeout` exits 1 on unrecognized_row. A merge-mode re-import backfills empty title and channel and moves added_at forward (S16's first clause). Takeout-4 gives 9,142 watches of 7,150 videos; the bullet's 9,974 / 8,704 came from the live cache, merged from several exports. Two Fable reviewers; 12 findings fixed. Open: History is not newest-first after a merge re-import (S28).
- **2.6 — MCP custom commands no longer read the protocol pipe.** ✅ DONE (merged 4bf1097; de6e356, 781fdf2). run_command_capture passes stdin=subprocess.DEVNULL, with a regression test that puts a protocol pipe on fd 0. The TUI's run_command (H.7 batch stdin) is unchanged. The same defect in two other calls: S31.
- 4.1 also completed the first clause of S16 (Takeout cache follow-ups) (2026-12-02): a merge-mode re-import now backfills added_at, title and channel. That clause was removed from the observation; its other two clauses stay open.
- S1 retired (2026-12-01): branch origin/claude/simple-rich-ui-8ZHYs deleted by the user's decision (merge walk). Its one commit, f0de47e (an untested 584-line `rich` menu UI, src/yanger/simple_ui.py), was never merged.
- **2.7 — MCP virtual-playlist ids agree between tools.** ✅ DONE (198e655). list_playlists and get_playlist show `virtual_<uuid>`; cache.get_virtual_videos strips the prefix, so every tool round-trips the id; new tests/test_mcp_virtual_transcripts.py runs against a real SQLite cache and fails on the old code.
- S18 promoted to item 4.1 (2026-12-01): approved by the user.
- S19 promoted to item 4.2 (2026-12-01): approved by the user.
- S20 promoted to item 4.3 (2026-12-01): approved by the user.
- S21 promoted to item 4.4 (2026-12-01): approved by the user.
- S22 promoted to item 4.5 (2026-12-01): approved by the user.
- S23 promoted to item 4.6 (2026-12-01): approved by the user.
- S24 promoted to item 4.7 (2026-12-01): approved by the user.
- S25 promoted to item 4.8 (2026-12-01): approved by the user.
- S26 promoted to item 4.9 (2026-12-01): approved by the user.
- S27 promoted to item 4.10 (2026-12-01): approved by the user.
- S13 promoted to item 2.7 (2026-11-21): the MCP virtual-playlist id mismatch is a confirmed defect.
- S6 retired (2026-11-21): already documented. README.md:304 says to use Webshare's rotating residential proxies, because its datacenter IPs are blocked by YouTube.
- **3.5 — User-editable keybindings (keybindings.yaml).** ✅ DONE (fan-out run 20261119-1900, merged 13a10ee). `~/.config/yanger/keybindings.yaml` maps action ids to keys; each entry replaces that action's defaults. Bad entries and conflicts fail closed: a warning, and the defaults stay. Reserved: tab, shift+tab, ctrl+c, ctrl+p, ctrl+q. BINDINGS keys are rebound through Textual's set_keymap; a registry KeySequenceMatcher replaces the prefix branches in on_key. `config/keybindings.yaml` is a commented template. Planned, plan-critiqued, code-reviewed and critic-reviewed; every finding answered.
- **H.10 — Tab-completion of `:run` command names.** ✅ DONE (4b76d56, review fix 7149ff2; merged 13a10ee). `:run d` + Tab → `:run dl`, from the same registry `:run` resolves; names added with `:set commands.<name>` appear at once. Bare `:run ` offers no completion; `:run` with no name lists the names. A registry that fails to build gives no completion instead of crashing. Also fixed: reopening command mode left the cursor before the pre-filled `:`.
- **H.9 — `:set commands.<name>` persistence.** ✅ DONE (08d1ef0, a3579d7; merged 13a10ee). Bare-string templates only; a long-form entry, an empty name or template, and a non-mapping `commands:` are refused. save_user_setting now raises on an unparseable config.yaml instead of rewriting it with only the new key (also fixes `:set transcript_command`).
- **H.8 — `{title}` placeholder.** ✅ DONE (572c5f0; merged 13a10ee). Per-video and TUI-only. Always sanitized (letters, marks, numbers and `_ . , -` kept, everything else including spaces becomes `_`, no word starts with `-`), then shlex-quoted; proven inert in quoted, sh -c, eval and xargs contexts by a real-shell test matrix. A missing or empty title refuses the run before anything executes.
- **H.7 — Batch-mode stdin.** ✅ DONE (572c5f0; merged 13a10ee). `stdin: true|urls|ids` on `mode: batch` pipes the newline-joined URLs or ids into one invocation and suppresses the URL auto-append. TUI-only; an invalid value or stdin on a per-video command is refused at `:run` time with the reason.
- **2.2 — MCP undo parity.** ✅ DONE (e1e83a7; merged 2594310). In memory, per MCP server process (TUI parity). create/rename playlist and add/remove/move/copy videos are recorded when cache-verified undo data exists (else `undoable: false` plus an undo_note); new undo/redo tools always need the elicitation confirm, so they refuse on mcp 0.9.1 (see S9, S10). Also fixed DeleteVideosOperation redo (stale playlist_item_id), which repairs TUI redo of dD.
- **2.4 — MCP sampling backend for fabric_analyze/_batch.** ✅ DONE (20c1e34; merged 2594310). `backend: auto|fabric|sampling`; auto = the client's model via sampling, else local Fabric, else a fabric_not_installed error naming both remedies; no cross-fallback once a backend is chosen. Precedence awaits S8.
- **2.3 — MCP resources and prompts.** ✅ DONE (c3dafd6; merged 2594310). Cache-only resources `yanger://playlists`, `yanger://playlists/{id}` (virtual playlists as `virtual_<uuid>`), `yanger://transcripts` (index, cap 1000), `yanger://transcripts/{video_id}` (capped), and `yanger://commands` (only with `mcp.allow_custom_commands`, names/mode/confirm, never templates). Fabric patterns exposed as MCP prompts; an optional video_id appends the full cached transcript. No read authenticates, spends quota or fetches a transcript.
- **2.1 — MCP elicitation confirm gate.** ✅ DONE (4da5f97; merged 2594310). Asks the client's user to confirm delete_playlist, remove_video and `confirm: true` custom commands (the prompt lists the exact resolved command lines); only an explicit accept with confirm ticked proceeds, and decline, cancel, error or a 300 s timeout refuse. Clients without elicitation, and mcp 0.9.1, behave as before (see S9).
- **Takeout JSON history, zip videos.csv and `sync --resume` built (353bf39, merged 2a58e3d)** — the bulk of 3.2; live Takeout DOM validation and the unverified `--resume` browser step remain open under 3.2.
- **H.3 — gated MCP `run_custom_command` tool (headline slice 3).** ✅ DONE (resumed loop 2026-07-08). Shipped *before* elicitation (deviation from the original sequencing), substituting: opt-in gate (`mcp.allow_custom_commands`, default OFF), `confirm:true` commands excluded-from-enum AND refused, and a fan-out cap that rejects (not truncates). Adversarial-critic + code + arch review; the code review caught a **CRITICAL command-injection** (a template embedding `{id}` inside quotes defeats `shlex.quote`, so a hostile LLM-supplied id `$(...)` executed) — fixed by validating every id to the 11-char YouTube charset via a shared `models.is_valid_video_id` *before* building any command. Clean seam left for elicitation (drop the enum filter, swap the refusal for an elicit). 22 tests. *(merged to master in 4e002a8)* Design (source): **Gated generic MCP tool** `run_custom_command(name, video_ids[], mode?)` — one tool with a `name` enum generated from the registry at `list_tools()` time. Preferred over one-tool-per-command because **some clients ignore `tools/list_changed`** (e.g. a reported Claude Desktop gap), so a single generic tool degrades gracefully. **Default OFF** behind `mcp.allow_custom_commands` (LLM-driven shell exec).
- **D.1 — Overlays don't take focus / render (reported 2026-07-02, "never resolved") — RESOLVED.** Turned out to be TWO different failure modes (the pilot harness, Tier-1 #2, diagnosed both by booting the app and measuring widget regions). **(a) command input invisible → FIXED (commit 3413188, by the fable-cmdinput agent on the REAL Textual 8.2.8 runtime).** My first attempt (the off-screen `margin-bottom` layout fix on Textual 6.5.0) was NOT the user's bug — everyone, me included, debugged the wrong Textual. Real cause on 8.x: `Input:focus { border: tall }` inside a `height:1` Input consumes one row top + one bottom → ZERO content rows → the value text is never composited (Input.value fills invisibly, which is exactly why Enter worked and hid it). Plus a white-on-white `.input--cursor` override and `select_on_focus=True` (selected the pre-filled `:`, so the first keystroke replaced it). Fix: `border:none` on the focused input, remove the cursor override, `select_on_focus=False`. Same fix applied to the search input. Verified on 8.2.8: typed text is actually PAINTED (asserted vs the compositor, not `Input.value`). Lesson: debug/verify on the user's runtime, not the venv. **(b) help ignores arrow/j/k → FIXED (ModalScreen).** `HelpOverlay` is now a `ModalScreen` (pushed via `action_help`) that owns the keyboard: focuses its scroll area, scrolls on arrow/j/k/pgup/pgdn/home/end, dismisses on escape/?/q, and `event.stop()`s every key so nothing leaks to the miller view. Removed the embedded widget + dead `show_help` reactive. Both verified with render-aware pilot tests (on-screen region / focus ownership), reviewed PASS (robust down to a 4-row terminal). Commits `8bc8af9`, `e4c3239`. Earlier changelog entry for the first attempt: "TUI overlay bugs (user-reported) — command input visible while typing + help modal owns the keyboard. Command input off-screen fixed via layout (margin-bottom); `HelpOverlay` → `ModalScreen`. +4 render-aware pilot tests. Commits `8bc8af9`, `e4c3239`." (Original diagnosis is kept as prose in the run report below.)
- **D.2 — Tests ran on the WRONG Textual (found by the Tier-1 #2 review) — RESOLVED.** The `.venv` had no `pytest`, so `uv run pytest` silently fell back to homebrew Python 3.10 + **Textual 0.47.1**. **Fixed (commit 9d908aa):** pytest/pytest-asyncio added to `[dependency-groups].dev` (uv installs it by default), so plain `uv run pytest` now runs the venv (Python 3.14 / Textual 6.5.0) — verified. Also directly caused a shipped startup crash: see the guard fix (`_apply_colorscheme`).
- **2.5 — Fix cache-only blind spots.** ✅ DONE. `search_videos` and cross-playlist `find_duplicates` now return a `coverage` field (cached playlists searched/scanned + a note to run list_playlists/get_playlist) so a partial result isn't read as authoritative. +2 tests. *(commit fb5a346)*
- **3.4 — Guard deprecated favorites-playlist modification.** ✅ N/A (verified 2026-07-07). A grep for `favorite` across `src/` is empty: yanger has NO favorites-playlist handling, so no mutation path targets one. Nothing to guard. (Re-open only if favorites support is ever added.)
- **YANGER_CACHE_DIR now actually works + dead `settings.cache.directory` removed (c92f6c3)** — the dead-config reconciliation noted under 3.3; the four-root centralization in 3.3 remains open.
- **Takeout Z-timestamp no-op fixed (6cc03fa)** — the `takeout.py:314` part of 3.2; the rest of 3.2 remains open.
- **Tier 1 · #3 (started) — narrow except.** 2 bare `except:` in takeout + all 14 `operation_history` handlers → `(HttpError, QuotaExceededError)`; bugs now propagate. +2 tests. (Item 1.3 stays active for the ~66-site tail.)
- **1.2 — Tier 1 · #2 — faithful test harness + Textual pilot.** Shared FakeYouTubeAPIClient (real signatures, `inspect`-guarded), a real app-boot Pilot harness driving the confirm modal, ops integration + takeout parsers. +22 tests. Surfaced that the runner was on the wrong Textual. Detail: ✅ DONE (harness). `tests/fakes.py::FakeYouTubeAPIClient` — a shared double with the REAL `YouTubeAPIClient` signatures + a `test_harness.py` **signature-faithfulness guard** (`inspect.signature`) that fails if the fake drifts, banning the `MagicMock(name=...)` false-confidence mode. A **Textual Pilot harness** (`test_pilot_harness.py`) boots the app headless and drives real keystrokes through `ConfirmationModal` (asserts confirm-vs-cancel) — the harness whose absence let the `:run` modal critical through. Integration test drives the real `DeleteVideosOperation` + `OperationStack` through the fake; `takeout.py` content parsers now covered. **Big discovery:** `uv run pytest` was silently on homebrew Textual 0.47.1, not the pinned 6.5.0 — see D.2. *Coverage of the full command layer can grow further, but the harness (the velocity-unlock deliverable) is in.*
- **1.4 — Tier 1 · #4 — shared cross-process API quota.** `quota_used` → property backed by a SQLite `quota_usage` table (migration v2) keyed to the Pacific reset window; TUI/MCP/CLI share one atomic count. `tzdata` dep + lazy/defensive ZoneInfo. +7 tests. Detail: `YouTubeAPIClient.quota_used` is now a property backed by an injected `quota_store` (the SQLite cache): a `quota_usage(reset_key, used)` table (migration v2) keyed to the Pacific-midnight window, atomic UPSERT increment. TUI + MCP (+ the CLI commands) share one running count that auto-resets when the Pacific day rolls over. `tzdata` added as a dep + the ZoneInfo lookup made lazy/defensive (no import-time crash on tz-db-less platforms). Falls back to in-memory when no store is passed (back-compat). *Was Med · S-M · dep: cache (#0.5).*
- **1.5 — Tier 1 · #5 — versioned cache migrations.** `PRAGMA user_version` + ordered idempotent `_MIGRATIONS` replace the no-op schema bump and the ad-hoc per-write `ALTER TABLE`. +4 tests. Detail: Replaced the no-op `SCHEMA_VERSION` branch (advanced the number without running anything) + the ad-hoc `ALTER TABLE`s (which lived in the hot `update_virtual_video_metadata` write path) with `PRAGMA user_version` + an ordered `_MIGRATIONS` tuple applied once at init. Steps are individually idempotent (guarded add-if-absent) since Python's sqlite3 auto-commits DDL — documented that they're NOT rolled back as a unit. Legacy dbs (user_version 0) converge correctly. *Was Med, S-M.*
- **1.1 — Tier 1 · #1 — transcript fetch+cache unified.** 4 write paths → one injected-cache `fetch_and_cache_transcript` service; read gate → one `should_refetch`. Kills the duplication class behind §0; mcp `get_transcript` now caches `NOT_AVAILABLE` + recovers legacy poisoned rows. Net −118/+151 (the +151 is mostly tests). +15 tests, suite 238 green. Dual-reviewed PASS. Detail: All 4 hand-copied write bodies (app auto/manual, mcp get/batch) now delegate to `core/transcript_fetcher.fetch_and_cache_transcript(fetcher, cache, video_id)` — the single owner of format/compress/cache + the terminal-vs-transient policy (cache **injected**, so `core` stays a leaf, no cycle). The **read**-side "should I refetch?" gate is single-sourced too via `should_refetch(status)` (tracks `TERMINAL_TRANSCRIPT_STATUSES`), folded into all 3 refetch sites (TUI auto-fetch + mcp `get_transcript` cache-first + mcp `batch skip_cached`) — MCP now also recovers legacy poisoned transient rows. Bonus: mcp `get_transcript` now caches `NOT_AVAILABLE` (previously refetched forever). The `!= "SUCCESS"` **serve**-checks (mcp:1011, mcp search, app export, miller_view) are a *different* question ("do I have a servable body?") and are intentionally left alone. +15 tests (`test_transcript_service.py`). *Was Impact High, M.*
- **H.2 — ★ Headline slice 2 — long-form commands + batch.** `commands:` now accepts `{run, mode: per-video|batch, confirm: true}`; batch runs one `{urls}`/`{ids}` invocation over the selection; `confirm: true` always prompts. +12 tests. Reviewed PASS (batch quoting = shlex.join-safe). Scope (source): long-form `{run, mode, confirm}` dict (mode validated; unknown → per-video); **batch** mode (`{urls}`/`{ids}` argv, `shlex`-quoted = `shlex.join`-safe, confirmed on large selections to guard ARG_MAX); `confirm: true` always prompts. +12 tests, review PASS (batch injection posture verified equivalent to per-video).
- **H.1 — ★ Headline v1 — custom-command registry + `:run`.** YAML `commands: {name: template}` + `YANGER_CMD_<NAME>` env → `:run <name>` on marked-else-current, per-video, with a confirm gate over 5 videos. Core builder/runner shared with `:transcript` (delegation, no copy). Fixed a critical caught in review: `ConfirmationModal` was keyboard-inoperable when `dangerous=False` (`y` now confirms any modal). +31 tests (core 13, `:run` 13, modal 5). Deferred to slice 1b/2: long-form dict, batch, `{title}`, `:set` persistence, MCP tool. Agreed v1 scope (this /loop run, post adversarial-critic): YAML `commands: {name: "template"}` (bare strings) + `YANGER_CMD_<NAME>` env overrides; keys normalized lowercase. `:run <name>` on marked-else-current (mirrors `dd`/`yy`), **per-video only**. Generic `build_command`/`run_command` live in `core/custom_command.py`; `core/transcript_command.py` **delegates** to them (dedup, not a hand-copy). Confirm modal when selection > threshold. `:run`/`:run <unknown>` surface available names.
- **Tier 0 · 0.1/0.2/0.7/0.8/0.11 — docs + UX + dead-code.** README `sync`/`proxy` sections; `.env.example` proxy vars; `gR` refresh-all alias (dropped the undeliverable Ctrl+Shift+R binding); deleted dead `BulkEditExecutor` (coverage repointed to `BulkEditOperation`); `colorscheme` → Textual native `App.theme` (floor `textual>=0.86`). +6 tests. 0.12 deferred.
- **0.1** README: document `sync` + `proxy` — Marquee CLI features undocumented (`cli.py:544,954`).
- **0.2** `.env.example`: add proxy vars — `proxy status` advertises them (`cli.py:991`).
- **0.7** `Ctrl+Shift+R` → reachable key (e.g. `gR`) — Terminals can't deliver the chord; binding is dead (`keybindings.py`/README).
- **0.8** Delete dead `BulkEditExecutor` + repoint its test — False-confidence duplicate apply path (`bulkedit.py:323,434`).
- **0.11** Wire `colorscheme` → Textual native themes — Closes dead `colorscheme` string; free `ctrl+p` "Change theme" (`config/settings.py:20`, `app.py:51`). Note: wired `colorscheme` → Textual's native `App.theme` on the *current* Textual (floor raised to `>=0.86`, the version that added the theme system); deliberately did **not** do the risky 6.5→8.x major bump. `colorscheme: nord` etc. now works; unknown/`default` keep the built-in theme.
- **Tier 0 · 0.4/0.9 — None-title crash fixes + non-zero exit codes.** `Video.__post_init__` coerces None title/channel/description → "" (fixes duplicates/statistics/export + two MCP paths); `proxy test` and `fetch-metadata` now `sys.exit(1)` on error. +9 tests.
- **0.4** `None`-title/description crash fixes — Crashes duplicates/statistics/`export --csv` on pre-metadata videos.
- **0.9** `fetch-metadata` / `proxy test` non-zero exit on error — Exit 0 breaks scripting/CI (`cli.py`).
- **Tier 0 · 0.3/0.5/0.6/0.10 — CLI/cache hardening.** `reset` now targets the real paths (`~/.cache/yanger`, `~/.config/yanger/config.yaml`, resolved token) with confirm guards + `--yes`; cache `_connect` enables WAL + `busy_timeout=5000`; `--verbose` wired into `ctx.obj`; transcript-api pin → `>=1.2`. +7 tests. Introduced shared `cache.default_cache_dir()`.
- **0.3** `yanger reset`: fix wrong paths + add confirm — Silently no-ops on real cache/config; unguarded destructive (`cli.py:166,182,193`).
- **0.5** `journal_mode=WAL` + `busy_timeout` in `_connect()` — MCP off-loop writes made `database is locked` reachable (`cache.py:66-75`).
- **0.6** `-v/--verbose` → `ctx.obj` — Group sets it but `run` never sees it (dead flag) (`cli.py:50,102`).
- **0.10** Bump `youtube-transcript-api` pin `>=1.2` — Pin (`>=0.6.2`) lags shipped 1.x code (`pyproject.toml`).
- **§0 — transient-transcript cache poisoning fixed.** Hoisted `TERMINAL_TRANSCRIPT_STATUSES` to `core/transcript_fetcher.py`; TUI auto-fetch now caches only terminal statuses. +5 regression tests. _(commit recorded in journal)_ Detail (source §0, "Known issue found during discovery"): `_auto_fetch_transcript` (`src/yanger/app.py`) cached *every* status including transient `IP_BLOCKED`/`ERROR`, permanently poisoning the cache so a later-configured proxy couldn't recover. **Fixed** by hoisting the shared policy `TERMINAL_TRANSCRIPT_STATUSES` into its owner `core/transcript_fetcher.py` (now imported by both `app.py` and `mcp_server.py`) and gating the auto-fetch cache write on it. Regression test: `tests/test_auto_fetch_transcript_caching.py` (5 cases). (Full fetch+cache unification was Tier 1 item 1.)

### Run report — /goal autonomous pass (2026-07-07), kept verbatim

Directive: do the obvious, low-human-input roadmap items; skip the rest. On the
`worktree-roadmap-knockout` branch (NOT merged to master pending human approval).

> **Done this pass:** YANGER_CACHE_DIR now actually works + dead `settings.cache.directory`
> removed (c92f6c3); Tier-2 cache-blind-spot coverage annotation (fb5a346); Tier-3 guard-favorites
> verified N/A; `pytest` in the uv dev-group so `uv run pytest` uses the venv (9d908aa); Takeout
> Z-timestamp no-op fixed (6cc03fa); the test-env "wrong Textual" follow-up resolved; and the
> **command-input "typed text invisible" bug FIXED** by the fable-cmdinput agent — the real cause
> (`Input:focus { border: tall }` clipping content to zero rows + `select_on_focus`) found and
> verified on the user's actual Textual 8.2.8 runtime (commit 3413188).
>
> **Skipped — needs human judgment / too large (per directive):**
> Tier-2 **elicitation**, **resources+prompts**, **sampling**, **MCP undo parity** — real MCP
> features needing design/client-capability decisions.
> (The gated MCP `run_custom_command` tool was then DONE in the resumed loop 2026-07-08 — see H.3.)
> Tier-3 **decompose app.py** (structural), **takeout improvements** (multi-part, wants real
> Takeout data), **full path centralization**, **YAML keybindings** (feature-design).
> Tier-1 **#3 tail** (~66 more `except` sites) — needs per-site failure-mode judgment; not
> mechanically obvious.
> **All 3 "Decisions needed"** — explicitly human product calls (drop the rich-UI branch; drop
> vision features; reconcile CLAUDE.md).

### D.1 original diagnosis, kept verbatim

> Two symptoms, **one root cause**: `CommandInput` and `HelpOverlay` are CSS-`display`-toggled
> `Container`s embedded in the main `compose()` (`app.py:154,165`), NOT `ModalScreen`s on the screen
> stack — so the app's `on_key` and the miller view keep keyboard focus behind them.
> **(a) Command input is invisible while typing.** `:`+text captures fine (Enter submits → the
> ack/error popup you see), but the typed text never renders. `ui/command_input.py` is littered
> with `!important` colour overrides (`color: white !important`, forced styles in `show()`) — the
> fingerprint of an unwon rendering fight. *Severe: users can't see what they type.*
> **(b) Help overlay ignores arrow/`j`/`k`.** `app.py:on_key` returns early when the command input
> (`:1112`) or search input (`:1119`) has focus, but has **no check for `help_overlay`**, so
> navigation keys fall through to the miller columns behind it (`:1140+`). `HelpOverlay.on_key`
> (`help_overlay.py:205`) only handles `escape`/`?`, never scroll. Mouse wheel works (routed to the
> widget under the pointer, bypassing `on_key`).
> **Fix (both):** convert `CommandInput` + `HelpOverlay` to `ModalScreen`s pushed on the stack — the
> pattern `ui/confirmation_modal.py` already uses and the new pilot harness (`test_pilot_harness.py`)
> can verify. That yields focus capture, key isolation from the background, and correct top-layer
> rendering, and lets the `!important` CSS hacks be deleted. *Cheaper interim fix for (b) alone: add
> a `help_overlay`-focus early-return in `on_key` and give `HelpOverlay.on_key` up/down handling.*
> *Impact High (usability), Effort M, verifiable with the Tier-1 #2 pilot.*
