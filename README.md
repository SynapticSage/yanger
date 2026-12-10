<div align="center">
  <img src="assets/logo.png" alt="YouTube Ranger Logo" width="200">

  # YouTube Ranger (yanger)

  **A terminal-based file manager for YouTube playlists**

  Navigate and manage your YouTube playlists with vim-like keybindings and ranger-style interface.

  ![Python](https://img.shields.io/badge/python-3.10%2B-blue)
  ![License](https://img.shields.io/badge/license-MIT-green)
  ![Status](https://img.shields.io/badge/status-alpha-red)

  ---

  > 🚨 **ALPHA SOFTWARE** 🚨
  >
  > YouTube API operations are **irreversible** (deletions, moves, etc.).
  > Consider backing up your playlists before use.

  ---
</div>

## Features

- **Ranger-style Interface**: Three-column miller view for intuitive navigation
- **Vim Keybindings**: Navigate with hjkl, gg/G, visual mode, and familiar commands
- **Cut/Copy/Paste**: Move videos between playlists as easily as files
- **Persistent Cache**: SQLite-based caching reduces API calls by ~95%
- **Undo/Redo**: Full operation history with u/U commands
- **Command Mode**: Tab-completed commands for advanced operations
- **Google Takeout Import**: Access Watch Later and History (unavailable via API)
- **Transcript Caching**: Fetch, cache, and display video transcripts
- **Bulk Edit**: Edit playlists and videos in external text editor
- **Smart Refresh**: Only fetch from API when needed
- **Quota Management**: Built-in tracking for YouTube API limits
- **Search & Filter**: Find videos quickly with highlighting
- **MCP Server**: Claude AI integration for conversational playlist management

## ⚡ Quick Start

### Prerequisites

- Python 3.10+
- YouTube Data API v3 credentials

### Installation

```bash
# Clone and install
git clone https://github.com/yourusername/yanger.git
cd yanger
pip install -e .
```

### API Setup

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create project and enable YouTube Data API v3
3. Create OAuth 2.0 credentials (Desktop application)
4. Download and save as `config/client_secret.json`

### First Run

```bash
yanger  # Will authenticate on first run
```

## 🔑 Keybindings

### Navigation
| Key | Action |
|-----|--------|
| `h/j/k/l` | Navigate left/down/up/right |
| `gg/G` | Jump to top/bottom |
| `Enter` | Select playlist/video |

### Selection & Marking
| Key | Action |
|-----|--------|
| `Space` | Mark/unmark current video |
| `V` | Visual mode (range selection) |
| `v` | Invert selection |
| `uv` | Unmark all videos |

### Operations
| Key | Action |
|-----|--------|
| `dd` | Cut selected/marked videos |
| `yy` | Copy selected/marked videos |
| `yn` | Copy the video title(s) to the system clipboard |
| `yp` | Copy the video link(s) to the system clipboard |
| `pp` | Paste videos from clipboard |
| `dD` | Delete selected/marked videos |
| `u/U` | Undo/redo last operation |
| `gn` | Create new playlist |
| `gd` | Delete current playlist |
| `cw` | Rename playlist/video |
| `o` | Open sort menu |
| `r` | Open in browser |
| `B` | Bulk edit in text editor |
| `gt` | Fetch transcript (all marked videos, paced; else the current one) |
| `gT` | Toggle auto-fetch transcripts |
| `ge` | Export transcript |

### Search
| Key | Action |
|-----|--------|
| `/` | Search in current list |
| `n/N` | Next/previous result |
| `ESC` | Cancel search |

### Application
| Key | Action |
|-----|--------|
| `q` | Quit |
| `?` | Show help overlay |
| `:` | Enter command mode |
| `Ctrl+R` | Refresh current view |
| `gR` | Refresh all (clear cache) |

### Customizing keys

Put overrides in `~/.config/yanger/keybindings.yaml`. [`config/keybindings.yaml`](config/keybindings.yaml) lists every action id and its default keys. Each entry is `action_id: "keys"` or a list of alternatives. Separate the keys of a sequence with spaces:

```yaml
new_playlist: "x"            # was g n
move_down: ["j", "ctrl+n"]   # was j / down
quit: "Q"                    # a single-key Textual binding (also help, command_mode, search, ...)
```

- A listed action's keys **replace** its defaults. You cannot unbind an action.
- Startup never fails on a bad entry. yanger shows a warning and that action keeps its defaults. Bad entries include an unknown action or key (such as `"dd"` for `"d d"`), a reserved key (`tab`, `ctrl+c`, `ctrl+p`, `ctrl+q`), a key most terminals send as another key (`ctrl+i` is tab, `ctrl+m` is enter, `ctrl+h` is backspace), or two actions on the same keys.
- You cannot change the sort-menu keys after `o`, the keys inside dialogs, or the help screen's keys. If you move navigation off the arrow keys, the arrows still scroll the column without moving the selection.
- The `keybindings:` section of `config.yaml` was removed; yanger warns at startup while one is still there.

## 💬 Command Mode

Press `:` for tab-completed commands:

```vim
:refresh [all]           # Refresh view or all playlists
:cache [status|clear]    # Manage cache
:sort <field> [order]    # Sort videos by title/date/views/duration
:filter <criteria>       # Filter videos
:export [filename]       # Export to JSON/YAML/CSV
:quota                   # Show API quota usage
:stats                   # Playlist statistics
:bulkedit [--dry-run]    # Bulk edit in external editor
:transcript              # Run your transcript command on the current video
:run <name>              # Run a configured custom command on current/marked videos
:set [<section>|<key>]  # Show settings: changed ones, a section, or one key
:set <key> <value>       # Change a setting now and save it (Tab completes keys)
:set commands.<name> "<template>"   # Add/replace a per-video custom command, persisted
```

## ⚙️ Configuration

Configuration: `~/.config/yanger/config.yaml`

Change settings from inside the app with `:set`, ranger-style. Values are type-checked,
saved to `config.yaml`, and the reply says when the change takes effect (now, at the next
start, or when the MCP server restarts). Passwords are masked when shown.

```vim
:set                                  " settings that differ from the defaults
:set transcripts.proxy                " every setting in a section
:set transcripts.languages en,de      " lists: comma- or space-separated
:set cache.auto_fetch_batch_size 30   " numbers are range-checked (1-50 here)
:set ui.colorscheme nord              " any Textual theme; applies at once
```

Settings that nothing read were removed (for example `ui.show_hidden`,
`transcripts.store_in_db` and the `keybindings:` section). If your `config.yaml` still sets
one, yanger shows one warning at startup naming each, and `:set` refuses them.

```yaml
ui:
  confirm_delete: true               # dD asks first (u undoes it); gd always asks

cache:
  # directory: ""                    # $YANGER_CACHE_DIR > cache.directory > ~/.cache/yanger
  ttl_days: 7                        # Playlists older than this are refetched
  auto_cleanup: true                 # Drop expired playlists when the cache opens
  show_all_virtual_playlists: false  # Show only Watch Later/History
  auto_fetch_metadata: true          # Auto-fetch missing titles
  auto_fetch_batch_size: 20

transcripts:
  enabled: true
  auto_fetch: false                  # Auto-fetch on navigation
  export_directory: ~/.cache/yanger/transcripts
  export_txt: true
  export_json: true
  languages: ["en"]                  # Preferred languages
  transcript_command: ""             # External command run by :transcript (see below)
```

### Transcript command

`:transcript` runs a shell command of your choosing against the currently
selected video, so you can pipe it into a summarizer, downloader, or an LLM. The
command runs in a suspended terminal, so streaming tools render live. With no
command set, `:transcript` does the built-in fetch instead (the same as `gt`).

Set it any of these ways (highest precedence first):

```vim
:set transcript_command "yeet {url} | fabric -sp summarize"   # runtime, persisted to user config
```

```bash
# environment variable (e.g. in ~/.config/yanger/.env or project .env — see .env.example)
export YANGER_TRANSCRIPT_COMMAND="summarize {url}"
```

```yaml
# ~/.config/yanger/config.yaml
transcripts:
  transcript_command: "yt-dlp --write-auto-subs --skip-download --sub-langs en {url}"
```

Placeholders: `{url}` → `https://www.youtube.com/watch?v=<id>`, `{id}` → the raw
video id. Both are shell-quoted before substitution. If neither placeholder
appears, the video URL is appended automatically (so `summarize` becomes
`summarize <url>`). Example recipes:

```bash
summarize {url}
yeet {url}
yt-dlp --write-auto-subs --skip-download --sub-langs en {url}
yeet {url} | fabric -sp summarize      # transcript -> LLM with any prompt
```

### Custom commands

`:run <name>` runs a named command from `commands:` on the marked videos (else the current one):

```yaml
commands:
  dl: "yt-dlp -o {title}'.%(ext)s' {url}"                    # per-video; {title} goes UNQUOTED
  dlall: { run: "xargs -n1 yt-dlp", mode: batch, stdin: true }  # one run, URLs on stdin
```

`{title}` is sanitized to one word (letters, digits and `_ . , -` are kept, everything else,
spaces included, becomes `_`; it never starts with `-` and is never `.`/`..`), then shell-quoted,
so write it unquoted, as an argument and never as the command itself: inside `"..."` the quote
marks would end up in the filename. A video with no title refuses the whole run. A template
with `{title}` but neither `{url}` nor `{id}` gets no URL appended, so add `{url}` yourself.
`stdin: true` (unquoted; or `urls`, or `ids`) works with `mode: batch` only and pipes one URL/id
per line; the command then reads a pipe, not the terminal. Both are TUI-only; the MCP tool refuses them.

`:set commands.dl "yt-dlp -o {title}'.%(ext)s' {url}"` saves a bare-string command to your user
config and makes it usable at once. Wrap the whole template in double quotes, or its inner quotes are
lost (the status line echoes what was stored). Long-form entries are edited in `config.yaml` only.

`:run transcript` runs your `transcript_command` (same precedence as `:transcript`) unless you define
a `transcript` command yourself, which then wins for `:run`. Unlike `:transcript`, it acts on the
marked videos, asks before a large selection, and fills in `{title}`. The MCP tool does not see it.

### Cache Behavior

- **Normal navigation**: Uses cache (no API calls)
- **Ctrl+R**: Refreshes current view only
- **Ctrl+Shift+R**: Clears cache and refreshes all
- **Location**: `~/.cache/yanger/cache.db` (or `$YANGER_CACHE_DIR`, else `cache.directory` in config.yaml)
- **Benefits**: Instant startup, offline browsing, 95% reduction in API usage

## 📜 Advanced Features

### Video Transcript Caching

Fetch and display video transcripts with automatic caching.

**Fetch Transcripts**:
- Press `gt` to fetch the current video's transcript. A cached transcript is used, not
  fetched again; `:transcript --refetch` asks YouTube again.
- With videos marked, `gt` fetches all of them in the background, a random 8–40 s apart
  (`transcripts.fetch_gap_min_seconds` / `fetch_gap_max_seconds`) so the requests do not
  look like a burst. The status line shows a progress bar; `Esc` stops it. It stops by
  itself at the first `IP_BLOCKED`, and the message names what each path got back (the
  transcript API and yt-dlp), e.g. `api: IP_BLOCKED; yt-dlp: ... HTTP Error 429`.
- Press `gT` to toggle auto-fetch mode

> Note: `:transcript` (command mode) runs your configured external command on the
> current video (see [Transcript command](#transcript-command)), or does the same
> fetch as `gt` when none is set.

**View Transcripts**:
- Automatically displayed at bottom of preview pane
- Shows language and type (auto-generated vs manual)
- Truncated to 1000 characters for readability

**Export Transcripts**:
```bash
# Export current video
Press 'ge'
```

**Formats**:
- **Plain text** (.txt): Transcript as continuous text
- **JSON** (.json): Segments with timestamps and metadata

`ge` writes into `transcripts.export_directory` (a leading `~` is expanded) and writes
only the formats switched on by `transcripts.export_txt` / `transcripts.export_json`.
With both off, or with only a format that is not cached for the video, it warns and
writes nothing.

**Obsidian export** (`yanger export --format obsidian -o <vault folder>`):

Writes one Markdown note per video with a cached transcript into the folder, for an
[Obsidian](https://obsidian.md) vault. It reads the local cache only (no YouTube call,
no quota). `-o` is required.

```markdown
---
yanger_video_id: dQw4w9WgXcQ
title: 'A: Talk [part 1]'
channel: Some Channel
url: https://www.youtube.com/watch?v=dQw4w9WgXcQ
watched_at:
- '2025-01-01T10:00:00+00:00'
duration: PT10M23S
language: en
playlists:
- Programming
---

# A: Talk \[part 1\]

Channel: [[Some Channel]]

## Transcript

[0:00](https://youtu.be/dQw4w9WgXcQ?t=0) Welcome back. Today we look at...

## Notes
```

- **title / channel**: the latest watch-history entry, else an imported playlist, else
  the playlist cache. With no title the video id is used.
- **watched_at**: every watch (ads left out), oldest first, from the watch history
  imported by `yanger takeout`. Until you run it, `watched_at` is `[]` and the command
  says so.
- **duration**: ISO 8601 as cached by a metadata fetch, else `null`.
- **playlists**: titles of the cached YouTube playlists and active imported playlists
  that hold the video (not `History (Imported)`).
- Duration and YouTube playlists come from the playlist cache, which expires after 7
  days. When it no longer knows them, a re-run keeps what the note already says (a
  duration, and playlists whose videos are no longer cached) and counts the note as
  `kept_from_note`. A playlist the cache still holds drops from the note once the video
  leaves it.
- **Transcript**: captions merged into paragraphs (a break after a sentence once a
  paragraph runs 30 s, or at 60 s regardless), each starting with a link to that moment.
  `` # [ ] < % = $ * _ ` ~ `` are backslash-escaped so they do not become tags, links,
  HTML, `%%` comments, `==` highlights, `$` math, emphasis, code or strikethrough.
- **File names** come from the title, with `/ \ : * ? " < > | # ^ [ ]` replaced, leading
  dots removed and at most 180 bytes. When the name is taken (compared ignoring case and
  Unicode normalization, as macOS does), the note is `<title> (<video id>).md`.
- **Re-running** updates notes in place: each note is found by its `yanger_video_id`, so a
  note you renamed in Obsidian is still updated, and a note whose content did not change
  is not rewritten. Only the folder's top level is read, and nothing is written outside it.
- **## Notes**: everything below this heading at the end of the note is yours and is kept
  on every re-export (line endings become LF). Everything above it is regenerated,
  including the frontmatter, so properties you add there (tags, aliases) are dropped.
  Notes from an older yanger gain the heading on the next run (counted as updated). A note
  whose transcript part holds text yanger did not write is left alone and the command
  exits 1: reported as `no_notes_heading` when it has no `## Notes` heading (say you
  renamed it; put it back above your text), as `text_above_notes` when the text sits
  above the heading (move it below). Notes are replaced atomically, so a failed write
  leaves the old note whole.
- The summary line counts new / updated / unchanged notes and lists every skipped or
  missing-field count (e.g. `bad_json 1`, `no_duration 3`; `changed` is a transcript
  deleted or re-fetched while the export ran, written on the next run). It exits 1 when a
  note could not be read or written.
- `--no-real` / `--no-virtual` do not apply and are refused; `-v` turns on debug logging.

> **Warning:** write your own text below `## Notes`. Anything you change above that
> heading is overwritten on the next export.

**Notes**:
- Uses `youtube-transcript-api` library (no YouTube API quota)
- Compressed storage saves ~70% space
- Some videos don't have transcripts (cached as "NOT_AVAILABLE")
- `batch_fetch_transcripts` paces itself: between two fetches it waits a random 8–40 s
  (`transcripts.fetch_gap_min_seconds` / `fetch_gap_max_seconds`), and it stops at the first
  `IP_BLOCKED`, reporting `"stopped": "ip_blocked"`, since further requests only extend a block

### Transcript Proxy (`yanger proxy`)

YouTube blocks transcript requests from many cloud/datacenter IPs (the dominant failure
mode is `IP_BLOCKED`). Route transcript fetches through a proxy to work around it.

```bash
yanger proxy status                       # show current proxy config (masks secrets)
yanger proxy test                          # fetch a known transcript through the proxy
                                           #   → exits non-zero if the test fails (CI-friendly)
yanger proxy set --type generic --url https://user:pass@host:port --enable
yanger proxy set --type webshare --webshare-user U --webshare-pass P --enable
yanger proxy set --disable
```

Configuration precedence is env vars → `~/.config/yanger/config.yaml`. Setting either a
generic proxy URL **or** both Webshare credentials auto-enables the proxy:

| Env var | Purpose |
|---|---|
| `YANGER_PROXY_HTTPS` (alias `YANGER_PROXY_URL`) | Generic HTTPS proxy URL |
| `YANGER_PROXY_HTTP` | Generic HTTP proxy URL |
| `YANGER_WEBSHARE_USER` / `YANGER_WEBSHARE_PASS` | Webshare credentials |

> **Webshare note:** use their **rotating _residential_** proxies — plain datacenter
> Webshare IPs are themselves blocked by YouTube.

### Google Takeout Import

Import Watch Later and History playlists unavailable via API.

**Export from Google**:
1. Go to [Google Takeout](https://takeout.google.com/)
2. Select "YouTube and YouTube Music"
3. Choose JSON format
4. Download and extract

**Import into Yanger**:
```bash
# Import from folder
yanger takeout ~/Downloads/Takeout/

# Fetch metadata for imported videos
yanger fetch-metadata
```

**Features**:
- Auto-fetch metadata for video titles
- History keeps watched-at times, titles and channels when exported as JSON (HTML recovers only ids)
- Deduplication of imports
- Pagination for large playlists (7000+ videos)
- Works offline with cached content

### Data tables (`yanger table`)

Flat tables of what you watch, for pandas, DuckDB or a spreadsheet. Read from the cache
only (no API calls); ad impressions are left out.

```bash
yanger table                                  # videos, printed as a table (TSV when piped)
yanger table watches -o watches.parquet       # one row per watch
yanger table channels --sort 'watch_count desc' -n 20
yanger table --where "watch_count >= 3 AND channel LIKE '%talk%'" -o rewatched.csv
yanger table --columns +duration,+transcript -o corpus.jsonl
```

| Table | One row per | Default columns |
|-------|-------------|-----------------|
| `videos` (default) | video watched or in an imported playlist | video_id, title, channel, url, first_watched, last_watched, watch_count, playlists, transcript_status |
| `watches` | watch in your Takeout history | watched_at, video_id, title, channel, url, transcript_status |
| `channels` | channel name | channel, channel_id, url, video_count, watch_count, first_watched, last_watched, transcript_count |

- `--columns a,b` replaces the defaults; `--columns +a,+b` adds to them. Extra columns:
  videos has channel_id, duration, description, transcript_language, transcript (the
  caption text); watches has channel_id, duration, transcript. An unknown name lists them all.
- `--where` is a SQL expression over the table's columns. It may not contain `;`,
  comments, subqueries (`SELECT`, `WITH`, `VALUES`, or `IN` without a parenthesised list)
  or a `)` that closes the filter, and it runs on a read-only connection that may read
  only what the tables read and, on Python 3.11+, build no value over 10 MB.
- `--sort` takes `column [asc|desc]`, comma-separated. Defaults: videos by last_watched
  (newest first), watches by watched_at (newest first), channels by watch_count.
- `-o` picks the format from the suffix: `.csv`, `.tsv`, `.jsonl` or `.parquet`.
  Parquet needs pyarrow: `pip install 'yanger[parquet]'`.
- Times are UTC ISO 8601. playlists lists active imported playlists, separated by `; `.
  transcript_status is SUCCESS, NOT_AVAILABLE, ERROR or NOT_FETCHED.
- Channels are grouped by display name, so a renamed channel shows as two rows, and
  videos with no known channel form one row with an empty channel.
- The watch columns come from Takeout watch history. Until `yanger takeout` has imported
  it, first_watched and last_watched are blank, watch_count is 0, the watches table is
  empty, and every run says so on stderr.

Each table is a SQL view in the cache db (`view_videos`, `view_watches`,
`view_channels`), created when yanger opens the cache, so you can also query them
directly with `sqlite3 ~/.cache/yanger/cache.db`.

### Watch digest (`yanger digest`)

```bash
yanger digest                          # last 30 days, Markdown on stdout
yanger digest --since 2w -n 5 -o digest.md
```

A Markdown report built on the tables above: watches, videos, channels, estimated hours,
top channels, most-watched videos, new channels and transcript coverage. `--since` takes
a span (30d, 2w, 6m, 1y) or an ISO date. Hours count each watch as one full play (Takeout
records no watch length); watches with no known duration are counted aside (`yanger
fetch-metadata` fills durations). Topic clusters, notable claims and questions to revisit
need saved per-video analyses (roadmap 4.6) and are not in it yet.

### Automated Data Sync (`yanger sync`)

`yanger sync` is the automated version of the Takeout import above: it drives Google
Takeout in **your own** browser so you don't hand-download zips. It attaches to a Chrome
started with `--remote-debugging-port`, pre-configures a YouTube-only export, waits for
you to click **Create export**, then downloads and imports the result. Your credentials
are never automated — you stay signed into your own session (Google's sanctioned path).

```bash
yanger sync                        # attach to Chrome, configure, wait, download, import
yanger sync --start-chrome         # launch a debuggable Chrome for you first
yanger sync --wait-minutes 0       # configure the export now, import later
yanger sync --merge                # merge into existing cache instead of replacing
yanger sync --resume               # import the finished export; never re-submits
```

Defaults: `chrome-profile` and `takeout-downloads` in the state folder,
`$XDG_STATE_HOME/yanger` or `~/.local/state/yanger`, or `~/.yanger` if it already holds them
(override with `--profile-dir` / `--download-dir`). yanger never moves that folder. If the
export email/zip is slow, finish later with `yanger sync --resume`: it imports a zip already
in the download dir (after asking) or waits for one without re-submitting.

### Bulk Edit Mode

Edit playlists and videos in your text editor.

```bash
# Press 'B' in app or use command mode
:bulkedit

# Dry run to preview changes
:bulkedit --dry-run
```

Opens markdown format in `$EDITOR`:
```markdown
- Playlist Name <!-- id:PLxxxxx -->
  - Video Title <!-- id:videoId,item:itemId -->
  - Another Video <!-- id:videoId2,item:itemId2 -->
```

**Supported operations**:
- Reorder videos (move lines)
- Move videos between playlists (cut/paste)
- Delete videos (remove lines)
- Rename items (edit text before `<!--`)

### MCP Server (Claude Integration)

Expose yanger's playlist management to Claude and other MCP-compatible AI tools.

**What is MCP?**

[Model Context Protocol](https://modelcontextprotocol.io/) lets AI assistants interact with external tools. With yanger's MCP server, Claude can manage your YouTube playlists conversationally.

#### Claude Code Setup

**Prerequisites:**
```bash
# Ensure yanger is installed globally and accessible
pip install -e .  # or pip install yanger

# Verify installation
yanger --version

# Authenticate with YouTube (required before MCP use)
yanger auth
```

> The token is stored at `~/.config/yanger/token.json` (a cwd-independent location),
> which is exactly where the MCP server looks for it. The server **fails fast** with a
> clear "run `yanger auth`" message if the token is missing — it never launches a
> browser OAuth prompt (which a headless MCP client could not complete).

**Configuration:**

Add to your Claude Code settings (`~/.claude.json`):
```json
{
  "mcpServers": {
    "yanger": {
      "type": "stdio",
      "command": "yanger",
      "args": ["mcp"],
      "env": {}
    }
  }
}
```

**Per-project configuration** (in project's `.claude/settings.json`):
```json
{
  "mcpServers": {
    "yanger": {
      "type": "stdio",
      "command": "yanger",
      "args": ["mcp"]
    }
  }
}
```

**Verify MCP is working:**
```bash
# Start Claude Code and ask:
# "List my YouTube playlists using yanger"
```

#### OpenAI Codex / ChatGPT Setup

For OpenAI's Codex or custom MCP clients:

```bash
# Start the MCP server manually (for testing)
yanger mcp

# The server communicates via stdio (stdin/stdout)
# Input: JSON-RPC 2.0 requests
# Output: JSON-RPC 2.0 responses
```

**MCP Client Configuration:**
```python
# Python example using mcp library
from mcp import ClientSession, StdioServerParameters
import asyncio

async def connect_yanger():
    server_params = StdioServerParameters(
        command="yanger",
        args=["mcp"]
    )
    # Connect and use tools...
```

#### Troubleshooting MCP

| Issue | Solution |
|-------|----------|
| "Connection closed" | Run `yanger auth` to authenticate first |
| "Not authenticated — run `yanger auth`" | Token missing at `~/.config/yanger/token.json`; run `yanger auth` (it writes there) |
| Tools not appearing | Verify `yanger mcp` runs without errors |
| Transcript errors | YouTube may be rate-limiting your IP |

**Available Tools**:

| Tool | Description |
|------|-------------|
| `list_playlists` | List all playlists (real and virtual) |
| `get_playlist` | Get playlist details and video count |
| `create_playlist` / `delete_playlist` | Manage playlists |
| `list_videos` | List videos in a playlist |
| `add_video` / `remove_video` | Add or remove videos |
| `move_video` | Move video between playlists |
| `copy_videos` | Copy videos to another playlist |
| `undo` / `redo` | Undo or redo this MCP session's create/rename playlist and add/remove/move/copy changes (asks you first) |
| `discard_history_entry` | Drop the top undo (or redo) entry without changing YouTube, when its undo/redo keeps failing and blocks older entries; names any videos a part-way undo/redo left half-done (asks you first) |
| `search_videos` | Search across all playlists |
| `get_transcript` | Fetch video transcript |
| `search_transcripts` | Search within transcripts |
| `batch_fetch_transcripts` | Fetch a playlist's missing transcripts, `limit` at a time; optional `order_by` / `filter` / `pin_channel` queue |
| `query_table` | Query the `yanger table` tables (videos, watches, channels) from the cache; no auth, at most 500 rows |
| `corpus_stats` | Videos by transcript status, coverage, fetch queue, failures by kind, watch-history totals |
| `get_transcript_segment` | Cached caption segments of one video between two timestamps |
| `list_watch_events` | Watches newest first, filtered by `since` (ISO date/time or relative, e.g. 30d) and `channel` |
| `get_video` | One video's metadata, transcript status and watch times in one call |
| `find_duplicates` | Find duplicate videos |
| `analyze_playlist` | Get playlist statistics |
| `fabric_analyze` | Analyze video with Fabric patterns (local Fabric, or the client's model via MCP sampling) |
| `check_quota` | Check API quota usage |

**Corpus tools (roadmap 4.9)**: `corpus_stats`, `get_transcript_segment`, `list_watch_events` and
`get_video` read the local cache only (the same views as `yanger table`): no sign-in, no quota, no
network. Lists are capped (500 watch rows, 1000 segments, about 50,000 characters per response)
and say `truncated` with a reason when cut. `corpus_stats` counts only cached statuses: transient
fetch failures are retried, not cached, so its notes point to the daily-transcripts log (legacy
cached `ERROR: <message>` statuses all count as one `ERROR` kind). A
transcript that is not cached is an error naming `get_transcript`. `get_video` has no stored
analyses yet; they join it when roadmap 4.6 adds the analyses store.

**Backfill queue (roadmap 4.7)**: `batch_fetch_transcripts` fetches in playlist order unless you
opt in. `order_by: "recent"` puts the newest watch first; `"score"` ranks by recency (halves every
90 days) + rewatches (capped at 5 watches) + channel affinity (watched videos of the channel), each
0..1, from the watch history `yanger takeout` imports. `filter: ["skip_shorts", "skip_music"]`
skips Shorts (cached duration <= 180 s, YouTube's Shorts limit since October 2024, or `#shorts`
in the title; this also skips other videos of 3 minutes or less) and music (roadmap 4.15: YouTube
category 10, Music, as `yanger fetch-metadata` caches it; a cached category decides on its own.
Without one, a non-ad watch that Takeout marks as YouTube Music, or a channel name ending in
` - Topic` or `VEVO`). `pin_channel` fetches one channel first.
Skipped videos are counted in the result's `queue.excluded`, never fetched; videos that cannot be
judged (no cached duration: run `yanger fetch-metadata`; no cached category; no channel and no
category) are kept, counted in `queue.unknown` and named in `queue.warnings`, which also says when
watch history is empty or a pin matched nothing. The category warning says which videos
`fetch-metadata` can fix: it caches categories only for watch history and imported playlists, and
not for a video YouTube no longer returns. After upgrading, the first `fetch-metadata` (and the
TUI's metadata fetch) re-fetches every video fetched before 4.15, once, to cache its category
(1 quota unit per 50 videos); the Takeout marker is stored from the next `yanger takeout` import. Counts cover the videos the call may fetch (every video with
`skip_cached: false`). The daily-transcripts job (`scripts/daily-transcripts/run.sh`) uses `score`
with both filters, and stops ("backfill complete") once only Shorts and music lack a transcript.

**Resources and prompts**: clients that browse MCP resources see `yanger://playlists`,
`yanger://playlists/{id}`, `yanger://transcripts` and `yanger://transcripts/{video_id}`, and each
Fabric pattern appears as a prompt (optional `video_id` appends its cached transcript). They read
the local cache only: no quota, no sign-in, no network; what is not cached names the tool that
fetches it. With `mcp.allow_custom_commands` on, `yanger://commands` also lists your command
names (not their templates). See `docs/MCP_SERVER_PLAN.md`.

**Confirmations (MCP elicitation)**: when the MCP client supports elicitation (it can show you a
confirm form), `delete_playlist` and `remove_video` ask you to approve first, and custom commands
marked `confirm: true` are offered to the model and run only after you approve the exact command
lines. Only an explicit approval with the box ticked proceeds; no answer within 5 minutes refuses. Clients without elicitation behave
as before: no prompt for delete/remove, and `confirm: true` commands stay hidden and refused. `undo`/`redo` always
need an elicitation confirm and are refused without one; their history lives in the MCP server's
memory for that session only and is not shared with the TUI's `u`/`U`.

**Example Prompts**:
```
"Show me my playlists"
"Find videos about Python in my tutorials playlist"
"Move the first 5 videos from Watch Later to Programming"
"Find duplicate videos across all playlists"
"Summarize this video using Fabric"
```

**Fabric Integration**:

`fabric_analyze` and `fabric_analyze_batch` run a [Fabric](https://github.com/danielmiessler/fabric)
pattern over video transcripts. With Fabric installed, the pattern runs locally. Without it, when
the MCP client supports sampling (it lets the server use the client's own model), the client's model
runs the pattern prompt from `~/.config/fabric/patterns/<name>/system.md`: no Fabric binary or API
key is needed, and the client may ask you to approve each request.
Pass `backend: "fabric"` or `backend: "sampling"` to force one. With neither available, the tool
returns an error naming both options; a chosen backend that fails reports its own error.
```
"Analyze this video with the extract_wisdom pattern"
"Summarize all videos in my 'To Review' playlist"
```

### Command Logging

Log all operations for debugging and auditing.

```bash
# Enable logging
yanger run --log session.json

# With verbosity level
yanger run --log debug.json --log-level DEBUG
```

**Log levels**: DEBUG (every keystroke), INFO (commands), WARNING, ERROR

**Output**: Line-delimited JSON for easy parsing

## 📊 API Quota Limits

YouTube Data API daily quota: **10,000 units**

**Operation costs**:
- List operations: 1 unit
- Write operations: 50 units
- Move video: 100 units (add + remove)

**With default quota**:
- List playlists/videos: ~10,000 times
- Move videos: ~100 per day
- Create/update playlists: ~200 operations

**Tips**:
- Cache persists 7 days (no API calls for cached content)
- Check quota with `:quota` command
- Monitor usage in status bar

## Contributing

Contributions welcome! Submit a Pull Request.

## License

MIT License - see LICENSE file for details.

## Acknowledgments

- Inspired by [ranger](https://github.com/ranger/ranger)
- Built with [Textual](https://github.com/Textualize/textual)
