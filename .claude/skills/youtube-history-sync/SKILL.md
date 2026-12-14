---
name: youtube-history-sync
description: Bring yanger's "History (Imported)" playlist up to date from the person's own YouTube watch history page (youtube.com/feed/history), read through the Claude in Chrome extension, with no Google Takeout export. Use when the user says "sync my YouTube history", "update my watch history", "pull my recent history into yanger", "add what I watched this week", or wants recent watches queued for transcripts. Reads and scrolls the page only; never removes, pauses or clears anything on YouTube.
---

# Syncing YouTube watch history from the browser

Google Takeout is the full, exact record of watch history, but an export takes hours to
days. This skill reads the last few days straight off **youtube.com/feed/history** in the
person's signed-in Chrome, then merges them into yanger's **History (Imported)** virtual
playlist with `yanger history-add --from-json`. New videos go to the top of that playlist,
which is where the transcript backfill takes from first.

| term | meaning |
|---|---|
| History (Imported) | yanger's virtual playlist of watched videos, in the cache (`~/.cache/yanger/cache.db`, or `$YANGER_CACHE_DIR`). Takeout imports create it; this skill adds to it. |
| scrape | The JSON `extract.js` builds: `scraped_at` (local time with its UTC offset), then one section per day heading of the page with its videos (`video_id`, `title`, `channel`), and how many Shorts it skipped. |
| day heading | The page groups videos under "Today", "Yesterday", a weekday name, or a date such as "Dec 6". The page shows no watch times. |

## What it never does

- **It never clicks anything on YouTube.** No remove, pause, or clear-history control,
  and no menu. It reads the page and scrolls it.
- **It writes no watch events.** A day heading is not a watch time, and a later Takeout
  import would store the same watch again at its real second. Only Takeout fills
  `watch_events`.
- **It imports no Shorts.** Shorts on the page are counted and reported, not added.
- **It only reads the signed-in account's own history,** in a tab it opens and closes.

## Steps

1. **Window.** By default, read the last 7 days. If the person names a period, such as
   "the last two weeks" or "since Dec 1", turn it into `DAYS`. Overlap with an earlier
   sync is harmless: the import is idempotent. Above about 30 days, say that the page
   loads slowly and Takeout (`yanger takeout`) is the better tool.
2. **Open the page.** Load the Chrome tools in one ToolSearch call:
   `select:mcp__claude-in-chrome__tabs_context_mcp,mcp__claude-in-chrome__tabs_create_mcp,mcp__claude-in-chrome__navigate,mcp__claude-in-chrome__javascript_tool,mcp__claude-in-chrome__tabs_close_mcp`.
   Call `tabs_context_mcp`, open a new tab, and navigate it to
   `https://www.youtube.com/feed/history`.
   **Stop and tell the person** if the page asks them to sign in or says watch history is
   paused. Never sign in for them.
3. **Run `extract.js`.** Read [extract.js](extract.js) and pass its whole text to
   `javascript_tool`, with `DAYS` (and `MAX_VIDEOS`, default 400) set in its first line.
   It scrolls until the last heading on the page is older than the window, the cap is
   reached, or the page stops loading. Then it keeps the scrape in the page as
   `window.__yangerHistoryScrape` and returns a summary: `stopped_because`, `videos`,
   `days` (heading: count) and `missing_ids`.
   - **`missing_ids` above 0, or 0 videos on a page that shows some,** means YouTube
     changed its layout. Stop and report it; don't hand-fix ids.
   - **`stopped_because` is `MAX_VIDEOS`:** the window was not fully read. Say so in the
     report.
4. **Read the scrape back.** The tool truncates a long *string* result but returns
   objects whole, so read it as an object:
   `JSON.parse(window.__yangerHistoryScrape)`. If it has more than about 150 videos, read
   `scraped_at` and `shorts_skipped` first, then `sections` a few at a time with
   `.sections.slice(i, i + 5)`. Write the JSON exactly as returned to a file in the
   session's scratchpad, such as `history-scrape-<date>.json`. Don't edit titles or ids.
   Every heading and video must be kept.
5. **Import it,** from the repository root:
   `.venv/bin/yanger history-add --from-json <the file>`. It prints how many videos were
   new, how many were already in History, and how many Shorts were left out.
   **If it exits 1, nothing was written.** It names each heading it could not read
   (another language, or a new heading format) or bad id. Report that; don't edit the
   scrape to get past it.
6. **Close the tab** you opened, and delete the scrape file.
7. **Report:** the window and why reading stopped, the per-day counts, the new and
   already-present counts, the Shorts skipped, and anything from steps 3 or 5 that did not
   complete.

## Adding a single video by hand

`yanger history-add <id or watch URL> …` adds videos as watched now, with no browser. Use
it for a video the person names that is not on the page yet.

## Limits

- **English headings only.** On another locale, `history-add` refuses the whole scrape;
  `resolve_day_label` in `src/yanger/browser_history.py` is where another language would
  go.
- **One entry per video per day.** A video watched again on a later day keeps its newest
  day, and moves up History if it was already there.
- **Dates, not times.** Within a day, the order is the page's own order.
